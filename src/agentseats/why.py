import contextlib
import dataclasses
import json
import os
import time

from agentseats.config import load_ignore
from agentseats.judge import GIB, MIB, format_mb
from agentseats.ledger import normalize_command, repo_name
from agentseats.metrics import _statvfs_free_bytes
from agentseats.paths import cache_dir
from agentseats.sessions import INHERITED_KINDS, _ancestors, group_sessions, read_procs

# 表示に使う種類の名前
KIND_LABELS = {
    "self": "本体",
    "shell": "シェル",
    "chrome": "Chrome",
    "test-app": "テスト用アプリ",
    "devserver": "開発サーバ",
    "mcp": "MCP",
    "lsp": "LSP",
    "other": "その他",
}
# セッション外で出す本数
OUTSIDE_TOP = 5
# セッションの子孫の chrome 系が、起動からこれ以上なら候補 (秒)
LONG_CHROME_SECONDS = 6 * 60 * 60
# 親が PID 1 / systemd --user になっていたら孤児として出す種類
ORPHAN_KINDS = {"devserver", "mcp", "chrome"}
# 作業ディレクトリが消えていたら (セッションの中でも) 孤児として出す種類。消した worktree で動き続けているもの
DELETED_CWD_KINDS = ORPHAN_KINDS | {"test-app"}
# 消えたディレクトリの cwd の readlink に付く印
DELETED_SUFFIX = " (deleted)"
# 親が PID 1 / systemd --user になった木を、種類を問わず「置き去り」として出す下限:
# 頂点の起動からの秒数と、木の合計 (RSS + swap、バイト)
LEFTOVER_SECONDS = 60 * 60
LEFTOVER_BYTES = 100 * MIB
# Chrome の crash 報告役。仕組み上いつも systemd --user の子になるので孤児にしない (comm は 15 文字で切れる)
CRASHPAD_COMM = "chrome_crashpad"
# 候補の 1 行に載せる argv の長さ。超えたら真ん中を省く (MCP の名前は末尾にあることが多い)
MAX_ARGV_LEN = 60
# ディスクの大物として du する場所 (表示のまま。~ は測るときに展開する)
DU_PATHS = ("~/.cache", "~/.npm", "~/work", "/tmp")
DU_CACHE_PATH = os.path.join(cache_dir(), "du.json")
# ディレクトリ 1 つごとの打ち切り (秒)
DU_TIMEOUT = 10.0
# du の結果を使い回す長さ (秒)
DU_CACHE_SECONDS = 60 * 60
# 空きがこれ以上増えていたら (掃除したら)、DU_CACHE_SECONDS 以内でも測り直す
DU_REFRESH_FREE_BYTES = GIB


@dataclasses.dataclass
class KindTotal:
    kind: str
    rss: int
    count: int  # プロセス数
    swap_bytes: int = 0  # 重さ (並び順) は rss + swap_bytes


@dataclasses.dataclass
class SessionRow:
    root_pid: int
    repo: str | None  # cwd の repo 名 (git worktree は本体の名前、台帳と同じ)。git の外なら None
    cwd: str | None
    total_rss: int
    kinds: list  # KindTotal の重い順
    swap_bytes: int = 0  # 重さ (並び順) は total_rss + swap_bytes


@dataclasses.dataclass
class Tree:
    """種類の木 1 本: 頂点と、同じ種類の子孫 (間の shell も入れる)。other・shell・self はプロセス 1 つで 1 本"""
    pid: int  # 頂点
    kind: str
    command: str  # 頂点のコマンドの型 (台帳と同じ正規化)
    rss: int  # 木の合計
    count: int  # 木のプロセス数
    swap_bytes: int = 0  # 木の合計。重さ (並び順) は rss + swap_bytes


@dataclasses.dataclass
class Candidate:
    type: str  # devserver-duplicate / long-chrome / orphan / mcp-duplicate / leftover。同じ頂点に当たる型は「+」でつなぐ
    summary: str
    pids: list  # 木の頂点
    rss: int  # 木の合計
    swap_bytes: int = 0  # 木の合計。rss + swap_bytes が止めると空く見込み


