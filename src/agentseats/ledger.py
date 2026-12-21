import contextlib
import dataclasses
import os
import pathlib
import sqlite3
import statistics
import time

from agentseats.metrics import read_metrics
from agentseats.paths import state_dir
from agentseats.sessions import _is_claude, group_sessions, read_procs

# 台帳のファイル名。置き場は AGENTSEATS_STATE_DIR、無ければ XDG_STATE_HOME (既定 ~/.local/state) の下の agentseats
LEDGER_NAME = "ledger.sqlite"
# 起動役: 型に名前を残さず、次の語を実行ファイルとして読み直す (node .../astro dev → astro dev)。
# サブコマンドを持つもの (bun run・tsx watch・uv run・pnpm dlx 等) は入れない
LAUNCHERS = {"node", "nodejs", "npx", "bunx", "pnpx"}
# サブコマンドの候補 (パスはファイル名にしたあと) がこれより長ければ捨てる
MAX_SUBCOMMAND_LEN = 64
DAY = 24 * 60 * 60
# 確定行を 1 行ずつ残す日数。これより古いものは型 × repo の集計に畳む
KEEP_DAYS = 30
# 指標を 1 行残す間隔 (秒)
SAMPLE_SECONDS = 60
# 1 本の見込みを台帳の中央値に切り替える、確定したセッションの数
MIN_SESSIONS = 3
# 1 本の見込みに数えるセッションの、生きていた秒数の下限。これより短いもの (statusline・hook・cron の claude -p 等) は外す
MIN_SESSION_SECONDS = 5 * 60
# 引数なしの agentseats が、書き込み中の台帳を待つ長さ (秒)。過ぎたら台帳なしで続ける
READ_TIMEOUT = 0.02
# record と ledger が、他の record の書き込みを待つ長さ (秒)
WRITE_TIMEOUT = 5.0

SCHEMA = (
    # 生きているもの。session = 1 はセッションの合計 (pid と starttime は根のもの)、0 はプロセス 1 本。
    # repo は git の外なら空文字 (主キーと集計で NULL 同士が別物にならないように)
    """CREATE TABLE IF NOT EXISTS live (
        pid INTEGER NOT NULL,
        starttime INTEGER NOT NULL,
        session INTEGER NOT NULL,
        command TEXT NOT NULL,
        repo TEXT NOT NULL,
        peak_rss INTEGER NOT NULL,
        first_seen REAL NOT NULL,
        last_seen REAL NOT NULL,
        PRIMARY KEY (pid, starttime, session)
    )""",
    # 消えて確定したもの
    """CREATE TABLE IF NOT EXISTS runs (
        session INTEGER NOT NULL,
        command TEXT NOT NULL,
        repo TEXT NOT NULL,
        peak_rss INTEGER NOT NULL,
        seconds REAL NOT NULL,
        ended_at REAL NOT NULL
    )""",
    "CREATE INDEX IF NOT EXISTS runs_ended_at ON runs (ended_at)",
    "CREATE INDEX IF NOT EXISTS runs_session ON runs (session, peak_rss)",
    # KEEP_DAYS より古い確定行を畳んだもの
    """CREATE TABLE IF NOT EXISTS rollups (
        session INTEGER NOT NULL,
        command TEXT NOT NULL,
        repo TEXT NOT NULL,
        count INTEGER NOT NULL,
        median_rss INTEGER NOT NULL,
        max_rss INTEGER NOT NULL,
        last_seen REAL NOT NULL,
        PRIMARY KEY (session, command, repo)
    )""",
    """CREATE TABLE IF NOT EXISTS samples (
        at REAL NOT NULL,
        mem_available_bytes INTEGER NOT NULL,
        psi_some_avg10 REAL,
        disk_free_bytes INTEGER NOT NULL,
        temp_c REAL
    )""",
    "CREATE INDEX IF NOT EXISTS samples_at ON samples (at)",
)


