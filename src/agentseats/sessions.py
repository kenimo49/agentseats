import dataclasses
import os

SHELLS = {"bash", "zsh", "sh", "dash"}
# 自分の cmdline で other になったプロセスが、いちばん近い祖先から継ぐ種類 (self・shell は渡さない)
INHERITED_KINDS = {"chrome", "test-app", "devserver", "mcp", "lsp"}
# 語の単位で照合する (vite で vitest を拾わないように)。vite preview は ("vite",) が拾う
DEVSERVER_WORDS = [
    ("astro", "dev"), ("astro", "preview"), ("vite",), ("next", "dev"), ("wrangler", "dev"), ("npm", "run", "dev"),
]
# node が起動するスクリプトの拡張子。語のファイル名から外して照合する (astro.mjs preview → astro preview)
SCRIPT_SUFFIXES = (".js", ".mjs", ".cjs")


@dataclasses.dataclass
class Proc:
    pid: int
    comm: str
    ppid: int
    starttime: int  # 起動からの clock tick (stat の 22 番目)
    cmdline: list[str]
    rss: int  # バイト
    cwd: str | None  # cwd の readlink。消えたディレクトリは末尾が " (deleted)"
    swap: int = 0  # バイト (status の VmSwap)。行が無ければ 0
    kind: str | None = None  # group_sessions が埋める


@dataclasses.dataclass
class Session:
    root_pid: int
    cwd: str | None
    total_rss: int
    by_kind: dict
    procs: list


def read_procs(root="/"):
    """root 下の proc/<pid> から全プロセスを読む。途中で消えたプロセス・権限で読めないプロセスは飛ばす"""
    proc_dir = os.path.join(root, "proc")
    procs = []
    for pid in sorted(int(name) for name in os.listdir(proc_dir) if name.isdigit()):
        try:
            procs.append(_read_proc(os.path.join(proc_dir, str(pid))))
        except OSError:
            continue
    return procs


def classify(proc):
    """comm と cmdline だけで決まる種類。祖先からの継承は group_sessions で行う"""
    # claude の cmdline は `--chrome` やプロンプト全文を持つので、cmdline を見る前に決める
    if _is_claude(proc.comm):
        return "self"
    # Bash ツールのラッパーは打ったコマンドの全文を持つので、cmdline を見ずに決める
    if proc.comm in SHELLS:
        return "shell"
    cmdline = " ".join(proc.cmdline)
    if any(word in cmdline for word in ("chrome", "chromium", "headless_shell")):
        return "chrome"
    if any(word in cmdline for word in ("vitest", "jest", "playwright test", "pytest")) or "playwright" in proc.cmdline:
        return "test-app"
    words = [_script_name(word) for arg in proc.cmdline for word in arg.split()]
    if any(_contains_run(words, run) for run in DEVSERVER_WORDS):
        return "devserver"
    if "mcp" in cmdline:
        return "mcp"
    if any(word in cmdline for word in ("tsserver", "pyright", "language-server")):
        return "lsp"
    return "other"


def group_sessions(procs, self_pid=None):
    """procs を Claude セッションごとに束ね、(セッションのリスト, セッション外のプロセスのリスト) を返す。
    自分 (self_pid、既定は os.getpid()) と、それを起動したシェルはどちらにも入れない"""
    if self_pid is None:
        self_pid = os.getpid()
    by_pid = {p.pid: p for p in procs}
    children = {}
    for p in procs:
        children.setdefault(p.ppid, []).append(p)
    own = {p.pid: classify(p) for p in procs}
    skip = _self_and_shells(self_pid, by_pid)

    def kind_of(p):
        if own[p.pid] != "other":
            return own[p.pid]
        for a in _ancestors(p, by_pid):
            if own[a.pid] in INHERITED_KINDS:
                return own[a.pid]
            # claude の上 (セッションの外) からは継がない
            if own[a.pid] == "self":
                break
        return "other"

    tagged = {p.pid: dataclasses.replace(p, kind=kind_of(p)) for p in procs}
    sessions = []
    in_session = set()
    for p in procs:
        # 祖先に claude がいれば根にしない (claude → bash → claude -p は外側のセッションに入る)
        if own[p.pid] != "self" or any(own[a.pid] == "self" for a in _ancestors(p, by_pid)):
            continue
        tree = [p]
        in_session.add(p.pid)
        for q in tree:
            for c in children.get(q.pid, []):
                # 親子が輪になっていても止まるように、一度入れたものは辿らない
                if c.pid not in in_session:
                    in_session.add(c.pid)
                    tree.append(c)
        members = [tagged[q.pid] for q in tree if q.pid not in skip]
        by_kind = {}
        for m in members:
            by_kind[m.kind] = by_kind.get(m.kind, 0) + m.rss
        sessions.append(Session(
            root_pid=p.pid,
            cwd=p.cwd,
            total_rss=sum(m.rss for m in members),
            by_kind=by_kind,
            procs=members,
        ))
    outside = [tagged[p.pid] for p in procs if p.pid not in in_session and p.pid not in skip]
    return sessions, outside


def _read_proc(path):
    with open(os.path.join(path, "stat"), errors="replace") as f:
        stat = f.read()
    # comm は空白や ) を含みうるので、最後の ") " で切る
    pid, _, rest = stat.partition(" (")
    comm, _, rest = rest.rpartition(") ")
    fields = rest.split()
    with open(os.path.join(path, "cmdline"), "rb") as f:
        cmdline = f.read().rstrip(b"\0")
    try:
        cwd = os.readlink(os.path.join(path, "cwd"))
    except OSError:
        cwd = None
    rss, swap = _read_vm(path)
    return Proc(
        pid=int(pid),
        comm=comm,
        ppid=int(fields[1]),
        starttime=int(fields[19]),
        cmdline=cmdline.decode(errors="replace").split("\0") if cmdline else [],
        rss=rss,
        cwd=cwd,
        swap=swap,
    )


def _read_vm(path):
    """status の (VmRSS, VmSwap) をバイトで。カーネルスレッドには両方、古いカーネルには VmSwap が無いので、無いものは 0"""
    found = {}
    with open(os.path.join(path, "status"), errors="replace") as f:
        for line in f:
            key, _, value = line.partition(":")
            if key in ("VmRSS", "VmSwap"):
                found[key] = int(value.split()[0]) * 1024
    return found.get("VmRSS", 0), found.get("VmSwap", 0)


def _is_claude(comm):
    # claude-latest なども含める。claude.exe (Chrome の native host) は含めない
    return comm == "claude" or comm.startswith("claude-")


def _script_name(word):
    name = os.path.basename(word)
    stem, suffix = os.path.splitext(name)
    return stem if suffix in SCRIPT_SUFFIXES else name


def _contains_run(words, run):
    return any(tuple(words[i:i + len(run)]) == run for i in range(len(words)))


def _ancestors(proc, by_pid):
    """親から順に祖先を返す。読む間に pid が使い回されて親子が輪になっても止まる"""
    seen = {proc.pid}
    parent = by_pid.get(proc.ppid)
    while parent is not None and parent.pid not in seen:
        yield parent
        seen.add(parent.pid)
        parent = by_pid.get(parent.ppid)


def _self_and_shells(self_pid, by_pid):
    skip = {self_pid}
    if self_pid in by_pid:
        for a in _ancestors(by_pid[self_pid], by_pid):
            if a.comm not in SHELLS:
                break
            skip.add(a.pid)
    return skip