@dataclasses.dataclass
class BigDir:
    path: str  # DU_PATHS の表記のまま
    bytes: int
    truncated: bool  # DU_TIMEOUT で打ち切った (bytes はそこまでの合計で、実際はこれ以上)


@dataclasses.dataclass
class Report:
    sessions: list  # SessionRow の重い順
    outside: list  # セッション外の Tree の重い順 (OUTSIDE_TOP 本まで)。重さは RSS + swap
    candidates: list  # Candidate の大きい順
    disk: list  # BigDir の大きい順
    disk_measured_at: float  # disk を測った時刻 (キャッシュを使ったときは、そのときの時刻)
    ignored: int = 0  # why.ignore で消えた候補の行の数 (ignore が無ければ出ていた行のうち、頂点が 1 つも残らなかったもの)


def report(root="/", self_pid=None, ignore=None):
    """why の中身を 1 回集める。候補は出すだけで、どのプロセスにもシグナルを送らない。
    ignore (why.ignore の語) は省くと config.toml から読む。候補からだけ外し、セッションの内訳とセッション外には残す"""
    if ignore is None:
        ignore = load_ignore()
    sessions, outside = group_sessions(read_procs(root), self_pid=self_pid)
    # du は最大 DU_TIMEOUT × 場所の数かかるので、プロセスの側 (uptime・cgroup) を読み終えてから
    rows = session_rows(sessions, root)
    heavy = heavy_outside(outside)
    uptime = _read_uptime(root)
    candidates = find_candidates(sessions, outside, root, uptime=uptime, ignore=ignore)
    ignored = 0
    if ignore:
        ignored = ignored_count(find_candidates(sessions, outside, root, uptime=uptime), candidates)
    measured_at, disk = big_dirs()
    return Report(
        sessions=rows,
        outside=heavy,
        candidates=candidates,
        disk=disk,
        disk_measured_at=measured_at,
        ignored=ignored,
    )


def session_rows(sessions, root="/"):
    """セッションごとに 1 行 (根の pid・repo 名・合計) と種類別の内訳。重い順 (RSS + swap)"""
    rows = []
    for s in sessions:
        kinds = {}
        for p in s.procs:
            total = kinds.setdefault(p.kind, KindTotal(p.kind, 0, 0))
            total.rss += p.rss
            total.swap_bytes += p.swap
            total.count += 1
        rows.append(SessionRow(
            root_pid=s.root_pid,
            repo=_repo(s.cwd, root),
            cwd=s.cwd,
            total_rss=s.total_rss,
            kinds=sorted(kinds.values(), key=lambda k: -(k.rss + k.swap_bytes)),
            swap_bytes=_swap(s.procs),
        ))
    rows.sort(key=lambda r: (-(r.total_rss + r.swap_bytes), r.root_pid))
    return rows


def heavy_outside(outside, top=OUTSIDE_TOP):
    """セッション外を種類の木ごとに合計し、重い順 (RSS + swap) に top 本。
    どちらも 0 のもの (カーネルスレッド) は出さない"""
    trees = [
        Tree(
            pid=head.pid,
            kind=head.kind,
            command=normalize_command(head.comm, head.cmdline),
            rss=_rss(members),
            count=len(members),
            swap_bytes=_swap(members),
        )
        for head, members in _trees(outside)
    ]
    trees = [t for t in trees if t.rss + t.swap_bytes > 0]
    trees.sort(key=lambda t: (-(t.rss + t.swap_bytes), t.pid))
    return trees[:top]


