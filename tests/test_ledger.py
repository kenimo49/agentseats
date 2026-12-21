import configparser
import contextlib
import io
import json
import os
import shutil
import sqlite3
import tempfile
import time
import unittest
from unittest import mock

from agentseats import ledger
from agentseats.cli import main
from agentseats.ledger import entries, fold, normalize_command, record, repo_name, session_estimate, session_median
from agentseats.metrics import Metrics
from agentseats.sessions import read_procs

HERE = os.path.dirname(os.path.abspath(__file__))
FIXTURE = os.path.join(HERE, "fixtures", "procs")
CONTRIB = os.path.join(os.path.dirname(HERE), "contrib", "systemd")
KIB = 1024
MIB = 1024 ** 2
GIB = 1024 ** 3
DAY = 24 * 60 * 60
T0 = 1_800_000_000.0  # 2027-01-15 08:00 UTC (分の始まり)
# fixture の中で agentseats を演じるプロセス (セッション A の Bash ツール 150 の子)
SELF_PID = 151


def metrics(**overrides):
    """全指標が緑の Metrics (MemAvailable 2.5GB)。変えたいところだけ渡す"""
    values = dict(
        mem_available_bytes=int(2.5 * GIB),
        psi_some_avg10=0.0,
        psi_full_avg10=0.0,
        pswpin=0,
        pswpout=0,
        disk_free_bytes=50 * GIB,
        temps_c=50.0,
        throttle_count=0,
        is_wsl=False,
    )
    values.update(overrides)
    return Metrics(**values)


def write_proc(root, pid, comm, argv, rss, ppid=1, starttime=None, cwd=None):
    """root/proc/<pid> に stat・cmdline・status (と cwd のリンク) を書く。rss はバイト"""
    d = os.path.join(root, "proc", str(pid))
    os.makedirs(d)
    with open(os.path.join(d, "stat"), "w") as f:
        f.write(f"{pid} ({comm}) S {ppid} {pid} {pid} 0 -1 4194304 0 0 0 0 0 0 0 0 20 0 1 0 "
                f"{pid if starttime is None else starttime} 0 0\n")
    with open(os.path.join(d, "cmdline"), "wb") as f:
        f.write(b"\0".join(arg.encode() for arg in argv) + b"\0")
    with open(os.path.join(d, "status"), "w") as f:
        f.write(f"Name:\t{comm}\nVmRSS:\t{rss // KIB} kB\n")
    if cwd is not None:
        os.symlink(cwd, os.path.join(d, "cwd"))


def set_rss(root, pid, rss):
    with open(os.path.join(root, "proc", str(pid), "status"), "w") as f:
        f.write(f"VmRSS:\t{rss // KIB} kB\n")


class LedgerTestCase(unittest.TestCase):
    """台帳の置き場を一時ディレクトリにし、指標の読み取りを差し替える"""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = tmp.name
        self.state_dir = os.path.join(tmp.name, "state")
        patcher = mock.patch.dict(os.environ, {"AGENTSEATS_STATE_DIR": self.state_dir})
        patcher.start()
        self.addCleanup(patcher.stop)
        patcher = mock.patch("agentseats.ledger.read_metrics", return_value=metrics())
        self.read_metrics = patcher.start()
        self.addCleanup(patcher.stop)
        self.path = os.path.join(self.state_dir, "ledger.sqlite")

    def record(self, root, now, self_pid=SELF_PID):
        record(root=root, now=now, self_pid=self_pid)

    def query(self, sql, *params):
        with contextlib.closing(sqlite3.connect(self.path)) as conn:
            return conn.execute(sql, params).fetchall()

    def runs(self):
        return self.query(
            "SELECT session, command, repo, peak_rss, seconds, ended_at FROM runs ORDER BY session, command"
        )

    def fixture_copy(self, name, without=()):
        """fixtures/procs の写し。without の pid は消えたことにする"""
        root = os.path.join(self.tmp, name)
        shutil.copytree(FIXTURE, root, symlinks=True)
        for pid in without:
            shutil.rmtree(os.path.join(root, "proc", str(pid)))
        return root

    def empty_root(self, name):
        root = os.path.join(self.tmp, name)
        os.makedirs(os.path.join(root, "proc"))
        return root