@dataclasses.dataclass
class Entry:
    command: str
    session: bool  # True はセッションの合計 (command は根の claude)
    repo: str | None
    count: int
    median_rss: int
    max_rss: int
    last_seen: str  # 最後に確定した日 (YYYY-MM-DD、ローカル時刻)


def ledger_path():
    return os.path.join(state_dir(), LEDGER_NAME)


def normalize_command(comm, cmdline):
    """コマンドの型: 実行ファイルの basename + 最初のサブコマンド (先頭が - でない語、パスはファイル名だけ)。
    node・npx 等の起動役は飛ばす。claude 系はプロンプト全文を持つので cmdline を見ず comm だけにする。
    サブコマンドの候補が空白・改行を含むか長すぎれば捨てる (bash -c '...' → bash)"""
    if _is_claude(comm):
        return comm
    if len(cmdline) == 1 and _has_space(cmdline[0]):
        # process.title で argv が 1 つの文字列に書き換えられたもの (npm exec x・chrome 等)。
        # 語の切れ目が分からないので、先頭の語だけを実行ファイルとする
        cmdline = cmdline[0].split()[:1]
    if not cmdline:
        return comm
    exe = _basename(cmdline[0]) or comm
    words = [w for w in cmdline[1:] if not w.startswith("-")]
    while exe in LAUNCHERS and words and _subcommand(words[0]):
        exe, words = _subcommand(words[0]), words[1:]
    sub = _subcommand(words[0]) if words else None
    return f"{exe} {sub}" if sub else exe


def repo_name(cwd):
    """cwd の git root の repo 名。git worktree (.git がファイル) は gitdir の commondir を辿って本体の repo 名にする。
    commondir が無い (submodule など)・辿れないときは git root のディレクトリ名。git の外なら None"""
    if not cwd:
        return None
    d = cwd
    while True:
        dot_git = os.path.join(d, ".git")
        if os.path.isdir(dot_git):
            return os.path.basename(d)
        if os.path.isfile(dot_git):
            return _common_repo_name(dot_git) or os.path.basename(d)
        parent = os.path.dirname(d)
        if parent == d:
            return None
        d = parent


def record(path=None, root="/", now=None, self_pid=None):
    """1 回サンプリングして台帳に書く。生きているプロセスとセッションはピーク RSS を更新し
    (pid + starttime で同一判定)、消えたものは 1 行確定する。指標は 1 分に 1 行。KEEP_DAYS より古い確定行は畳む"""
    path = path or ledger_path()
    now = time.time() if now is None else now
    seen = _observe(read_procs(root), self_pid)
    os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
    with contextlib.closing(sqlite3.connect(path, timeout=WRITE_TIMEOUT, isolation_level=None)) as conn, conn:
        # 同時に呼ばれても live を二重に確定しないよう、読む前に書き込みの鍵を取る
        conn.execute("BEGIN IMMEDIATE")
        for statement in SCHEMA:
            conn.execute(statement)
        _update_live(conn, seen, now)
        if _sample_due(conn, now):
            _add_sample(conn, read_metrics(root), now)
        fold(conn, now)


def fold(conn, now):
    """KEEP_DAYS より古い確定行を型 × repo の集計 (回数・中央値・最大) に畳んで消す。
    境目は UTC の日の始まりにそろえ、1 日分をまとめて畳む (10 秒ごとに 1 行ずつ混ぜると中央値が平均に寄るので)。
    既にある集計との中央値は、回数で重み付けした平均で混ぜる (近似)"""
    cutoff = (now - KEEP_DAYS * DAY) // DAY * DAY
    old = _summaries(conn.execute(
        "SELECT session, command, repo, peak_rss, ended_at FROM runs WHERE ended_at < ?", (cutoff,)
    ))
    for key, summary in old.items():
        row = conn.execute(
            "SELECT count, median_rss, max_rss, last_seen FROM rollups WHERE session = ? AND command = ? AND repo = ?",
            key,
        ).fetchone()
        conn.execute("INSERT OR REPLACE INTO rollups VALUES (?, ?, ?, ?, ?, ?, ?)", (*key, *_merge(row, summary)))
    conn.execute("DELETE FROM runs WHERE ended_at < ?", (cutoff,))