def find_candidates(sessions, outside, root="/", uptime=None, clock_ticks=None, ignore=()):
    """止めると空く候補を大きい順 (RSS + swap) に。種類の木の頂点を 1 本と数え、MB は木の合計。
    同じ頂点が複数の型に当たるときは 1 行にまとめる (孤児を先に、理由を「・」でつなぐ)。
    置き去りは最後に見て、ほかの型で出た頂点には付けない (木の数え方は _leftovers)。
    ignore (why.ignore の語) に当たるプロセスとその子孫は、判定の前に取り除く
    (置き去りの大きさ・重複の本数は残りで測る。当たり方は is_ignored)。
    uptime (秒) と clock_ticks (starttime の 1 秒あたり) は、省くと root の proc/uptime と SC_CLK_TCK"""
    dropped = _ignored_pids([p for s in sessions for p in s.procs] + outside, ignore)
    if dropped:
        sessions = [
            dataclasses.replace(s, procs=[p for p in s.procs if p.pid not in dropped])
            for s in sessions
            if s.root_pid not in dropped
        ]
        outside = [p for p in outside if p.pid not in dropped]
    procs = [p for s in sessions for p in s.procs] + outside
    by_pid = {p.pid: p for p in procs}
    session_of = {p.pid: s for s in sessions for p in s.procs}
    trees = _trees(procs)
    if uptime is None:
        uptime = _read_uptime(root)
    if clock_ticks is None:
        clock_ticks = os.sysconf("SC_CLK_TCK")
    found = _merge_same_heads(
        _orphans(trees, by_pid, root)
        + _duplicate_devservers(trees, root)
        + _long_chromes(trees, session_of, uptime, clock_ticks, root)
        + _duplicate_mcps(trees, session_of),
        trees,
    )
    found += _leftovers(procs, trees, by_pid, session_of, found, uptime, clock_ticks, root)
    found.sort(key=lambda c: -(c.rss + c.swap_bytes))
    return found


def ignored_count(before, after):
    """ignore を効かせる前の候補 (before) のうち、効かせた後の候補 (after) に頂点が 1 つも残らなかった行の数"""
    kept = {pid for c in after for pid in c.pids}
    return sum(1 for c in before if not kept & set(c.pids))


def is_ignored(proc, words):
    """proc が why.ignore の語 (words) のどれかに当たるか: コマンドの型 (台帳と同じ正規化) が語と同じか、cmdline が語を含む。
    claude (self) は cmdline にプロンプト全文を持つので、型 (comm) だけを見る。shell は cmdline も見る"""
    command = normalize_command(proc.comm, proc.cmdline)
    if command in words:
        return True
    if proc.kind == "self":
        return False
    cmdline = " ".join(proc.cmdline)
    return any(word in cmdline for word in words)


def ignore_hits(word, root="/", self_pid=None):
    """いま word に当たるもの。祖先が当たっていないプロセスを 1 本と数え、重い順 (その下の合計、RSS + swap) に
    (その下でいちばん重いもの (shell を除く) のコマンドの型, その pid) を返す。
    セッションの中・起動したばかり・小さいものも数える。agentseats 自身と、それを起動したシェルは数えない"""
    sessions, outside = group_sessions(read_procs(root), self_pid=self_pid)
    procs = [p for s in sessions for p in s.procs] + outside
    by_pid = {p.pid: p for p in procs}
    children = {}
    for p in procs:
        children.setdefault(p.ppid, []).append(p)
    words = [word]
    hits = []
    for p in procs:
        if not is_ignored(p, words) or any(is_ignored(a, words) for a in _ancestors(p, by_pid)):
            continue
        members = _subtree(p, children, ())
        heaviest = max((q for q in members if q.kind != "shell"), key=lambda q: q.rss + q.swap, default=p)
        hits.append((_rss(members) + _swap(members), heaviest))
    hits.sort(key=lambda hit: (-hit[0], hit[1].pid))
    return [(normalize_command(p.comm, p.cmdline), p.pid) for _, p in hits]


def git_root(cwd, root="/"):
    """cwd から上に .git (ディレクトリか、worktree のファイル) を探し、見つけたディレクトリを返す。
    worktree は本体にまとめず、そのディレクトリにする。git の外なら None。root の下で探す"""
    d = cwd
    while d:
        if os.path.exists(os.path.join(_under(root, d), ".git")):
            return d
        parent = os.path.dirname(d)
        if parent == d:
            return None
        d = parent
    return None