class NormalizeTest(unittest.TestCase):
    def test_spec_examples(self):
        astro = ["node", "/home/user/repos/site/node_modules/.bin/astro", "dev", "--port", "4321"]
        self.assertEqual(normalize_command("node", astro), "astro dev")
        self.assertEqual(
            normalize_command("python3", ["python3", "bench/run.py", "--config", "a.yaml"]), "python3 run.py"
        )
        self.assertEqual(normalize_command("npm exec vite", ["npx", "vite"]), "vite")

    def test_claude_uses_comm_only(self):
        prompt = "あなたは実装前の確認役です。\n仕様を読んで…"
        self.assertEqual(
            normalize_command("claude-latest", ["/home/user/.local/bin/claude-latest", "-p", prompt]), "claude-latest"
        )
        self.assertEqual(normalize_command("claude", ["claude", "--chrome", "--resume"]), "claude")
        self.assertEqual(normalize_command("claude", ["claude", "mcp", "list"]), "claude")

    def test_bash_tool_wrapper_is_bash(self):
        # 130・150・210 は bash -c "source … && eval '…' && pwd -P >| /tmp/claude-a130-cwd"
        procs = {p.pid: p for p in read_procs(root=FIXTURE)}
        for pid in (130, 150, 210):
            with self.subTest(pid=pid):
                self.assertEqual(normalize_command(procs[pid].comm, procs[pid].cmdline), "bash")

    def test_inline_script_is_dropped(self):
        self.assertEqual(normalize_command("python3", ["python3", "-c", "import x; x.run()"]), "python3")
        self.assertEqual(normalize_command("sh", ["sh", "-c", "cd /x\nmake"]), "sh")
        self.assertEqual(normalize_command("python3", ["python3", "-c", "print(1)　"]), "python3")
        self.assertEqual(normalize_command("node", ["node", "-e", "const a = 1"]), "node")

    def test_long_subcommand_is_dropped(self):
        # パスはファイル名にしてから数える (65 文字は捨て、64 文字は残す)
        self.assertEqual(normalize_command("python3", ["python3", "/x/" + "a" * 62 + ".py"]), "python3")
        name = "a" * 61 + ".py"
        self.assertEqual(normalize_command("python3", ["python3", "/x/" + name]), "python3 " + name)

    def test_options_are_skipped(self):
        self.assertEqual(normalize_command("python3", ["python3", "-m", "http.server", "8000"]), "python3 http.server")
        self.assertEqual(
            normalize_command("node", ["node", "--max-old-space-size=4096", "/x/.bin/astro", "dev", "--port", "4321"]),
            "astro dev",
        )

    def test_launchers(self):
        self.assertEqual(normalize_command("node", ["bunx", "vite"]), "vite")
        self.assertEqual(normalize_command("node", ["pnpx", "-y", "vite", "build"]), "vite build")
        self.assertEqual(normalize_command("node", ["node", "/x/node_modules/.bin/excalidraw-mcp"]), "excalidraw-mcp")
        # サブコマンドを持つものは起動役にしない
        self.assertEqual(normalize_command("uv", ["uv", "run", "--directory", "/x/pv", "snippets-mcp"]), "uv run")
        self.assertEqual(normalize_command("node", ["node"]), "node")

    def test_process_title_is_first_word(self):
        # process.title で argv が 1 つの文字列になったもの。語の切れ目が分からない
        self.assertEqual(normalize_command("npm exec slack-", ["npm exec slack-mcp"]), "npm")
        title = "/opt/google/chrome/chrome --type=renderer --user-agent=Mozilla/5.0 (X11; Linux)"
        self.assertEqual(normalize_command("chrome", [title]), "chrome")

    def test_login_shell(self):
        self.assertEqual(normalize_command("bash", ["-bash"]), "bash")

    def test_empty_cmdline_uses_comm(self):
        self.assertEqual(normalize_command("kthreadd", []), "kthreadd")
        self.assertEqual(normalize_command("x", [" "]), "x")


class RepoNameTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = tmp.name

    def mkdir(self, *parts):
        path = os.path.join(self.tmp, *parts)
        os.makedirs(path, exist_ok=True)
        return path

    def write(self, path, text):
        with open(path, "w") as f:
            f.write(text)

    def worktree(self, common, name, gitdir_text=None):
        """common (本体の .git か bare repo) に worktree <name> を作り、作業ディレクトリを返す"""
        gitdir = os.path.join(common, "worktrees", name)
        os.makedirs(gitdir)
        self.write(os.path.join(gitdir, "commondir"), "../..\n")
        work = self.mkdir("worktrees", name)
        self.write(os.path.join(work, ".git"), gitdir_text or f"gitdir: {gitdir}\n")
        return work

    def test_repo_root(self):
        self.mkdir("repos", "site", ".git")
        self.assertEqual(repo_name(self.mkdir("repos", "site")), "site")
        self.assertEqual(repo_name(self.mkdir("repos", "site", "src", "pages")), "site")

    def test_outside_git(self):
        self.assertIsNone(repo_name(self.mkdir("work")))
        self.assertIsNone(repo_name(None))

    def test_worktree_is_main_repo(self):
        main_git = self.mkdir("repos", "agentseats", ".git")
        work = self.worktree(main_git, "20261221-171539-agentseats-i5")
        self.assertEqual(repo_name(work), "agentseats")
        self.assertEqual(repo_name(os.path.join(work, "src")), "agentseats")

    def test_worktree_with_relative_gitdir(self):
        main_git = self.mkdir("repos", "kujitenbin", ".git")
        work = self.worktree(main_git, "run-1", gitdir_text="gitdir: ../../repos/kujitenbin/.git/worktrees/run-1\n")
        self.assertEqual(repo_name(work), "kujitenbin")

    def test_worktree_of_bare_repo(self):
        work = self.worktree(self.mkdir("x", "agentseats.git"), "run-1")
        self.assertEqual(repo_name(work), "agentseats.git")

    def test_submodule_without_commondir_is_git_root(self):
        self.mkdir("repos", "hub", ".git", "modules", "sub")
        sub = self.mkdir("repos", "hub", "sub")
        self.write(os.path.join(sub, ".git"), "gitdir: ../.git/modules/sub\n")
        self.assertEqual(repo_name(sub), "sub")

    def test_gone_gitdir_is_git_root(self):
        work = self.mkdir("worktrees", "run-2")
        self.write(os.path.join(work, ".git"), f"gitdir: {self.tmp}/nowhere/.git/worktrees/run-2\n")
        self.assertEqual(repo_name(work), "run-2")