def entries(path=None):
    """型 × repo ごとのピーク RSS (回数・中央値・最大・最後に見た日)。直近の確定行と畳んだ集計を合わせる。
    セッションの合計を先に、中央値の大きい順。台帳が無ければ空。読むだけで書かない"""
    path = path or ledger_path()
    if not os.path.exists(path):
        return []
    with contextlib.closing(_connect_readonly(path, WRITE_TIMEOUT)) as conn:
        # 最初の record が途中で止まると、表を作るところからロールバックされて中身の無いファイルが残る
        if not conn.execute("SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'runs'").fetchone():
            return []
        merged = _summaries(conn.execute("SELECT session, command, repo, peak_rss, ended_at FROM runs"))
        for session, command, repo, *summary in conn.execute(
            "SELECT session, command, repo, count, median_rss, max_rss, last_seen FROM rollups"
        ):
            key = (session, command, repo)
            merged[key] = _merge(merged.get(key), tuple(summary))
    rows = [
        Entry(
            command=command,
            session=bool(session),
            repo=repo or None,
            count=count,
            median_rss=median,
            max_rss=peak,
            last_seen=time.strftime("%Y-%m-%d", time.localtime(last)),
        )
        for (session, command, repo), (count, median, peak, last) in merged.items()
    ]
    rows.sort(key=lambda e: (not e.session, -e.median_rss, e.command, e.repo or ""))
    return rows


def session_estimate(path=None):
    """1 本の見込み (バイト)。session_median の中央値だけ。使えないときは None"""
    median = session_median(path)
    return None if median is None else median[0]


def session_median(path=None):
    """確定したセッションの合計 (直近 KEEP_DAYS 日、MIN_SESSION_SECONDS 以上生きたもの) の (中央値 (バイト), 本数)。
    MIN_SESSIONS 本未満のとき、台帳が無い・壊れている・ロックされているときは None。読むだけで、ファイルも作らない"""
    try:
        with contextlib.closing(_connect_readonly(path or ledger_path(), READ_TIMEOUT)) as conn:
            rows = conn.execute(
                "SELECT peak_rss FROM runs WHERE session = 1 AND seconds >= ?", (MIN_SESSION_SECONDS,)
            )
            peaks = [peak for (peak,) in rows]
    except sqlite3.Error:
        return None
    if len(peaks) < MIN_SESSIONS:
        return None
    return round(statistics.median(peaks)), len(peaks)


def _observe(procs, self_pid):
    """(pid, starttime, session) → (代表する Proc, RSS)。プロセス 1 本ずつと、セッションの合計 (根で代表する)。
    自分と、それを起動したシェルは group_sessions が外す"""
    by_pid = {p.pid: p for p in procs}
    sessions, outside = group_sessions(procs, self_pid=self_pid)
    seen = {}
    for p in [q for s in sessions for q in s.procs] + outside:
        # カーネルスレッドと zombie は cmdline が空
        if p.cmdline:
            seen[(p.pid, p.starttime, 0)] = (p, p.rss)
    for s in sessions:
        root = by_pid[s.root_pid]
        seen[(root.pid, root.starttime, 1)] = (root, s.total_rss)
    return seen