def place(repo, cwd):
    """セッションの居場所: repo 名、git の外なら cwd (ホームは ~)"""
    return repo or (_home(cwd) if cwd else "-")


def times(count):
    """2 以上なら「 ×N」"""
    return f" ×{count}" if count > 1 else ""


def du(path, timeout=DU_TIMEOUT, clock=time.monotonic):
    """path 以下の使用量 (バイト。du と同じく st_blocks で数え、シンボリックリンクは辿らない)。
    timeout 秒を過ぎたら打ち切り、(そこまでの合計, 打ち切ったか) を返す。読めないところは飛ばす"""
    deadline = clock() + timeout
    total = 0
    for dirpath, dirnames, filenames in os.walk(path):
        for name in dirnames + filenames:
            with contextlib.suppress(OSError):
                total += os.lstat(os.path.join(dirpath, name)).st_blocks * 512
        if clock() >= deadline:
            return total, True
    return total, False


def big_dirs(paths=DU_PATHS, cache_path=None, now=None):
    """ディスクの大物: paths (無い場所は飛ばす) を du して、(測った時刻, BigDir の大きい順) を返す。
    結果は cache_path に残し、DU_CACHE_SECONDS の間は測り直さない。ただしその間に paths の載る
    ファイルシステムの空きが DU_REFRESH_FREE_BYTES 以上増えていたら (掃除したら) 測り直す"""
    cache_path = cache_path or DU_CACHE_PATH
    now = time.time() if now is None else now
    expanded = [os.path.expanduser(path) for path in paths]
    free = _free_bytes(expanded)
    cached = _load_cache(cache_path, paths)
    if cached is not None:
        measured_at, cached_free, dirs = cached
        if 0 <= now - measured_at < DU_CACHE_SECONDS and free - cached_free < DU_REFRESH_FREE_BYTES:
            return measured_at, dirs
    dirs = []
    for path, full in zip(paths, expanded):
        if os.path.isdir(full):
            size, truncated = du(full)
            dirs.append(BigDir(path, size, truncated))
    dirs.sort(key=lambda d: -d.bytes)
    _save_cache(cache_path, {
        "paths": list(paths),
        "measured_at": now,
        "free_bytes": free,
        "dirs": [dataclasses.asdict(d) for d in dirs],
    })
    return now, dirs


def _trees(procs):
    """procs を種類の木に束ね、(頂点, 木のプロセス) の並びを返す"""
    by_pid = {p.pid: p for p in procs}
    trees = {}
    for p in procs:
        head = _head(p, by_pid)
        trees.setdefault(head.pid, (head, []))[1].append(p)
    return list(trees.values())


def _head(proc, by_pid):
    """proc が入る木の頂点。親 (shell は素通り) が同じ種類の間、上へ辿る。
    shell は、いちばん近い shell でない祖先の木に入る (vite → sh → esbuild の sh)"""
    head, kind = proc, proc.kind
    for a in _ancestors(proc, by_pid):
        if a.kind == "shell":
            continue
        if kind == "shell":
            kind = a.kind
        if kind not in INHERITED_KINDS or a.kind != kind:
            break
        head = a
    return head


def _duplicate_devservers(trees, root):
    """同じ git root で開発サーバの木が 2 本以上。git root はパスで見る (worktree は別、同じ名前の別の場所も別)"""
    by_git_root = {}
    for head, members in trees:
        if head.kind == "devserver":
            git = git_root(head.cwd, root)
            if git is not None:
                by_git_root.setdefault(git, []).append((head, members))
    found = []
    for git, servers in by_git_root.items():
        if len(servers) < 2:
            continue
        names = "、".join(_server_name(head, members) for head, members in servers)
        found.append(Candidate(
            type="devserver-duplicate",
            summary=f"{_home(git)} で{KIND_LABELS['devserver']}が {len(servers)} 本 ({names})",
            pids=[head.pid for head, _ in servers],
            rss=sum(_rss(members) for _, members in servers),
            swap_bytes=sum(_swap(members) for _, members in servers),
        ))
    return found