class RecordTest(LedgerTestCase):
    def test_first_record_confirms_nothing(self):
        self.record(FIXTURE, T0)
        self.assertEqual(self.runs(), [])
        commands = {c for (c,) in self.query("SELECT command FROM live WHERE session = 0")}
        self.assertTrue({"astro dev", "claude", "claude-latest", "bash", "chrome", "python3 notesapp"} <= commands)
        self.assertEqual(
            self.query("SELECT pid, command, peak_rss FROM live WHERE session = 1 ORDER BY pid"),
            [(100, "claude", 1473 * KIB), (200, "claude", 713 * KIB)],
        )

    def test_skips_self_launching_shell_and_kernel_threads(self):
        self.record(FIXTURE, T0)
        pids = {pid for (pid,) in self.query("SELECT pid FROM live")}
        self.assertNotIn(SELF_PID, pids)
        self.assertNotIn(150, pids)
        self.assertNotIn(2, pids)
        self.assertIn(1, pids)

    def test_vanished_process_is_confirmed(self):
        # 2 回目は astro dev (120) が消えた fixtures
        self.record(FIXTURE, T0)
        self.record(self.fixture_copy("later", without=[120]), T0 + 10)
        self.assertEqual(self.runs(), [(0, "astro dev", "", 150 * KIB, 0.0, T0)])
        self.assertEqual(self.query("SELECT COUNT(*) FROM live WHERE pid = 120"), [(0,)])
        # セッション A は生きているので確定しない。合計のピークは 2 回の大きいほう (1 回目)
        self.assertEqual(self.query("SELECT peak_rss FROM live WHERE pid = 100 AND session = 1"), [(1473 * KIB,)])

    def test_peak_is_larger_of_two_samples(self):
        bigger = self.fixture_copy("bigger")
        set_rss(bigger, 120, 400 * KIB)
        self.record(bigger, T0)
        self.record(FIXTURE, T0 + 10)  # 150KB に減る
        self.record(self.fixture_copy("later", without=[120]), T0 + 20)
        self.assertEqual(self.runs(), [(0, "astro dev", "", 400 * KIB, 10.0, T0 + 10)])

    def test_session_is_confirmed_when_root_vanishes(self):
        self.record(FIXTURE, T0)
        self.record(self.fixture_copy("later", without=[200]), T0 + 10)
        # 子 (MCP・Bash ツール・claude-latest) は親を失っても生きているので確定しない
        self.assertEqual(
            self.runs(),
            [(0, "claude", "", 400 * KIB, 0.0, T0), (1, "claude", "", 713 * KIB, 0.0, T0)],
        )

    def test_reused_pid_is_another_process(self):
        self.record(FIXTURE, T0)
        reused = self.fixture_copy("reused", without=[120])
        write_proc(reused, 120, "node", ["node", "/x/server.js"], 50 * KIB, ppid=1, starttime=99999)
        self.record(reused, T0 + 10)
        self.assertEqual([r[1] for r in self.runs()], ["astro dev"])
        self.assertEqual(self.query("SELECT command, starttime FROM live WHERE pid = 120"), [("server.js", 99999)])

    def test_repo_is_decided_at_first_sight(self):
        repo = os.path.join(self.tmp, "repos", "site")
        os.makedirs(os.path.join(repo, ".git"))
        alive = self.empty_root("alive")
        write_proc(alive, 10, "claude", ["claude"], 300 * MIB, cwd=repo)
        write_proc(alive, 11, "node", ["node", "/x/.bin/astro", "dev"], 150 * MIB, ppid=10, cwd=repo)
        self.record(alive, T0, self_pid=0)
        # worktree が消えたあとは cwd を辿れない
        shutil.rmtree(repo)
        self.record(alive, T0 + 10, self_pid=0)
        self.record(self.empty_root("gone"), T0 + 20, self_pid=0)
        self.assertEqual(
            self.runs(),
            [
                (0, "astro dev", "site", 150 * MIB, 10.0, T0 + 10),
                (0, "claude", "site", 300 * MIB, 10.0, T0 + 10),
                (1, "claude", "site", 450 * MIB, 10.0, T0 + 10),
            ],
        )

    def test_metrics_once_a_minute(self):
        self.read_metrics.return_value = metrics(psi_some_avg10=1.5, temps_c=None)
        for t in (T0, T0 + 10, T0 + 59):
            self.record(FIXTURE, t)
        self.assertEqual(self.read_metrics.call_count, 1)
        self.record(FIXTURE, T0 + 60)
        self.assertEqual(self.read_metrics.call_count, 2)
        self.assertEqual(
            self.query("SELECT * FROM samples ORDER BY at"),
            [(T0, int(2.5 * GIB), 1.5, 50 * GIB, None), (T0 + 60, int(2.5 * GIB), 1.5, 50 * GIB, None)],
        )

    def test_record_command(self):
        with mock.patch("agentseats.ledger.read_procs", return_value=read_procs(root=FIXTURE)):
            self.assertEqual(main(["record"]), 0)
        self.assertTrue(os.path.exists(self.path))

    def test_interrupted_record_leaves_ledger_as_it_was(self):
        # 書き込みの最後 (畳む所) で Ctrl-C。確定しかけた astro dev ごとロールバックされ、前の 1 回のまま
        self.record(FIXTURE, T0)
        live = self.query("SELECT * FROM live ORDER BY pid, session")
        later = self.fixture_copy("later", without=[120])
        with mock.patch("agentseats.ledger.fold", side_effect=KeyboardInterrupt), self.assertRaises(KeyboardInterrupt):
            self.record(later, T0 + 10)
        self.assertEqual(self.query("PRAGMA integrity_check"), [("ok",)])
        self.assertEqual(self.query("SELECT * FROM live ORDER BY pid, session"), live)
        self.assertEqual(self.runs(), [])
        # 次の record は続きから書ける
        self.record(later, T0 + 20)
        self.assertEqual(self.runs(), [(0, "astro dev", "", 150 * KIB, 0.0, T0)])

    def test_record_command_ctrl_c_exits_130(self):
        out, err = io.StringIO(), io.StringIO()
        with (
            mock.patch("agentseats.ledger.read_procs", return_value=read_procs(root=FIXTURE)),
            mock.patch("agentseats.ledger.fold", side_effect=KeyboardInterrupt),
            contextlib.redirect_stdout(out),
            contextlib.redirect_stderr(err),
        ):
            self.assertEqual(main(["record"]), 130)
        self.assertEqual((out.getvalue(), err.getvalue()), ("", ""))
        # 最初の 1 回なので表を作るところからロールバックされ、中身の無いファイルが残る。ledger は空として読む
        self.assertEqual(self.query("SELECT COUNT(*) FROM sqlite_master"), [(0,)])
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            self.assertEqual(main(["ledger"]), 0)
        self.assertEqual(out.getvalue(), "台帳はまだ空 (agentseats record が貯める)\n")

    def test_record_command_fails_with_3(self):
        err = io.StringIO()
        with (
            mock.patch("agentseats.ledger.read_procs", side_effect=OSError("no proc")),
            contextlib.redirect_stderr(err),
        ):
            self.assertEqual(main(["record"]), 3)
        self.assertIn("記録できない", err.getvalue())