def _update_live(conn, seen, now):
    live = {tuple(row) for row in conn.execute("SELECT pid, starttime, session FROM live")}
    conn.executemany(
        "UPDATE live SET peak_rss = MAX(peak_rss, ?), last_seen = ? WHERE pid = ? AND starttime = ? AND session = ?",
        [(rss, now, *key) for key, (_, rss) in seen.items() if key in live],
    )
    # 型と repo は初めて見たときに決める (消える頃には cwd が「(deleted)」で辿れないことがある)
    repos = {}
    for key, (proc, rss) in seen.items():
        if key in live:
            continue
        if proc.cwd not in repos:
            repos[proc.cwd] = repo_name(proc.cwd) or ""
        conn.execute(
            "INSERT INTO live VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            (*key, normalize_command(proc.comm, proc.cmdline), repos[proc.cwd], rss, now, now),
        )
    # 消えたものは、最後に見た時刻で確定する
    gone = [key for key in live if key not in seen]
    conn.executemany(
        "INSERT INTO runs SELECT session, command, repo, peak_rss, last_seen - first_seen, last_seen FROM live"
        " WHERE pid = ? AND starttime = ? AND session = ?",
        gone,
    )
    conn.executemany("DELETE FROM live WHERE pid = ? AND starttime = ? AND session = ?", gone)


def _sample_due(conn, now):
    (last,) = conn.execute("SELECT MAX(at) FROM samples").fetchone()
    return last is None or last // SAMPLE_SECONDS != now // SAMPLE_SECONDS


def _add_sample(conn, metrics, now):
    conn.execute(
        "INSERT INTO samples VALUES (?, ?, ?, ?, ?)",
        (now, metrics.mem_available_bytes, metrics.psi_some_avg10, metrics.disk_free_bytes, metrics.temps_c),
    )


def _summaries(rows):
    """(session, command, repo, peak_rss, ended_at) の並びを (session, command, repo) →
    (回数, 中央値, 最大, 最後の ended_at) にまとめる"""
    groups = {}
    for session, command, repo, peak, ended in rows:
        peaks, ends = groups.setdefault((session, command, repo), ([], []))
        peaks.append(peak)
        ends.append(ended)
    return {
        key: (len(peaks), round(statistics.median(peaks)), max(peaks), max(ends))
        for key, (peaks, ends) in groups.items()
    }


def _merge(a, b):
    """(回数, 中央値, 最大, 最後の時刻) を 2 つ合わせる。中央値は回数で重み付けした平均 (近似)"""
    if a is None:
        return b
    count = a[0] + b[0]
    return count, round((a[1] * a[0] + b[1] * b[0]) / count), max(a[2], b[2]), max(a[3], b[3])


def _connect_readonly(path, timeout):
    # mode=ro は、無いファイルを作らずに失敗する
    uri = pathlib.Path(os.path.abspath(path)).as_uri() + "?mode=ro"
    return sqlite3.connect(uri, uri=True, timeout=timeout)


def _common_repo_name(dot_git):
    """worktree の .git ファイル (gitdir: <本体>/.git/worktrees/<名前>) から、commondir を辿って本体の repo 名を出す。
    本体が bare repo (/x/agentseats.git) ならそのディレクトリ名。辿れないときは None"""
    try:
        with open(dot_git, errors="replace") as f:
            line = f.readline()
        if not line.startswith("gitdir:"):
            return None
        gitdir = os.path.join(os.path.dirname(dot_git), line[len("gitdir:"):].strip())
        with open(os.path.join(gitdir, "commondir"), errors="replace") as f:
            common = os.path.normpath(os.path.join(gitdir, f.read().strip()))
    except OSError:
        return None
    if not os.path.isdir(common):
        return None
    if os.path.basename(common) == ".git":
        return os.path.basename(os.path.dirname(common))
    return os.path.basename(common)


def _subcommand(word):
    """サブコマンドの候補をファイル名にする。空白・改行を含むか長すぎれば None (スクリプトやプロンプトの断片)"""
    if _has_space(word):
        return None
    name = _basename(word)
    if not name or len(name) > MAX_SUBCOMMAND_LEN:
        return None
    return name


def _basename(word):
    # ログインシェルの argv[0] は -bash
    return os.path.basename(word).lstrip("-")


def _has_space(word):
    # str.isspace は全角空白 (U+3000) と改行も含む
    return any(c.isspace() for c in word)