def _long_chromes(trees, session_of, uptime, clock_ticks, root):
    """セッションの子孫の chrome 系で、起動から LONG_CHROME_SECONDS 以上。頂点 (本体) の起動時刻で見る
    (renderer は作り直されて新しいことが多い)"""
    if uptime is None:
        return []
    found = []
    for head, members in trees:
        session = session_of.get(head.pid)
        if head.kind != "chrome" or session is None:
            continue
        age = uptime - head.starttime / clock_ticks
        if age < LONG_CHROME_SECONDS:
            continue
        where = place(_repo(session.cwd, root), session.cwd)
        found.append(Candidate(
            type="long-chrome",
            summary=(
                f"Chrome が {int(age // 3600)} 時間開きっぱなし: pid {head.pid}{times(len(members))}"
                f" (セッション pid {session.root_pid} {where})"
            ),
            pids=[head.pid],
            rss=_rss(members),
            swap_bytes=_swap(members),
        ))
    return found


def _orphans(trees, by_pid, root):
    """親 (shell は素通り) が PID 1 / systemd --user になった開発サーバ・MCP・chrome 系と、
    作業ディレクトリが消えた (cwd が「 (deleted)」の) 開発サーバ・MCP・chrome 系・テスト用アプリ。後者はセッションの中も見る。
    systemd のサービス (cgroup が ….service) とその子、Chrome の crash 報告役は、意図した常駐なので出さない"""
    found = []
    for head, members in trees:
        if head.comm.startswith(CRASHPAD_COMM):
            continue
        reasons = []
        if head.kind in ORPHAN_KINDS:
            parent = _adoptive_parent(head, by_pid)
            if parent is not None:
                reasons.append(f"親が {parent}")
        if head.kind in DELETED_CWD_KINDS and head.cwd and head.cwd.endswith(DELETED_SUFFIX):
            reasons.append("作業ディレクトリが消えている")
        if not reasons or _in_service(head.pid, root):
            continue
        found.append(Candidate(
            type="orphan",
            summary=(
                f"孤児 ({'・'.join(reasons)}): {KIND_LABELS[head.kind]} pid {head.pid}{times(len(members))}"
                f" {_short_argv(head.cmdline) or head.comm}"
            ),
            pids=[head.pid],
            rss=_rss(members),
            swap_bytes=_swap(members),
        ))
    return found


def _duplicate_mcps(trees, session_of):
    """同じ MCP (頂点の argv が完全に一致) が 2 セッション以上に。本数 × MB"""
    by_argv = {}
    for head, members in trees:
        session = session_of.get(head.pid)
        if head.kind == "mcp" and session is not None and head.cmdline:
            by_argv.setdefault(tuple(head.cmdline), []).append((session.root_pid, head, members))
    found = []
    for argv, copies in by_argv.items():
        roots = {root_pid for root_pid, _, _ in copies}
        if len(roots) < 2:
            continue
        rss = sum(_rss(members) for _, _, members in copies)
        swap = sum(_swap(members) for _, _, members in copies)
        found.append(Candidate(
            type="mcp-duplicate",
            summary=(
                f"MCP の複製: {_short_argv(argv)} が {len(roots)} セッションに"
                f" {len(copies)} 本 × {format_mb((rss + swap) // len(copies))}"
            ),
            pids=[head.pid for _, head, _ in copies],
            rss=rss,
            swap_bytes=swap,
        ))
    return found