class FoldTest(LedgerTestCase):
    def setUp(self):
        super().setUp()
        # T0 に astro dev (150KB) が消えた
        self.later = self.fixture_copy("later", without=[120])
        self.record(FIXTURE, T0 - 10)
        self.record(self.later, T0)

    def test_31_days_old_row_is_folded(self):
        self.record(self.later, T0 + 31 * DAY)
        self.assertEqual(self.runs(), [])
        self.assertEqual(
            self.query("SELECT * FROM rollups"), [(0, "astro dev", "", 1, 150 * KIB, 150 * KIB, T0 - 10)]
        )

    def test_29_days_old_row_is_kept(self):
        self.record(self.later, T0 + 29 * DAY)
        self.assertEqual([r[1] for r in self.runs()], ["astro dev"])
        self.assertEqual(self.query("SELECT * FROM rollups"), [])

    def test_folded_row_is_still_in_ledger(self):
        self.record(self.later, T0 + 31 * DAY)
        [row] = [e for e in entries() if e.command == "astro dev"]
        self.assertEqual((row.count, row.median_rss, row.max_rss), (1, 150 * KIB, 150 * KIB))

    def test_fold_merges_into_existing_rollup(self):
        now = T0 + 100 * DAY
        with contextlib.closing(sqlite3.connect(self.path)) as conn, conn:
            def add(peaks, ended_at):
                conn.executemany(
                    "INSERT INTO runs VALUES (0, 'vite', 'site', ?, 10, ?)", [(p, ended_at) for p in peaks]
                )

            add([100, 200, 900], now - 40 * DAY)
            fold(conn, now)
            self.assertEqual(
                conn.execute("SELECT count, median_rss, max_rss FROM rollups WHERE command = 'vite'").fetchall(),
                [(3, 200, 900)],
            )
            add([400, 600], now - 31 * DAY)
            fold(conn, now)
            # 中央値は回数で重み付けした平均 (200 × 3 + 500 × 2) / 5
            self.assertEqual(
                conn.execute("SELECT count, median_rss, max_rss FROM rollups WHERE command = 'vite'").fetchall(),
                [(5, 320, 900)],
            )
            add([1000], now - DAY)
        [row] = [e for e in entries() if e.command == "vite"]
        self.assertEqual((row.count, row.median_rss, row.max_rss), (6, 433, 1000))


