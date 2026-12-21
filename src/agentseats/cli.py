import argparse
import contextlib
import dataclasses
import json
import os
import sys
import time
import unicodedata

from agentseats import __version__
from agentseats.config import ConfigError, add_ignore, config_path, ignore_words, remove_ignore
from agentseats.judge import (
    DEFAULT_PER_AGENT_BYTES,
    GREEN,
    MIB,
    RED,
    YELLOW,
    check_throttle,
    exit_code,
    format_gb,
    format_mb,
    judge,
)
from agentseats.ledger import entries, record, session_median
from agentseats.metrics import read_metrics, swap_rate
from agentseats.paths import cache_dir
from agentseats.why import KIND_LABELS, ignore_hits, place, report, times

# 0/1/2 は席の数だけに使う (v1 の hook が読む)。測れない・引数の誤りは 3
EXIT_ERROR = 3
# Ctrl-C で止めたとき。シェルの慣習どおり 128 + SIGINT
EXIT_INTERRUPTED = 130
# throttle の前回値の置き場。読めない・書けないときは増分 0 として続ける
STATE_PATH = os.path.join(cache_dir(), "last.json")
# PSI が無いとき pswpin を 2 回読む間隔 (秒)
SWAPIN_INTERVAL = 0.5
WSL_NO_PSI_NOTE = "PSI なし。`wsl --update` で 6.x にすると精度が上がる"
COLORS = {GREEN: "緑", YELLOW: "黄", RED: "赤"}
LEDGER_HEADER = ("型", "repo", "中央値", "最大", "回数", "最後に見た日")
# why で「(うち swap YMB)」を添える swap の下限。これより少ないと「うち swap 0MB」になるだけなので添えない
MIN_SWAP_SHOWN = MIB
# ignore add の「いま当たるもの」に並べる本数。超えたら「ほか N 本」
HITS_SHOWN = 5
# completion で補完スクリプトを出せるシェル
SHELLS = ("bash", "zsh", "fish")
# --help の説明と例
DESCRIPTION = "この Linux / WSL2 マシンに、コーディングエージェントをあと何本座らせられるかを出す"
EPILOG = """\
例:
  agentseats                  空き席の数と、指標ごとの緑・黄・赤
  agentseats --json           同じ内容を JSON で (スクリプト向け)
  agentseats why              遅い原因を見る
  agentseats ignore list      why の候補から外すものを見る
  agentseats ledger           台帳を見る
  agentseats completion bash  bash の補完スクリプトを出す

終了コード: 0 = 空き 2 席以上、1 = あと 1 席、2 = 満席、3 = 測れない・引数の誤り
"""
RECORD_HELP = "1 回だけサンプリングして台帳に書く"
RECORD_EPILOG = """\
例:
  agentseats record  ふつうは systemd --user の timer が 10 秒ごとに呼ぶ (contrib/systemd/)

台帳は ~/.local/state/agentseats/ledger.sqlite。AGENTSEATS_STATE_DIR か、絶対パスの XDG_STATE_HOME があればそちら
"""
LEDGER_HELP = "台帳: 型 × repo ごとのピーク RSS"
LEDGER_EPILOG = """\
例:
  agentseats ledger         型 × repo ごとの中央値・最大・回数・最後に見た日
  agentseats ledger --json  同じ内容を JSON で
"""
WHY_HELP = "遅い原因: セッションごとの内訳・止めると空く候補・ディスクの大物"
WHY_EPILOG = """\
例:
  agentseats why         セッションごとの内訳・セッション外の重いもの・止めると空く候補・ディスクの大物
  agentseats why --json  同じ内容を JSON で

候補は出すだけで、どのプロセスも止めない。終了コードはいつも 0
config.toml の why.ignore に当たるものは候補から外す (agentseats ignore で足す・消す)
"""
IGNORE_HELP = "why の候補から外すもの (config.toml の why.ignore) を足す・消す・見る"
IGNORE_EPILOG = """\
例:
  agentseats ignore add "zenn preview"     コマンドの型か cmdline の一部で足す。いま当たるものも出す
  agentseats ignore remove "zenn preview"  消す
  agentseats ignore list                   並べる

設定ファイルは ~/.config/agentseats/config.toml。XDG_CONFIG_HOME が絶対パスならそちら。
無ければ add が作る。[why] の ignore = [ 〜 ] だけを 1 行に書き直し、ほかの行・コメントは残す
"""
IGNORE_ADD_HELP = "why.ignore に足す (同じ語は重ねない)"
IGNORE_REMOVE_HELP = "why.ignore から消す"
IGNORE_LIST_HELP = "why.ignore を 1 行に 1 つずつ出す"
COMPLETION_HELP = "シェル補完のスクリプトを出す"
COMPLETION_EPILOG = """\
例:
  eval "$(agentseats completion bash)"  ~/.bashrc に書く
  eval "$(agentseats completion zsh)"   ~/.zshrc の compinit より後に書く
  agentseats completion fish | source   ~/.config/fish/config.fish に書く
"""