def _leftovers(procs, trees, by_pid, session_of, others, uptime, clock_ticks, root):
    """置き去り: 親 (shell は素通り) が PID 1 / systemd --user になった頂点で、起動から LEFTOVER_SECONDS 以上、
    木の合計 (RSS + swap) が LEFTOVER_BYTES 以上。種類は問わない (テストが起動して残ったアプリは other になる)。
    木は頂点から下の子孫を種類を問わず数え、Claude セッション (根の claude とその子孫) は頂点にも合計にも入れない。
    ほかの型 (others) で出た頂点は出さず、その木は合計から引く (同じ MB を 2 行で数えない)。
    cgroup が init.scope でない ….scope のものだけ (_in_scope)。Chrome の crash 報告役は孤児と同じく除く"""
    if uptime is None:
        return []
    members_of = {head.pid: members for head, members in trees}
    listed = {p.pid for c in others for pid in c.pids for p in members_of.get(pid, [])}
    children = {}
    for p in procs:
        children.setdefault(p.ppid, []).append(p)
    found = []
    for head in procs:
        if head.kind == "shell" or head.pid in session_of or head.pid in listed or head.comm.startswith(CRASHPAD_COMM):
            continue
        age = uptime - head.starttime / clock_ticks
        if age < LEFTOVER_SECONDS or _adoptive_parent(head, by_pid) is None:
            continue
        members = [p for p in _subtree(head, children, session_of) if p.pid not in listed]
        rss, swap = _rss(members), _swap(members)
        if rss + swap < LEFTOVER_BYTES or not _in_scope(head.pid, root):
            continue
        found.append(Candidate(
            type="leftover",
            summary=f"置き去り: {_leftover_command(head, members)} (pid {head.pid}、起動から {int(age // 3600)} 時間、親なし)",
            pids=[head.pid],
            rss=rss,
            swap_bytes=swap,
        ))
    return found


def _ignored_pids(procs, words):
    """words に当たるプロセスと、その子孫 (種類を問わない) の pid"""
    if not words:
        return set()
    children = {}
    for p in procs:
        children.setdefault(p.ppid, []).append(p)
    dropped = set()
    for p in procs:
        if p.pid not in dropped and is_ignored(p, words):
            dropped.update(q.pid for q in _subtree(p, children, dropped))
    return dropped


def _subtree(head, children, skip):
    """head と、その下の子孫全部 (種類を問わない)。skip の pid は入れず、その下も辿らない"""
    tree = [head]
    seen = {head.pid}
    for p in tree:
        for c in children.get(p.pid, []):
            # 親子が輪になっていても止まるように、一度入れたものは辿らない
            if c.pid not in seen and c.pid not in skip:
                seen.add(c.pid)
                tree.append(c)
    return tree


def _leftover_command(head, members):
    """頂点の argv。いちばん重いのが子孫 (shell は除く) なら、そのコマンドの型を「 → 」で添える
    (sh -c uv run … → uv run … → notesapp は「uv run … → python3 notesapp」)"""
    command = _short_argv(head.cmdline) or head.comm
    heaviest = max((p for p in members if p.kind != "shell"), key=lambda p: p.rss + p.swap)
    if heaviest.pid != head.pid:
        command += f" → {normalize_command(heaviest.comm, heaviest.cmdline)}"
    return command


def _merge_same_heads(found, trees):
    """同じ頂点に当たる候補 (孤児で、重複の 1 本でもある開発サーバなど) を 1 行にまとめる。
    型は「+」、理由 (各行の summary) は「・」でつなぎ、MB は木を 1 回ずつ数える"""
    groups = []
    for c in found:
        joined = [c]
        for group in [g for g in groups if set(c.pids) & {pid for m in g for pid in m.pids}]:
            groups.remove(group)
            joined = group + joined
        groups.append(joined)
    members_of = {head.pid: members for head, members in trees}
    merged = []
    for group in groups:
        if len(group) == 1:
            merged.append(group[0])
            continue
        pids = list(dict.fromkeys(pid for c in group for pid in c.pids))
        merged.append(Candidate(
            type="+".join(dict.fromkeys(c.type for c in group)),
            summary="・".join(c.summary for c in group),
            pids=pids,
            rss=sum(_rss(members_of[pid]) for pid in pids),
            swap_bytes=sum(_swap(members_of[pid]) for pid in pids),
        ))
    return merged


def _adoptive_parent(proc, by_pid):
    """親 (shell は素通り) が PID 1 なら "PID 1"、systemd --user なら "systemd --user"、ほかは None"""
    top = proc
    for a in _ancestors(proc, by_pid):
        if a.kind != "shell":
            break
        top = a
    if top.ppid == 1:
        return "PID 1"
    parent = by_pid.get(top.ppid)
    if parent is not None and parent.comm == "systemd" and "--user" in parent.cmdline:
        return "systemd --user"
    return None