class EstimateTest(LedgerTestCase):
    def setUp(self):
        super().setUp()
        patcher = mock.patch("agentseats.cli.STATE_PATH", os.path.join(self.tmp, "last.json"))
        patcher.start()
        self.addCleanup(patcher.stop)

    def add_sessions(self, *totals):
        """totals (バイト) のセッションを 1 本ずつ起こし、MIN_SESSION_SECONDS 生かしてから消して確定させる"""
        empty = self.empty_root("empty")
        for i, total in enumerate(totals):
            root = self.empty_root(f"session-{i}")
            write_proc(root, 10, "claude", ["claude"], total - 100 * MIB, starttime=1000 + i)
            write_proc(root, 11, "node", ["node", "/x/mcp/server.js"], 100 * MIB, ppid=10, starttime=1000 + i)
            start = T0 + (ledger.MIN_SESSION_SECONDS + 20) * i
            self.record(root, start, self_pid=0)
            self.record(root, start + ledger.MIN_SESSION_SECONDS, self_pid=0)
            self.record(empty, start + ledger.MIN_SESSION_SECONDS + 10, self_pid=0)

    def add_runs(self, count, seconds, total):
        """seconds 秒生きて合計 total (バイト) だったセッションの確定行を、台帳に count 本じかに書く"""
        os.makedirs(self.state_dir, exist_ok=True)
        with contextlib.closing(sqlite3.connect(self.path)) as conn, conn:
            for statement in ledger.SCHEMA:
                conn.execute(statement)
            conn.executemany("INSERT INTO runs VALUES (1, 'claude', '', ?, ?, ?)", [(total, seconds, T0)] * count)

    def run_main(self, argv):
        out, err = io.StringIO(), io.StringIO()
        with (
            mock.patch("agentseats.cli.read_metrics", return_value=metrics()),
            contextlib.redirect_stdout(out),
            contextlib.redirect_stderr(err),
        ):
            code = main(argv)
        return code, out.getvalue(), err.getvalue()

    def test_three_sessions_use_median(self):
        self.add_sessions(int(0.8 * GIB), GIB, 3 * GIB)
        self.assertEqual(session_estimate(), GIB)
        code, out, _ = self.run_main([])
        self.assertEqual(code, 0)
        self.assertEqual(out.splitlines()[0], "空き 2 席 (1 本 ≒ 1.0GB の見込み)")
        self.assertEqual(json.loads(self.run_main(["--json"])[1])["per_agent_bytes"], GIB)

    def test_two_sessions_keep_half_gb(self):
        # プロセスの確定行 (claude・server.js) は数えない
        self.add_sessions(GIB, 2 * GIB)
        self.assertEqual(len(self.runs()), 6)
        self.assertIsNone(session_estimate())
        code, out, _ = self.run_main([])
        self.assertEqual(out.splitlines()[0], "空き 4 席 (1 本 ≒ 0.5GB の見込み)")
        self.assertEqual(json.loads(self.run_main(["--json"])[1])["per_agent_bytes"], GIB // 2)

    def test_no_ledger_is_not_created(self):
        code, out, err = self.run_main([])
        self.assertEqual(out.splitlines()[0], "空き 4 席 (1 本 ≒ 0.5GB の見込み)")
        self.assertEqual(err, "")
        self.assertFalse(os.path.exists(self.state_dir))

    def test_broken_ledger_keeps_half_gb(self):
        os.makedirs(self.state_dir)
        with open(self.path, "w") as f:
            f.write("not a database")
        code, out, err = self.run_main([])
        self.assertEqual(out.splitlines()[0], "空き 4 席 (1 本 ≒ 0.5GB の見込み)")
        self.assertEqual(err, "")

    def test_locked_ledger_keeps_half_gb(self):
        self.add_sessions(GIB, GIB, GIB)
        with contextlib.closing(sqlite3.connect(self.path, isolation_level=None)) as conn:
            conn.execute("BEGIN EXCLUSIVE")
            code, out, err = self.run_main([])
            conn.execute("ROLLBACK")
        self.assertEqual(out.splitlines()[0], "空き 4 席 (1 本 ≒ 0.5GB の見込み)")
        self.assertEqual(err, "")

    def test_short_sessions_are_left_out(self):
        # 一瞬だけ動く claude -p (git の外) が大半でも、長く生きたセッションの中央値を使う
        self.add_runs(280, 0, 200 * MIB)
        self.add_runs(4, 6 * 60 * 60, 1900 * MIB)
        self.assertEqual(session_median(), (1900 * MIB, 4))
        code, out, _ = self.run_main([])
        self.assertEqual(out.splitlines()[0], "空き 1 席 (1 本 ≒ 1.9GB の見込み)")
        data = json.loads(self.run_main(["--json"])[1])
        self.assertEqual((data["per_agent_bytes"], data["per_agent_sessions"]), (1900 * MIB, 4))
        # 台帳には短いものも全部残る
        [row] = [e for e in entries() if e.session]
        self.assertEqual(row.count, 284)

    def test_sessions_under_five_minutes_are_left_out(self):
        self.add_runs(280, 0, 200 * MIB)
        for seconds in range(60, 300, 11):
            self.add_runs(1, seconds, 240 * MIB)
        self.add_runs(4, 6 * 60 * 60, 1900 * MIB)
        self.assertEqual(len(self.runs()), 306)
        self.assertEqual(session_median(), (1900 * MIB, 4))

    def test_line_is_min_session_seconds(self):
        self.add_runs(3, ledger.MIN_SESSION_SECONDS - 1, GIB)
        self.assertIsNone(session_median())
        self.add_runs(3, ledger.MIN_SESSION_SECONDS, 2 * GIB)
        self.assertEqual(session_median(), (2 * GIB, 3))

    def test_two_long_sessions_keep_half_gb(self):
        self.add_runs(280, 0, 200 * MIB)
        self.add_runs(22, 120, 240 * MIB)
        self.add_runs(2, 6 * 60 * 60, 1900 * MIB)
        self.assertIsNone(session_estimate())
        code, out, _ = self.run_main([])
        self.assertEqual(out.splitlines()[0], "空き 4 席 (1 本 ≒ 0.5GB の見込み)")
        data = json.loads(self.run_main(["--json"])[1])
        self.assertEqual((data["per_agent_bytes"], data["per_agent_sessions"]), (GIB // 2, 0))

    def test_json_per_agent_sessions(self):
        # 既存のキーの後ろに足す
        data = json.loads(self.run_main(["--json"])[1])
        self.assertEqual(list(data), ["seats", "per_agent_bytes", "level", "reasons", "metrics", "per_agent_sessions"])
        self.assertIs(type(data["per_agent_sessions"]), int)
        self.assertEqual(data["per_agent_sessions"], 0)
        self.add_sessions(int(0.8 * GIB), GIB, 3 * GIB)
        data = json.loads(self.run_main(["--json"])[1])
        self.assertEqual((data["per_agent_bytes"], data["per_agent_sessions"]), (GIB, 3))
        with contextlib.closing(sqlite3.connect(self.path, isolation_level=None)) as conn:
            conn.execute("BEGIN EXCLUSIVE")
            data = json.loads(self.run_main(["--json"])[1])
            conn.execute("ROLLBACK")
        self.assertEqual((data["per_agent_bytes"], data["per_agent_sessions"]), (GIB // 2, 0))


class LedgerCommandTest(LedgerTestCase):
    def run_main(self, argv):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = main(argv)
        return code, out.getvalue(), err.getvalue()

    def add_site_session(self):
        repo = os.path.join(self.tmp, "repos", "site")
        os.makedirs(os.path.join(repo, ".git"))
        alive = self.empty_root("alive")
        write_proc(alive, 10, "claude", ["claude", "--chrome"], 300 * MIB, cwd=repo)
        write_proc(alive, 11, "node", ["node", "/x/.bin/astro", "dev", "--port", "4321"], 1500 * MIB, ppid=10, cwd=repo)
        write_proc(alive, 12, "python3", ["python3", "-m", "http.server"], 30 * MIB)
        self.record(alive, T0, self_pid=0)
        self.record(self.empty_root("gone"), T0 + 10, self_pid=0)

    def test_text(self):
        self.add_site_session()
        code, out, _ = self.run_main(["ledger"])
        self.assertEqual(code, 0)
        day = time.strftime("%Y-%m-%d", time.localtime(T0))
        self.assertEqual(
            out.splitlines(),
            [
                "型                       repo   中央値     最大  回数  最後に見た日",
                f"claude (セッション合計)  site  1,800MB  1,800MB     1  {day}",
                f"astro dev                site  1,500MB  1,500MB     1  {day}",
                f"claude                   site    300MB    300MB     1  {day}",
                f"python3 http.server      -        30MB     30MB     1  {day}",
            ],
        )

    def test_json(self):
        self.add_site_session()
        for argv in (["ledger", "--json"], ["--json", "ledger"]):
            with self.subTest(argv=argv):
                code, out, _ = self.run_main(argv)
                self.assertEqual(code, 0)
                data = json.loads(out)
                self.assertEqual(data[0], {
                    "command": "claude",
                    "session": True,
                    "repo": "site",
                    "count": 1,
                    "median_rss": 1800 * MIB,
                    "max_rss": 1800 * MIB,
                    "last_seen": time.strftime("%Y-%m-%d", time.localtime(T0)),
                })
                self.assertEqual(data[-1]["repo"], None)

    def test_empty(self):
        code, out, _ = self.run_main(["ledger"])
        self.assertEqual(code, 0)
        self.assertEqual(out, "台帳はまだ空 (agentseats record が貯める)\n")
        self.assertEqual(self.run_main(["ledger", "--json"])[1], "[]\n")
        self.assertFalse(os.path.exists(self.state_dir))

    def test_broken_exits_3(self):
        os.makedirs(self.state_dir)
        with open(self.path, "w") as f:
            f.write("not a database")
        code, out, err = self.run_main(["ledger"])
        self.assertEqual(code, 3)
        self.assertEqual(out, "")
        self.assertIn("台帳を読めない", err)


class SystemdTest(unittest.TestCase):
    def read(self, name):
        unit = configparser.ConfigParser(interpolation=None)
        unit.optionxform = str
        with open(os.path.join(CONTRIB, name)) as f:
            unit.read_file(f)
        return unit

    def test_timer_every_10_seconds(self):
        timer = self.read("agentseats-record.timer")
        self.assertEqual(timer["Timer"]["OnUnitActiveSec"], "10s")
        self.assertEqual(timer["Install"]["WantedBy"], "timers.target")

    def test_service_runs_record(self):
        service = self.read("agentseats-record.service")
        self.assertEqual(service["Service"]["Type"], "oneshot")
        self.assertTrue(service["Service"]["ExecStart"].endswith("agentseats record"))


if __name__ == "__main__":
    unittest.main()