class _ArgumentParser(argparse.ArgumentParser):
    def error(self, message):
        self.exit(EXIT_ERROR, f"{self.prog}: {message}\n")


def main(argv=None):
    # Ctrl-C は traceback を出さずに止める。record の書き込みはトランザクションの中なので台帳は元のまま
    try:
        return _main(argv)
    except KeyboardInterrupt:
        return EXIT_INTERRUPTED


def _main(argv):
    parser, commands = _parser()
    args = parser.parse_args(argv)
    if args.command == "record":
        return _record()
    if args.command == "ledger":
        return _ledger(args.json)
    if args.command == "why":
        return _why(args.json)
    if args.command == "ignore":
        return _ignore(args.action, getattr(args, "word", None))
    if args.command == "completion":
        sys.stdout.write(_completion(args.shell, _completion_words(parser, commands)))
        return 0
    try:
        metrics, verdict = _measure()
    except Exception as e:
        print(f"agentseats: 測れない: {type(e).__name__}: {e}", file=sys.stderr)
        return EXIT_ERROR
    if args.json:
        print(json.dumps(dataclasses.asdict(verdict), ensure_ascii=False))
    else:
        _print_text(metrics, verdict)
    return exit_code(verdict.seats)


def _parser():
    """(トップの parser, サブコマンドの action)。補完はここに並べたものから作る"""
    parser = _ArgumentParser(
        prog="agentseats", description=DESCRIPTION, epilog=EPILOG, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    parser.add_argument("--version", action="version", version=__version__)
    parser.add_argument("--json", action="store_true", help="同じ内容を JSON で出す")
    commands = parser.add_subparsers(dest="command")
    _add_command(commands, "record", RECORD_HELP, RECORD_EPILOG)
    ledger_parser = _add_command(commands, "ledger", LEDGER_HELP, LEDGER_EPILOG)
    # 前に置いた --json (agentseats --json ledger) を既定値で消さないよう、付けたときだけ入れる
    ledger_parser.add_argument("--json", action="store_true", default=argparse.SUPPRESS, help="同じ内容を JSON で出す")
    why_parser = _add_command(commands, "why", WHY_HELP, WHY_EPILOG)
    why_parser.add_argument("--json", action="store_true", default=argparse.SUPPRESS, help="同じ内容を JSON で出す")
    ignore_parser = _add_command(commands, "ignore", IGNORE_HELP, IGNORE_EPILOG)
    actions = ignore_parser.add_subparsers(dest="action", metavar="{add,remove,list}", required=True)
    for name, help_ in (("add", IGNORE_ADD_HELP), ("remove", IGNORE_REMOVE_HELP)):
        actions.add_parser(name, help=help_, description=help_).add_argument(
            "word", help="コマンドの型 (zenn preview) か、cmdline の一部 (probe_server.py)"
        )
    actions.add_parser("list", help=IGNORE_LIST_HELP, description=IGNORE_LIST_HELP)
    completion_parser = _add_command(commands, "completion", COMPLETION_HELP, COMPLETION_EPILOG)
    completion_parser.add_argument("shell", choices=SHELLS, help="補完するシェル")
    return parser, commands


def _add_command(commands, name, help_, epilog):
    # --help の 1 行目に help をそのまま説明として出し、epilog の例は改行を保つ
    return commands.add_parser(
        name, help=help_, description=help_, epilog=epilog, formatter_class=argparse.RawDescriptionHelpFormatter
    )


def _measure():
    metrics = read_metrics()
    swapin_per_sec = None
    if metrics.psi_some_avg10 is None:
        time.sleep(SWAPIN_INTERVAL)
        prev, metrics = metrics, read_metrics()
        swapin_per_sec = swap_rate(prev.pswpin, metrics.pswpin, SWAPIN_INTERVAL)
    last = _load_last(STATE_PATH)
    throttled, cur = check_throttle(last, metrics.throttle_count, time.time())
    if cur != last:
        _save_last(STATE_PATH, cur)
    # 台帳が無い・長く生きたセッションが少ない・読めないときは既定の 0.5GB (使った本数は 0)
    per_agent_bytes, per_agent_sessions = session_median() or (DEFAULT_PER_AGENT_BYTES, 0)
    return metrics, judge(
        metrics,
        per_agent_bytes=per_agent_bytes,
        swapin_per_sec=swapin_per_sec,
        throttled=throttled,
        per_agent_sessions=per_agent_sessions,
    )


def _record():
    try:
        record()
    except Exception as e:
        print(f"agentseats: 記録できない: {type(e).__name__}: {e}", file=sys.stderr)
        return EXIT_ERROR
    return 0


def _ledger(as_json):
    try:
        rows = entries()
    except Exception as e:
        print(f"agentseats: 台帳を読めない: {type(e).__name__}: {e}", file=sys.stderr)
        return EXIT_ERROR
    if as_json:
        print(json.dumps([dataclasses.asdict(row) for row in rows], ensure_ascii=False))
    else:
        _print_ledger(rows)
    return 0


def _why(as_json):
    # 候補は出すだけで、どのプロセスも止めない。終了コードはいつも 0
    try:
        result = report()
    except Exception as e:
        print(f"agentseats: 測れない: {type(e).__name__}: {e}", file=sys.stderr)
        return 0
    if as_json:
        print(json.dumps(dataclasses.asdict(result), ensure_ascii=False))
    else:
        _print_why(result, time.time())
    return 0


def _ignore(action, word):
    try:
        if action == "add":
            return _ignore_add(word)
        if action == "remove":
            return _ignore_remove(word)
        return _ignore_list()
    except ConfigError as e:
        print(f"agentseats: {e}", file=sys.stderr)
        return EXIT_ERROR


def _ignore_add(word):
    word, added = add_ignore(word)
    print(f"追加した: {word} ({config_path()})" if added else f"もう入っている: {word}")
    # 登録は済んでいるので、プロセスを読めなくても 0 で終わる
    try:
        hits = ignore_hits(word)
    except Exception as e:
        print(f"agentseats: 測れない: {type(e).__name__}: {e}", file=sys.stderr)
        return 0
    print(_hits_line(hits))
    return 0


def _ignore_remove(word):
    word, removed = remove_ignore(word)
    print(f"消した: {word}" if removed else f"入っていない: {word}")
    return 0


def _ignore_list():
    words = ignore_words()
    if not words:
        print("why.ignore は空 (agentseats ignore add で足す)")
    for word in words:
        print(word)
    return 0


def _hits_line(hits):
    """ignore add の直後の 1 行。(コマンドの型, pid) を HITS_SHOWN 本まで並べる"""
    if not hits:
        return "いま当たるものはない"
    shown = "、".join(f"{command} (pid {pid})" for command, pid in hits[:HITS_SHOWN])
    rest = f" ほか {len(hits) - HITS_SHOWN} 本" if len(hits) > HITS_SHOWN else ""
    return f"いま当たるもの {len(hits)} 本: {shown}{rest}"


def _completion_words(parser, commands):
    """補完に並べる語。サブコマンドの名前 (トップは "") → そこで打てるオプション・サブコマンド・値"""
    words = {"": _words(parser)}
    for name, sub in commands.choices.items():
        words[name] = _words(sub)
    return words


def _words(parser):
    # argparse には並べたオプションを返す公開の口が無いので _actions を読む
    words = []
    for action in parser._actions:
        words += action.option_strings
        # サブコマンドの名前と、決まった値 (completion の bash・zsh・fish)
        words += list(action.choices or ())
    return words


def _completion(shell, words):
    if shell == "bash":
        return _bash_completion(words)
    if shell == "zsh":
        return _zsh_completion(words)
    return _fish_completion(words)


def _bash_completion(words):
    cases = "".join(f'        {_case(name)}) words="{" ".join(ws)}" ;;\n' for name, ws in words.items())
    return f"""\
# agentseats の bash 補完。~/.bashrc に eval "$(agentseats completion bash)" と書く
_agentseats() {{
    local i command= words=
    # オプションでない最初の語がサブコマンド (agentseats --json why も拾う)
    for ((i = 1; i < COMP_CWORD; i++)); do
        case ${{COMP_WORDS[i]}} in
            -*) ;;
            *) command=${{COMP_WORDS[i]}}; break ;;
        esac
    done
    case $command in
{cases}    esac
    COMPREPLY=($(compgen -W "$words" -- "${{COMP_WORDS[COMP_CWORD]}}"))
}}
complete -F _agentseats agentseats
"""


def _zsh_completion(words):
    cases = "".join(f'        {_case(name)}) compadd -- {" ".join(ws)} ;;\n' for name, ws in words.items())
    return f"""\
#compdef agentseats
# agentseats の zsh 補完。~/.zshrc の compinit より後に eval "$(agentseats completion zsh)" と書く
# (fpath のディレクトリに _agentseats という名前で置いてもよい)
_agentseats() {{
    # オプションでない最初の語がサブコマンド
    local command=${{${{words[2,CURRENT-1]:#-*}}[1]}}
    case $command in
{cases}    esac
}}
if [ "$funcstack[1]" = "_agentseats" ]; then
    _agentseats "$@"
else
    compdef _agentseats agentseats
fi
"""


def _case(name):
    # bash・zsh の case で、サブコマンドの前 ("") を表すパターン
    return name or '""'


def _fish_completion(words):
    lines = [
        "# agentseats の fish 補完。~/.config/fish/config.fish に agentseats completion fish | source と書く",
        "# (~/.config/fish/completions/agentseats.fish に置いてもよい)",
        "complete -c agentseats -f",
    ]
    for name, ws in words.items():
        condition = "__fish_use_subcommand" if not name else f"'__fish_seen_subcommand_from {name}'"
        values = [w for w in ws if not w.startswith("-")]
        if values:
            lines.append(f"complete -c agentseats -n {condition} -a '{' '.join(values)}'")
        for option in ws:
            if option.startswith("--"):
                lines.append(f"complete -c agentseats -n {condition} -l {option[2:]}")
            elif option.startswith("-"):
                lines.append(f"complete -c agentseats -n {condition} -s {option[1:]}")
    return "\n".join(lines) + "\n"


def _load_last(path):
    try:
        with open(path) as f:
            last = json.load(f)
    except (OSError, ValueError):
        return {}
    return last if isinstance(last, dict) else {}


def _save_last(path, last):
    # 同時に叩かれても壊れた中身を読ませないよう、別名に書いてから置き換える
    tmp = f"{path}.{os.getpid()}.tmp"
    try:
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(tmp, "w") as f:
            json.dump(last, f)
        os.replace(tmp, path)
    except OSError:
        with contextlib.suppress(OSError):
            os.unlink(tmp)


def _print_text(metrics, verdict):
    if verdict.level == RED:
        print("満席: " + "、".join(verdict.reasons))
    else:
        print(f"空き {verdict.seats} 席 (1 本 ≒ {format_gb(verdict.per_agent_bytes)} の見込み)")
    for indicator in verdict.metrics:
        color = f" ({COLORS[indicator.level]})" if indicator.level else ""
        print(f"{indicator.name}: {indicator.value}{color}")
    if metrics.is_wsl and metrics.psi_some_avg10 is None:
        print(WSL_NO_PSI_NOTE)


def _print_ledger(rows):
    if not rows:
        print("台帳はまだ空 (agentseats record が貯める)")
        return
    table = [LEDGER_HEADER] + [
        (
            f"{row.command} (セッション合計)" if row.session else row.command,
            row.repo or "-",
            format_mb(row.median_rss),
            format_mb(row.max_rss),
            str(row.count),
            row.last_seen,
        )
        for row in rows
    ]
    widths = [max(_width(cells[i]) for cells in table) for i in range(len(LEDGER_HEADER))]
    for cells in table:
        # 型と repo は左寄せ、数は右寄せ
        padded = [
            _pad(cell, width, left=i < 2 or i == len(cells) - 1) for i, (cell, width) in enumerate(zip(cells, widths))
        ]
        print("  ".join(padded).rstrip())


def _print_why(result, now):
    if result.sessions:
        print(f"セッション {len(result.sessions)} 本 (重い順)")
    else:
        print("Claude のセッションなし")
    _print_rows(_with_sizes([
        (
            (s.total_rss, s.swap_bytes),
            f"pid {s.root_pid}",
            place(s.repo, s.cwd),
            "、".join(f"{KIND_LABELS[k.kind]}{times(k.count)} {_size(k.rss, k.swap_bytes)}" for k in s.kinds),
        )
        for s in result.sessions
    ]))
    print(f"セッション外 (重い順に {len(result.outside)} 本)" if result.outside else "セッション外: なし")
    _print_rows(_with_sizes([
        ((t.rss, t.swap_bytes), f"pid {t.pid}", t.command + times(t.count)) for t in result.outside
    ]))
    print("止めると空く候補" if result.candidates else "止めると空く候補: なし")
    _print_rows(_with_sizes([((c.rss, c.swap_bytes), c.summary) for c in result.candidates]))
    if result.ignored:
        print(f"  除外 {result.ignored} 本 (config.toml の why.ignore)")
    minutes = int((now - result.disk_measured_at) // 60)
    measured = f"{minutes} 分前に測った" if minutes > 0 else "いま測った"
    print(f"ディスクの大物 ({measured})" if result.disk else f"ディスクの大物: なし ({measured})")
    _print_rows(
        [(d.path, format_gb(d.bytes) + (" 以上 (打ち切り)" if d.truncated else "")) for d in result.disk],
        right=False,
    )


def _size(rss, swap):
    """重さ (RSS + swap)。swap があるときだけ「XMB (うち swap YMB)」"""
    note = _swap_note(swap)
    return f"{format_mb(rss + swap)} {note}" if note else format_mb(rss + swap)


def _swap_note(swap):
    return f"(うち swap {format_mb(swap)})" if swap >= MIN_SWAP_SHOWN else ""


def _with_sizes(rows):
    """先頭が (RSS, swap) の行の、先頭を重さの列にする。MB は右、「(うち swap YMB)」は左にそろえる"""
    sizes = [format_mb(rss + swap) for (rss, swap), *_ in rows]
    notes = [_swap_note(swap) for (_, swap), *_ in rows]
    size_width = max(map(_width, sizes), default=0)
    note_width = max(map(_width, notes), default=0)
    cells = [
        _pad(size, size_width, left=False) + (" " + _pad(note, note_width, left=True) if note_width else "")
        for size, note in zip(sizes, notes)
    ]
    return [(cell, *rest) for cell, (_, *rest) in zip(cells, rows)]


def _print_rows(rows, right=True):
    """2 桁下げて列をそろえる。right なら先頭の列 (大きさ) を右寄せ"""
    if not rows:
        return
    widths = [max(_width(row[i]) for row in rows) for i in range(len(rows[0]))]
    for row in rows:
        cells = [_pad(cell, width, left=i > 0 or not right) for i, (cell, width) in enumerate(zip(row, widths))]
        print(("  " + "  ".join(cells)).rstrip())


def _pad(text, width, left):
    # 全角は 2 桁で数える
    space = " " * (width - _width(text))
    return text + space if left else space + text


def _width(text):
    return sum(2 if unicodedata.east_asian_width(c) in ("W", "F") else 1 for c in text)