def _in_service(pid, root):
    """cgroup が systemd のサービス (….service) か。systemd --user のサービスとその子は、意図して常駐させているもの"""
    return any(unit.endswith(".service") for unit in _cgroup_units(pid, root))


def _in_scope(pid, root):
    """cgroup が init.scope でない systemd の scope (ログインの session-N.scope、端末から起こした vte-spawn-….scope 等) で、
    サービスでもないか。systemd の無いところ (WSL・コンテナ) は unit 名が付かず、常駐させたデーモンと見分けられないので False"""
    units = _cgroup_units(pid, root)
    return any(u.endswith(".scope") and u != "init.scope" for u in units) and not any(u.endswith(".service") for u in units)


def _cgroup_units(pid, root):
    """cgroup のパスの末尾 (systemd の unit 名) の集まり。cgroup v1 は階層ごとに 1 行ある。読めなければ空"""
    try:
        with open(os.path.join(root, "proc", str(pid), "cgroup"), errors="replace") as f:
            return {os.path.basename(line.rstrip("\n").split(":", 2)[-1]) for line in f}
    except OSError:
        return set()


def _read_uptime(root):
    """起動からの秒数。読めなければ None (長時間の chrome は判定しない)"""
    try:
        with open(os.path.join(root, "proc/uptime")) as f:
            return float(f.read().split()[0])
    except (OSError, ValueError, IndexError):
        return None


def _server_name(head, members):
    port = _port(members)
    return f"pid {head.pid} :{port}" if port else f"pid {head.pid}"


def _port(members):
    """木の argv にある --port の値 (最初に見つけたもの)。無ければ None"""
    for p in members:
        # npm は process.title で argv を 1 つの文字列に書き換える
        words = [word for arg in p.cmdline for word in arg.split()]
        for i, word in enumerate(words):
            if word == "--port" and i + 1 < len(words):
                return words[i + 1]
            if word.startswith("--port="):
                return word[len("--port="):]
    return None


def _short_argv(argv):
    text = " ".join(_home(arg) for arg in argv)
    if len(text) <= MAX_ARGV_LEN:
        return text
    head = MAX_ARGV_LEN // 3
    return text[:head] + "…" + text[-(MAX_ARGV_LEN - head - 1):]


def _rss(members):
    return sum(p.rss for p in members)


def _swap(members):
    return sum(p.swap for p in members)


def _repo(cwd, root):
    return repo_name(_under(root, cwd)) if cwd else None


def _under(root, path):
    return os.path.join(root, path.lstrip("/"))


def _home(path):
    home = os.path.expanduser("~")
    if path == home or path.startswith(home + "/"):
        return "~" + path[len(home):]
    return path


def _free_bytes(paths):
    """paths が載っているファイルシステムの空きの合計 (同じファイルシステムは 1 回だけ数える)"""
    free = {}
    for path in paths:
        try:
            free[os.stat(path).st_dev] = _statvfs_free_bytes(path)
        except OSError:
            continue
    return sum(free.values())


def _load_cache(path, paths):
    """(測った時刻, そのときの空き, [BigDir])。無い・壊れている・測った場所が違うときは None"""
    try:
        with open(path) as f:
            data = json.load(f)
        if data["paths"] != list(paths):
            return None
        return float(data["measured_at"]), int(data["free_bytes"]), [BigDir(**d) for d in data["dirs"]]
    except (OSError, ValueError, KeyError, TypeError):
        return None


def _save_cache(path, data):
    # 同時に叩かれても壊れた中身を読ませないよう、別名に書いてから置き換える。書けなければ次も測る
    tmp = f"{path}.{os.getpid()}.tmp"
    try:
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(tmp, "w") as f:
            json.dump(data, f)
        os.replace(tmp, path)
    except OSError:
        with contextlib.suppress(OSError):
            os.unlink(tmp)
