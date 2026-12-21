import contextlib
import dataclasses
import io
import json
import os
import shutil
import tempfile
import types
import unittest
from unittest import mock

from agentseats import config
from agentseats.cli import main
from agentseats.sessions import Proc, group_sessions, read_procs
from agentseats.why import (
    BigDir,
    Candidate,
    KindTotal,
    Report,
    SessionRow,
    Tree,
    big_dirs,
    du,
    find_candidates,
    git_root,
    heavy_outside,
    ignore_hits,
    ignored_count,
    report,
    session_rows,
)

HERE = os.path.dirname(os.path.abspath(__file__))
FIXTURES = os.path.join(HERE, "fixtures")
SRC = os.path.join(os.path.dirname(HERE), "src", "agentseats")
KIB = 1024
MIB = 1024 ** 2
GIB = 1024 ** 3
HOUR = 60 * 60
T0 = 1_800_000_000.0  # 2027-01-15 08:00 UTC
# fixture の中で agentseats を演じるプロセス (セッション A の Bash ツール 150 の子)
SELF_PID = 151
# fixtures の starttime は 1 秒 = 100 tick。procs-why の proc/uptime は 30000 秒
CLOCK_TICKS = 100
UPTIME = 30000.0


def make_proc(pid, comm, *argv, ppid=1, rss=0, starttime=0, cwd=None, swap=0):
    return Proc(pid=pid, comm=comm, ppid=ppid, starttime=starttime, cmdline=list(argv), rss=rss, cwd=cwd, swap=swap)


class TmpTestCase(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = tmp.name
        # 表示でホームを ~ にする規則と config.toml の why.ignore が、実機のホームと設定に左右されないように
        patcher = mock.patch.dict(
            os.environ, {"HOME": os.path.join(tmp.name, "home"), "XDG_CONFIG_HOME": os.path.join(tmp.name, "config")}
        )
        patcher.start()
        self.addCleanup(patcher.stop)

    def mkdir(self, *parts):
        path = os.path.join(self.tmp, *parts)
        os.makedirs(path, exist_ok=True)
        return path


class FixtureTestCase(TmpTestCase):
    """#3 の fixtures (procs) に why 用 (procs-why) を重ねた root。
    cwd の repo (site・hub) の .git はリポジトリに入れられないので、ここで置く"""

    def setUp(self):
        super().setUp()
        self.root = os.path.join(self.tmp, "root")
        shutil.copytree(os.path.join(FIXTURES, "procs"), self.root, symlinks=True)
        shutil.copytree(os.path.join(FIXTURES, "procs-why"), self.root, symlinks=True, dirs_exist_ok=True)
        for repo in ("site", "hub"):
            os.makedirs(os.path.join(self.root, "home", "user", "repos", repo, ".git"))
        self.sessions, self.outside = group_sessions(read_procs(self.root), self_pid=SELF_PID)

    def candidates(self, kind=None):
        found = find_candidates(self.sessions, self.outside, root=self.root, clock_ticks=CLOCK_TICKS)
        return [c for c in found if kind is None or c.type == kind]

    def candidate_pids(self):
        return [pid for c in self.candidates() for pid in c.pids]


class CandidatesTest(FixtureTestCase):
    def test_duplicate_devserver_orphan_and_mcp_copy(self):
        # procs-why に足した 3 つが、どれも候補に出る
        self.assertTrue({"devserver-duplicate", "orphan", "mcp-duplicate"} <= {c.type for c in self.candidates()})

    def test_duplicate_devserver(self):
        [c] = self.candidates("devserver-duplicate")
        # セッション A の astro dev (120) と、セッション C (cwd は site/docs) の
        # npm run dev → sh → node astro dev → esbuild (301〜304) で 2 本
        self.assertEqual(c.pids, [120, 301])
        self.assertEqual(c.rss, (150 + 60 + 2 + 140 + 20) * KIB)
        self.assertEqual(c.summary, "/home/user/repos/site で開発サーバが 2 本 (pid 120 :4321、pid 301 :4322)")

    def test_orphans(self):
        orphans = {c.pids[0]: c for c in self.candidates("orphan")}
        self.assertEqual(sorted(orphans), [400, 410])
        # 親が PID 1 の vite は、子の esbuild 込みで 1 本
        self.assertEqual(orphans[400].rss, (80 + 15) * KIB)
        self.assertEqual(
            orphans[400].summary, "孤児 (親が PID 1): 開発サーバ pid 400 ×2 node /home/user/repos/blog/node_modules/.bin/vite"
        )
        self.assertEqual(orphans[410].rss, 25 * KIB)
        self.assertTrue(orphans[410].summary.startswith("孤児 (親が systemd --user): MCP pid 410 "))

    def test_service_and_crashpad_are_not_orphans(self):
        # 420 は excalidraw-canvas.service の MCP、430 は Chrome の crash 報告役。どちらも親は systemd --user
        pids = self.candidate_pids()
        self.assertNotIn(420, pids)
        self.assertNotIn(430, pids)

    def test_other_is_not_an_orphan(self):
        # python3 -m http.server (60) は親が PID 1、gnome-shell (30) は親が systemd --user だが other
        pids = self.candidate_pids()
        self.assertNotIn(60, pids)
        self.assertNotIn(30, pids)

    def test_mcp_copy(self):
        # セッション B の 201 とセッション C の 320 は argv が同じ
        [c] = self.candidates("mcp-duplicate")
        self.assertEqual(c.pids, [201, 320])
        self.assertEqual(c.rss, (10 + 12) * KIB)
        self.assertIn(" が 2 セッションに 2 本 × ", c.summary)

    def test_mcp_outside_sessions_is_not_a_copy(self):
        # 孤児の 410 はセッション B の 203 と argv が同じだが、セッションの外なので複製に数えない
        [c] = self.candidates("mcp-duplicate")
        self.assertNotIn(203, c.pids)
        self.assertNotIn(410, c.pids)

    def test_long_chrome(self):
        # セッション A の Chrome (110) は起動から 8 時間、セッション C の Chrome (310) は 1 時間
        [c] = self.candidates("long-chrome")
        self.assertEqual(c.pids, [110])
        # renderer (111) 込み
        self.assertEqual(c.rss, (200 + 100) * KIB)
        self.assertEqual(c.summary, "Chrome が 8 時間開きっぱなし: pid 110 ×2 (セッション pid 100 site)")
        self.assertNotIn(310, self.candidate_pids())

    def test_chrome_outside_sessions_is_not_long(self):
        # デスクトップの Chrome (440) も起動から 8 時間だが、セッションの子孫ではない
        self.assertNotIn(440, self.candidate_pids())

    def test_heaviest_first(self):
        rss = [c.rss for c in self.candidates()]
        self.assertEqual(rss, sorted(rss, reverse=True))

    def test_without_uptime_skips_long_chrome(self):
        os.remove(os.path.join(self.root, "proc", "uptime"))
        self.assertEqual(self.candidates("long-chrome"), [])
        self.assertEqual(len(self.candidates("devserver-duplicate")), 1)


class LeftoverTest(FixtureTestCase):
    """止め忘れ (procs-leftover) を重ねた root。12/21 に手で見つけて止めた 2 本と同じ形:
    500 はテスト後に残った notesapp (RSS 1MB・VmSwap 700MB)、510 は worktree を消したあとの
    astro.mjs preview (親は PID 1)、520 は端末から起動して worktree を消した vite.js preview (親の bash は生きている)"""

    def setUp(self):
        super().setUp()
        shutil.copytree(os.path.join(FIXTURES, "procs-leftover"), self.root, symlinks=True, dirs_exist_ok=True)
        self.sessions, self.outside = group_sessions(read_procs(self.root), self_pid=SELF_PID)

    def report(self):
        with mock.patch("agentseats.why.big_dirs", return_value=(T0, [])):
            return report(root=self.root, self_pid=SELF_PID)

    def test_swap_heavy_is_in_outside_top5(self):
        [first, *_] = heavy_outside(self.outside)
        self.assertEqual(
            (first.pid, first.command, first.rss, first.swap_bytes), (500, "python3 notesapp", MIB, 700 * MIB)
        )

    def test_text_shows_swap(self):
        out = io.StringIO()
        with (
            mock.patch("agentseats.cli.report", return_value=self.report()),
            mock.patch("time.time", return_value=T0),
            contextlib.redirect_stdout(out),
        ):
            main(["why"])
        lines = out.getvalue().splitlines()
        outside = lines[lines.index("セッション外 (重い順に 5 本)") + 1:lines.index("止めると空く候補")]
        self.assertEqual(outside[:3], [
            "  701MB (うち swap 700MB)  pid 500  python3 notesapp",
            "   82MB (うち swap 80MB)   pid 510  astro.mjs preview",
            "   30MB                    pid 520  vite.js preview",
        ])

    def test_astro_mjs_preview_with_ppid_1_is_an_orphan(self):
        orphans = {c.pids[0]: c for c in self.candidates("orphan")}
        self.assertEqual((orphans[510].rss, orphans[510].swap_bytes), (2 * MIB, 80 * MIB))
        self.assertTrue(
            orphans[510].summary.startswith("孤児 (親が PID 1・作業ディレクトリが消えている): 開発サーバ pid 510 node ")
        )
        self.assertTrue(orphans[510].summary.endswith("astro.mjs preview --port 4334"))

    def test_deleted_cwd_devserver_is_an_orphan(self):
        orphans = {c.pids[0]: c for c in self.candidates("orphan")}
        self.assertTrue(orphans[520].summary.startswith("孤児 (作業ディレクトリが消えている): 開発サーバ pid 520 node "))
        self.assertTrue(orphans[520].summary.endswith("vite.js preview --port 4335"))

    def test_notesapp_is_a_leftover(self):
        # テスト用アプリの判定 (vitest・pytest 等) には当たらず other だが、親が PID 1・起動から 8 時間・701MB なので置き去り
        [c] = self.candidates("leftover")
        self.assertEqual((c.pids, c.rss, c.swap_bytes), ([500], MIB, 700 * MIB))
        self.assertEqual(
            c.summary, "置き去り: /home/user/repos/not…sapp/.venv/bin/notesapp --headless-test (pid 500、起動から 8 時間、親なし)"
        )

    def test_candidates_by_rss_plus_swap(self):
        # 510 は RSS 2MB でも swap 込みで 82MB、520 (30MB) より先
        pids = self.candidate_pids()
        self.assertLess(pids.index(510), pids.index(520))
        weights = [c.rss + c.swap_bytes for c in self.candidates()]
        self.assertEqual(weights, sorted(weights, reverse=True))

    def test_json_has_swap_bytes(self):
        data = json.loads(json.dumps(dataclasses.asdict(self.report())))
        for row in data["sessions"]:
            self.assertIn("swap_bytes", row)
            for kind in row["kinds"]:
                self.assertIn("swap_bytes", kind)
        for row in data["outside"] + data["candidates"]:
            self.assertIn("swap_bytes", row)
        self.assertEqual((data["outside"][0]["rss"], data["outside"][0]["swap_bytes"]), (MIB, 700 * MIB))


class SessionRowsTest(FixtureTestCase):
    def test_heaviest_first(self):
        rows = session_rows(self.sessions, root=self.root)
        self.assertEqual(
            [(r.root_pid, r.repo, r.total_rss) for r in rows],
            [(100, "site", 1473 * KIB), (300, "site", 854 * KIB), (200, "hub", 713 * KIB)],
        )

    def test_kinds_heaviest_first_with_counts(self):
        rows = {r.root_pid: r for r in session_rows(self.sessions, root=self.root)}
        self.assertEqual(rows[300].kinds, [
            KindTotal("self", 350 * KIB, 1),
            KindTotal("chrome", 270 * KIB, 2),
            KindTotal("devserver", 220 * KIB, 3),
            KindTotal("mcp", 12 * KIB, 1),
            KindTotal("shell", 2 * KIB, 1),
        ])
        self.assertEqual(rows[100].kinds[0], KindTotal("test-app", 720 * KIB, 2))


class OutsideTest(FixtureTestCase):
    def test_top5_by_tree(self):
        self.assertEqual(
            [(t.pid, t.command, t.count, t.rss) for t in heavy_outside(self.outside)],
            [
                (440, "chrome", 2, 370 * KIB),
                (30, "gnome-shell", 1, 200 * KIB),
                (400, "vite", 2, 95 * KIB),
                (60, "python3 http.server", 1, 30 * KIB),
                (410, "server.js", 1, 25 * KIB),
            ],
        )

    def test_kernel_threads_are_not_listed(self):
        self.assertNotIn(2, [t.pid for t in heavy_outside(self.outside, top=100)])

    def test_other_is_one_process_each(self):
        _, outside = group_sessions([
            make_proc(10, "gnome-shell", "/usr/bin/gnome-shell", rss=200 * MIB),
            make_proc(11, "Xwayland", "/usr/bin/Xwayland", ppid=10, rss=50 * MIB),
        ], self_pid=0)
        self.assertEqual([(t.pid, t.count) for t in heavy_outside(outside)], [(10, 1), (11, 1)])


class TreeTest(TmpTestCase):
    """種類の木の頂点を 1 本と数える"""

    def setUp(self):
        super().setUp()
        self.repo = self.mkdir("repos", "site")
        self.mkdir("repos", "site", ".git")

    def find(self, procs):
        sessions, outside = group_sessions(procs, self_pid=0)
        return find_candidates(sessions, outside, uptime=UPTIME, clock_ticks=CLOCK_TICKS)

    def devserver(self, pid, ppid, cwd):
        return make_proc(pid, "node", "node", "/x/node_modules/.bin/vite", ppid=ppid, rss=100 * MIB, cwd=cwd)

    def test_npm_run_dev_chain_is_one_server(self):
        repo = self.repo
        self.assertEqual(self.find([
            make_proc(10, "claude", "claude", cwd=repo),
            make_proc(11, "npm run dev", "npm run dev", ppid=10, rss=60 * MIB, cwd=repo),
            make_proc(12, "sh", "sh", "-c", "astro dev", ppid=11, rss=2 * MIB, cwd=repo),
            make_proc(13, "node", "node", "/x/node_modules/.bin/astro", "dev", ppid=12, rss=140 * MIB, cwd=repo),
            make_proc(14, "esbuild", "/x/esbuild", "--service=0.21.5", ppid=13, rss=20 * MIB, cwd=repo),
        ]), [])

    def test_two_sessions_in_one_repo(self):
        [c] = self.find([
            make_proc(10, "claude", "claude", cwd=self.repo),
            self.devserver(11, 10, self.repo),
            make_proc(20, "claude", "claude", cwd=self.repo),
            self.devserver(21, 20, os.path.join(self.repo, "src")),
        ])
        self.assertEqual((c.type, c.pids, c.rss), ("devserver-duplicate", [11, 21], 200 * MIB))

    def test_same_name_in_another_place_is_not_a_duplicate(self):
        other = self.mkdir("work", "site")
        self.mkdir("work", "site", ".git")
        self.assertEqual(self.find([
            make_proc(10, "claude", "claude", cwd=self.repo),
            self.devserver(11, 10, self.repo),
            make_proc(20, "claude", "claude", cwd=other),
            self.devserver(21, 20, other),
        ]), [])

    def test_mcp_wrapper_and_server_are_one_copy(self):
        # npx -y x-mcp (process.title で npm exec x-mcp) → node x-mcp を 1 本と数える
        procs = []
        for root_pid in (10, 20):
            procs += [
                make_proc(root_pid, "claude", "claude"),
                make_proc(root_pid + 1, "npm exec x-mcp", "npm exec x-mcp", ppid=root_pid, rss=40 * MIB),
                make_proc(root_pid + 2, "node", "node", "/x/node_modules/.bin/x-mcp", ppid=root_pid + 1, rss=30 * MIB),
            ]
        [c] = self.find(procs)
        self.assertEqual((c.type, c.pids, c.rss), ("mcp-duplicate", [11, 21], 140 * MIB))
        self.assertEqual(c.summary, "MCP の複製: npm exec x-mcp が 2 セッションに 2 本 × 70MB")

    def test_mcp_with_another_argv_is_not_a_copy(self):
        # 台帳の正規化ならどちらも python3 mcp_server.py になるが、argv が違えば別の MCP
        self.assertEqual(self.find([
            make_proc(10, "claude", "claude"),
            make_proc(11, "python3", "python3", "/x/notes-db/app/mcp_server.py", ppid=10, rss=MIB),
            make_proc(20, "claude", "claude"),
            make_proc(21, "python3", "python3", "/x/snippets/tools/mcp_server.py", ppid=20, rss=MIB),
        ]), [])

    def test_long_argv_keeps_both_ends(self):
        argv = ["node", "/home/user/.npm/_npx/0123456789abcdef/node_modules/@scope/pkg/dist/index.js", "x-mcp"]
        procs = []
        for root_pid in (10, 20):
            procs += [make_proc(root_pid, "claude", "claude"), make_proc(root_pid + 1, "node", *argv, ppid=root_pid)]
        [c] = self.find(procs)
        self.assertTrue(c.summary.startswith("MCP の複製: node /home/user/.npm…"))
        self.assertIn("/dist/index.js x-mcp が 2 セッションに", c.summary)


class LongChromeTest(unittest.TestCase):
    def find(self, started_hours_ago):
        procs = [
            make_proc(10, "claude", "claude", "--chrome"),
            make_proc(11, "chrome", "/opt/google/chrome/chrome", ppid=10, rss=200 * MIB,
                      starttime=round((UPTIME - started_hours_ago * HOUR) * CLOCK_TICKS)),
            # renderer は作り直されて新しい
            make_proc(12, "chrome", "/opt/google/chrome/chrome", "--type=renderer", ppid=11, rss=300 * MIB,
                      starttime=round((UPTIME - 60) * CLOCK_TICKS)),
        ]
        sessions, outside = group_sessions(procs, self_pid=0)
        found = find_candidates(sessions, outside, uptime=UPTIME, clock_ticks=CLOCK_TICKS)
        return [c for c in found if c.type == "long-chrome"]

    def test_six_hours_is_a_candidate(self):
        [c] = self.find(6)
        # 本体の起動時刻で見て、MB は renderer 込み
        self.assertEqual((c.pids, c.rss), ([11], 500 * MIB))
        self.assertTrue(c.summary.startswith("Chrome が 6 時間開きっぱなし: pid 11 ×2 (セッション pid 10 "))

    def test_seven_hours(self):
        [c] = self.find(7)
        self.assertTrue(c.summary.startswith("Chrome が 7 時間開きっぱなし"))

    def test_one_hour_is_not(self):
        self.assertEqual(self.find(1), [])

    def test_just_under_six_hours_is_not(self):
        self.assertEqual(self.find(6 - 1 / 60), [])


class OrphanTest(TmpTestCase):
    def setUp(self):
        super().setUp()
        self.mkdir("proc")

    def write_cgroup(self, pid, text):
        with open(os.path.join(self.mkdir("proc", str(pid)), "cgroup"), "w") as f:
            f.write(text)

    def orphans(self, procs):
        sessions, outside = group_sessions(procs, self_pid=0)
        found = find_candidates(sessions, outside, root=self.tmp, uptime=UPTIME, clock_ticks=CLOCK_TICKS)
        return [c.pids[0] for c in found if c.type == "orphan"]

    def systemd_user(self):
        return make_proc(5, "systemd", "/lib/systemd/systemd", "--user", rss=10 * MIB)

    def test_shell_in_between_is_skipped(self):
        # claude が死に、Bash ツールの bash ごと PID 1 に付いた npm run dev
        self.assertEqual(self.orphans([
            make_proc(10, "bash", "/bin/bash", "-c", "eval 'npm run dev'"),
            make_proc(11, "npm run dev", "npm run dev", ppid=10, rss=60 * MIB),
        ]), [11])

    def test_service_is_not_an_orphan(self):
        procs = [self.systemd_user(), make_proc(11, "node", "node", "/x/mcp/server.js", ppid=5, rss=8 * MIB)]
        self.write_cgroup(11, "0::/user.slice/user-1000.slice/user@1000.service/app.slice/canvas.service\n")
        self.assertEqual(self.orphans(procs), [])
        # 端末から起こした claude の子 (アプリの scope) なら孤児
        self.write_cgroup(11, "0::/user.slice/user-1000.slice/user@1000.service/app.slice/vte-spawn-1.scope\n")
        self.assertEqual(self.orphans(procs), [11])

    def test_cgroup_v1(self):
        procs = [make_proc(11, "node", "node", "/x/node_modules/.bin/vite", rss=MIB)]
        self.write_cgroup(11, "12:pids:/system.slice/site.service\n1:name=systemd:/system.slice/site.service\n")
        self.assertEqual(self.orphans(procs), [])

    def test_crashpad_is_not_an_orphan(self):
        self.assertEqual(self.orphans([
            self.systemd_user(),
            make_proc(11, "chrome_crashpad", "/opt/google/chrome/chrome_crashpad_handler", "--monitor-self", ppid=5),
        ]), [])

    def test_system_systemd_is_not_systemd_user(self):
        self.assertEqual(self.orphans([
            make_proc(5, "systemd", "/lib/systemd/systemd", "--system"),
            make_proc(11, "node", "node", "/x/mcp/server.js", ppid=5),
        ]), [])

    def test_in_session_is_not_an_orphan(self):
        self.assertEqual(self.orphans([
            make_proc(10, "claude", "claude"),
            make_proc(11, "node", "node", "/x/mcp/server.js", ppid=10),
        ]), [])


class DeletedCwdTest(TmpTestCase):
    """作業ディレクトリ (cwd の readlink) が「 (deleted)」のものも孤児。セッションの中でも外でも"""

    GONE = "/home/user/work/loop/wt-21 (deleted)"

    def setUp(self):
        super().setUp()
        self.mkdir("proc")

    def find(self, procs, uptime=UPTIME):
        sessions, outside = group_sessions(procs, self_pid=0)
        return find_candidates(sessions, outside, root=self.tmp, uptime=uptime, clock_ticks=CLOCK_TICKS)

    def orphans(self, procs):
        return {c.pids[0]: c for c in self.find(procs) if c.type == "orphan"}

    def test_devserver_in_session(self):
        # 外側のセッションから worktree で起動し、worktree を消したあとも残っている preview (親の claude は生きている)
        orphans = self.orphans([
            make_proc(10, "claude", "claude", "--chrome", "--resume"),
            make_proc(11, "bash", "/bin/bash", "-c", "npm run preview", ppid=10, cwd=self.GONE),
            make_proc(12, "node", "node", "/x/node_modules/astro/astro.mjs", "preview", "--port", "4334",
                      ppid=11, rss=2 * MIB, swap=80 * MIB, cwd=self.GONE),
        ])
        self.assertEqual(list(orphans), [12])
        self.assertEqual((orphans[12].rss, orphans[12].swap_bytes), (2 * MIB, 80 * MIB))
        self.assertTrue(orphans[12].summary.startswith("孤児 (作業ディレクトリが消えている): 開発サーバ pid 12 node "))

    def test_devserver_with_live_parent_outside_sessions(self):
        orphans = self.orphans([
            make_proc(40, "tmux: server", "tmux"),
            make_proc(52, "bash", "-bash", ppid=40),
            make_proc(520, "node", "node", "/x/vite/bin/vite.js", "preview", ppid=52, rss=30 * MIB, cwd=self.GONE),
        ])
        self.assertEqual(list(orphans), [520])
        self.assertTrue(orphans[520].summary.startswith("孤児 (作業ディレクトリが消えている): 開発サーバ pid 520 "))

    def test_mcp_chrome_and_test_app(self):
        procs = [make_proc(10, "claude", "claude")]
        for pid, argv in (
            (11, ("node", "/x/mcp/server.js")),
            (12, ("/opt/google/chrome/chrome", "--remote-debugging-port=9222")),
            (13, ("node", "/x/node_modules/.bin/vitest", "run")),
        ):
            # 起動したばかり (6 時間以上の Chrome には当たらない)
            started = round(UPTIME * CLOCK_TICKS)
            procs.append(make_proc(pid, argv[0], *argv, ppid=10, rss=MIB, starttime=started, cwd=self.GONE))
        orphans = self.orphans(procs)
        self.assertEqual(sorted(orphans), [11, 12, 13])
        self.assertTrue(orphans[13].summary.startswith("孤児 (作業ディレクトリが消えている): テスト用アプリ pid 13 "))

    def test_other_self_and_shell_are_not_orphans(self):
        self.assertEqual(self.orphans([
            make_proc(10, "claude", "claude", cwd=self.GONE),
            make_proc(11, "bash", "/bin/bash", ppid=10, cwd=self.GONE),
            make_proc(12, "tail", "tail", "-f", "log", ppid=11, rss=MIB, cwd=self.GONE),
            make_proc(13, "python3", "python3", "run.py", ppid=1, rss=MIB, cwd=self.GONE),
        ]), {})

    def test_existing_cwd_is_not_an_orphan(self):
        self.assertEqual(self.orphans([
            make_proc(10, "claude", "claude"),
            make_proc(11, "node", "node", "/x/node_modules/.bin/vite", ppid=10, cwd="/home/user/work/loop/wt-21"),
        ]), {})

    def test_service_and_crashpad_are_not_orphans(self):
        procs = [
            make_proc(5, "systemd", "/lib/systemd/systemd", "--user"),
            make_proc(11, "node", "node", "/x/mcp/server.js", ppid=5, cwd=self.GONE),
            make_proc(12, "chrome_crashpad", "/opt/google/chrome/chrome_crashpad_handler", ppid=5, cwd=self.GONE),
        ]
        with open(os.path.join(self.mkdir("proc", "11"), "cgroup"), "w") as f:
            f.write("0::/user.slice/user-1000.slice/user@1000.service/app.slice/canvas.service\n")
        self.assertEqual(self.orphans(procs), {})

    def test_test_app_with_ppid_1_needs_deleted_cwd(self):
        # 親が PID 1 になっただけのテスト用アプリは、これまでどおり孤児にしない
        self.assertEqual(self.orphans([make_proc(11, "node", "node", "/x/node_modules/.bin/vitest", rss=MIB)]), {})

    def test_both_reasons_on_one_line(self):
        [c] = self.find([
            make_proc(510, "node", "node", "/x/astro.mjs", "preview", rss=2 * MIB, swap=80 * MIB, cwd=self.GONE),
        ])
        self.assertEqual(
            (c.type, c.pids, c.summary),
            ("orphan", [510], "孤児 (親が PID 1・作業ディレクトリが消えている): 開発サーバ pid 510 node /x/astro.mjs preview"),
        )


class SameHeadTest(TmpTestCase):
    """同じ頂点が複数の型に当たるときは 1 行にまとめ、理由を「・」でつなぐ。MB は木を 1 回ずつ数える"""

    GONE = "/home/user/work/loop/wt-21 (deleted)"

    def setUp(self):
        super().setUp()
        # root (self.tmp) の下の /repos/site
        self.mkdir("proc")
        self.mkdir("repos", "site", ".git")
        self.repo = "/repos/site"

    def find(self, procs):
        sessions, outside = group_sessions(procs, self_pid=0)
        return find_candidates(sessions, outside, root=self.tmp, uptime=UPTIME, clock_ticks=CLOCK_TICKS)

    def test_orphan_and_long_chrome(self):
        started = round((UPTIME - 7 * HOUR) * CLOCK_TICKS)
        [c] = self.find([
            make_proc(10, "claude", "claude", "--chrome", cwd=self.GONE),
            make_proc(11, "chrome", "/opt/google/chrome/chrome", ppid=10, rss=200 * MIB, swap=50 * MIB,
                      starttime=started, cwd=self.GONE),
            make_proc(12, "chrome", "/opt/google/chrome/chrome", "--type=renderer", ppid=11, rss=300 * MIB,
                      starttime=started, cwd=self.GONE),
        ])
        self.assertEqual((c.type, c.pids, c.rss, c.swap_bytes), ("orphan+long-chrome", [11], 500 * MIB, 50 * MIB))
        self.assertTrue(c.summary.startswith("孤児 (作業ディレクトリが消えている): Chrome pid 11 ×2 "))
        self.assertIn("・Chrome が 7 時間開きっぱなし: pid 11 ×2 (セッション pid 10 ", c.summary)

    def test_orphan_and_duplicate_devserver(self):
        # 親が PID 1 になった開発サーバ (21) が、同じ repo の 2 本目でもある
        [c] = self.find([
            make_proc(10, "claude", "claude", cwd=self.repo),
            make_proc(11, "node", "node", "/x/node_modules/.bin/vite", ppid=10, rss=100 * MIB, cwd=self.repo),
            make_proc(21, "node", "node", "/x/node_modules/.bin/vite", rss=40 * MIB, swap=60 * MIB, cwd=self.repo),
        ])
        self.assertEqual(c.type, "orphan+devserver-duplicate")
        self.assertEqual(sorted(c.pids), [11, 21])
        self.assertEqual((c.rss, c.swap_bytes), (140 * MIB, 60 * MIB))
        self.assertTrue(c.summary.startswith("孤児 (親が PID 1): 開発サーバ pid 21 "))
        self.assertIn("・/repos/site で開発サーバが 2 本 (pid 11、pid 21)", c.summary)

    def test_orphan_and_mcp_copy(self):
        # worktree を消したあとも開いたままのセッション (20) の MCP が、別のセッションの MCP と同じ
        [c] = self.find([
            make_proc(10, "claude", "claude", cwd=self.repo),
            make_proc(11, "node", "node", "/x/mcp/server.js", ppid=10, rss=30 * MIB, cwd=self.repo),
            make_proc(20, "claude", "claude", cwd=self.GONE),
            make_proc(21, "node", "node", "/x/mcp/server.js", ppid=20, rss=30 * MIB, cwd=self.GONE),
        ])
        self.assertEqual((c.type, sorted(c.pids), c.rss), ("orphan+mcp-duplicate", [11, 21], 60 * MIB))
        self.assertIn("・MCP の複製: node /x/mcp/server.js が 2 セッションに 2 本 × 30MB", c.summary)

    def test_different_heads_stay_apart(self):
        found = self.find([
            make_proc(11, "node", "node", "/x/node_modules/.bin/vite", rss=MIB, cwd=self.GONE),
            make_proc(12, "node", "node", "/x/mcp/server.js", rss=MIB, cwd=self.GONE),
        ])
        self.assertEqual(sorted(c.pids[0] for c in found), [11, 12])
        self.assertEqual({c.type for c in found}, {"orphan"})


class LeftoverTreeTest(TmpTestCase):
    """置き去り (procs-leftover-tree)。12/21 に loop の体験テストが起動して残ったアプリと同じ形: 起動役が先に終わり、
    ppid 1 になった sh -c uv run notesapp … (600) → uv run (601) → notesapp (602)。
    起動から 11 時間 (proc/uptime は 45000 秒)、notesapp は VmSwap 726MB、cgroup は session-4.scope"""

    CHAIN = (600, 601, 602)

    def setUp(self):
        super().setUp()
        self.root = os.path.join(self.tmp, "root")
        shutil.copytree(os.path.join(FIXTURES, "procs-leftover-tree"), self.root, symlinks=True)

    def candidates(self):
        sessions, outside = group_sessions(read_procs(self.root), self_pid=0)
        return find_candidates(sessions, outside, root=self.root, clock_ticks=CLOCK_TICKS)

    def path(self, pid, name):
        return os.path.join(self.root, "proc", str(pid), name)

    def started(self, seconds_ago):
        for pid in self.CHAIN:
            with open(self.path(pid, "stat")) as f:
                head, _, rest = f.read().rpartition(") ")
            fields = rest.split()
            fields[19] = str(round((45000 - seconds_ago) * CLOCK_TICKS))
            with open(self.path(pid, "stat"), "w") as f:
                f.write(f"{head}) {' '.join(fields)}\n")

    def resize(self, pid, rss_kb, swap_kb):
        with open(self.path(pid, "status")) as f:
            lines = [line for line in f if not line.startswith(("VmRSS:", "VmSwap:"))]
        lines.insert(-1, f"VmRSS:\t{rss_kb:>8} kB\nVmSwap:\t{swap_kb:>8} kB\n")
        with open(self.path(pid, "status"), "w") as f:
            f.writelines(lines)

    def set_cgroup(self, text):
        for pid in self.CHAIN:
            with open(self.path(pid, "cgroup"), "w") as f:
                f.write(text)

    def test_notesapp_chain_is_a_leftover(self):
        # sh は素通りして uv run が頂点。MB は子孫の notesapp 込み、コマンドはいちばん重い子孫を「→」で添える
        [c] = self.candidates()
        self.assertEqual((c.type, c.pids), ("leftover", [601]))
        self.assertEqual((c.rss, c.swap_bytes), ((20480 + 820) * KIB, 726 * MIB))
        self.assertEqual(
            c.summary, "置き去り: uv run notesapp --port 42487 --headless-test → python3 notesapp (pid 601、起動から 11 時間、親なし)"
        )

    def test_thirty_minutes_is_not(self):
        self.started(30 * 60)
        self.assertEqual(self.candidates(), [])

    def test_one_hour_is(self):
        self.started(HOUR)
        [c] = self.candidates()
        self.assertIn("(pid 601、起動から 1 時間、親なし)", c.summary)
        self.started(HOUR - 1)
        self.assertEqual(self.candidates(), [])

    def test_16mb_is_not(self):
        self.resize(601, 12 * 1024, 0)
        self.resize(602, 3 * 1024, 1024)
        self.assertEqual(self.candidates(), [])

    def test_100mb_is(self):
        self.resize(601, 20 * 1024, 0)
        self.resize(602, 1024, 79 * 1024)
        [c] = self.candidates()
        self.assertEqual(c.rss + c.swap_bytes, 100 * MIB)

    def test_service_and_init_scope_are_not(self):
        for cgroup in (
            "0::/user.slice/user-1000.slice/user@1000.service/app.slice/fluidsynth.service\n",
            "0::/user.slice/user-1000.slice/user@1000.service/session.slice/org.gnome.Shell@x11.service\n",
            "0::/user.slice/user-1000.slice/user@1000.service/init.scope\n",
            "0::/init.scope\n",
            "12:pids:/system.slice/notesapp.service\n1:name=systemd:/system.slice/notesapp.service\n",
        ):
            with self.subTest(cgroup=cgroup):
                self.set_cgroup(cgroup)
                self.assertEqual(self.candidates(), [])

    def test_terminal_scope_and_cgroup_v1(self):
        for cgroup in (
            "0::/user.slice/user-1000.slice/user@1000.service/app.slice/app-org.gnome.Terminal.slice/vte-spawn-1a2b.scope\n",
            "12:pids:/user.slice/user-1000.slice/session-4.scope\n1:name=systemd:/user.slice/user-1000.slice/session-4.scope\n",
        ):
            with self.subTest(cgroup=cgroup):
                self.set_cgroup(cgroup)
                self.assertEqual([c.pids for c in self.candidates()], [[601]])

    def test_without_unit_name_is_not(self):
        # systemd の無い WSL・コンテナの中は unit 名が付かず、常駐させたデーモンと見分けられないので出さない
        self.set_cgroup("0::/\n")
        self.assertEqual(self.candidates(), [])
        for pid in self.CHAIN:
            os.remove(self.path(pid, "cgroup"))
        self.assertEqual(self.candidates(), [])

    def test_without_uptime_is_not(self):
        os.remove(os.path.join(self.root, "proc", "uptime"))
        self.assertEqual(self.candidates(), [])

    def run_why(self, argv):
        out = io.StringIO()
        with (
            mock.patch("agentseats.why.big_dirs", return_value=(T0, [])),
            mock.patch("agentseats.cli.report", side_effect=lambda: report(root=self.root, self_pid=0)),
            mock.patch("time.time", return_value=T0),
            contextlib.redirect_stdout(out),
        ):
            main(argv)
        return out.getvalue()

    def test_text(self):
        lines = self.run_why(["why"]).splitlines()
        self.assertIn(
            "  747MB (うち swap 726MB)  置き去り: uv run notesapp --port 42487 --headless-test → python3 notesapp"
            " (pid 601、起動から 11 時間、親なし)",
            lines,
        )

    def test_json(self):
        [c] = json.loads(self.run_why(["why", "--json"]))["candidates"]
        self.assertEqual(
            (c["type"], c["pids"], c["rss"], c["swap_bytes"]), ("leftover", [601], (20480 + 820) * KIB, 726 * MIB)
        )


class LeftoverShapeTest(TmpTestCase):
    """置き去りの木の数え方と、ほかの型との重なり。cgroup は session-3.scope (起動からはどれも 8.3 時間)"""

    SCOPE = "0::/user.slice/user-1000.slice/session-3.scope\n"
    GONE = "/home/user/work/loop/wt-21 (deleted)"

    def setUp(self):
        super().setUp()
        self.mkdir("proc")

    def find(self, procs, scoped=()):
        for pid in scoped:
            with open(os.path.join(self.mkdir("proc", str(pid)), "cgroup"), "w") as f:
                f.write(self.SCOPE)
        sessions, outside = group_sessions(procs, self_pid=0)
        return find_candidates(sessions, outside, root=self.tmp, uptime=UPTIME, clock_ticks=CLOCK_TICKS)

    def leftovers(self, procs, scoped=()):
        return [c for c in self.find(procs, scoped) if c.type == "leftover"]

    def test_long_process_with_live_parent_in_session_is_not(self):
        # 端末が閉じて親が PID 1 になったセッションでも、セッションの中は頂点にも合計にも入れない
        self.assertEqual(self.leftovers([
            make_proc(10, "claude", "claude", rss=400 * MIB),
            make_proc(11, "bash", "/bin/bash", "-c", "python3 serve.py", ppid=10, rss=2 * MIB),
            make_proc(12, "python3", "python3", "serve.py", ppid=11, rss=500 * MIB),
        ], scoped=(10, 11, 12)), [])

    def test_claude_session_is_left_out_of_the_tree(self):
        # tmux (親は PID 1) → bash → claude はセッション分を除くと小さいので出ない
        procs = [
            make_proc(40, "tmux: server", "tmux", rss=5 * MIB),
            make_proc(50, "bash", "-bash", ppid=40, rss=4 * MIB),
            make_proc(100, "claude", "claude", ppid=50, rss=400 * MIB),
            make_proc(101, "node", "node", "/x/mcp/server.js", ppid=100, rss=200 * MIB),
        ]
        self.assertEqual(self.leftovers(procs, scoped=(40,)), [])
        # 別のペインで手で起動した preview は、tmux の木に入る
        procs += [
            make_proc(52, "bash", "-bash", ppid=40, rss=4 * MIB),
            make_proc(520, "python3", "python3", "-m", "http.server", ppid=52, rss=150 * MIB),
        ]
        [c] = self.leftovers(procs, scoped=(40,))
        self.assertEqual((c.pids, c.rss), ([40], (5 + 4 + 4 + 150) * MIB))
        self.assertEqual(c.summary, "置き去り: tmux → python3 http.server (pid 40、起動から 8 時間、親なし)")

    def test_launcher_shows_heaviest_descendant(self):
        # sh -c npm run preview (親は PID 1) → npm (process.title) → sh → zenn preview
        [c] = self.leftovers([
            make_proc(10, "sh", "sh", "-c", "npm run preview", rss=MIB),
            make_proc(11, "npm run preview", "npm run preview", ppid=10, rss=15 * MIB),
            make_proc(12, "sh", "sh", "-c", "zenn preview", ppid=11, rss=MIB),
            make_proc(13, "node", "node", "/x/node_modules/.bin/zenn", "preview", ppid=12, rss=148 * MIB),
        ], scoped=(11,))
        self.assertEqual((c.pids, c.rss), ([11], 164 * MIB))
        self.assertEqual(c.summary, "置き去り: npm run preview → zenn preview (pid 11、起動から 8 時間、親なし)")

    def test_heaviest_head_is_shown_alone(self):
        [c] = self.leftovers([
            make_proc(10, "python3", "python3", "app.py", rss=300 * MIB),
            make_proc(11, "python3", "python3", "worker.py", ppid=10, rss=20 * MIB),
        ], scoped=(10,))
        self.assertEqual(c.summary, "置き去り: python3 app.py (pid 10、起動から 8 時間、親なし)")

    def test_parent_systemd_user(self):
        [c] = self.leftovers([
            make_proc(5, "systemd", "/lib/systemd/systemd", "--user", rss=10 * MIB),
            make_proc(11, "python3", "python3", "serve.py", ppid=5, rss=200 * MIB),
        ], scoped=(11,))
        self.assertEqual(c.pids, [11])

    def test_crashpad_is_not(self):
        self.assertEqual(self.leftovers([
            make_proc(5, "systemd", "/lib/systemd/systemd", "--user"),
            make_proc(11, "chrome_crashpad", "/opt/google/chrome/chrome_crashpad_handler", ppid=5, rss=150 * MIB),
        ], scoped=(11,)), [])

    def test_orphan_is_one_line(self):
        # 孤児 (親が PID 1 の開発サーバ) は置き去りの条件も満たすが、孤児の 1 行だけ
        [c] = self.find([
            make_proc(11, "node", "node", "/x/node_modules/.bin/vite", rss=100 * MIB, swap=200 * MIB),
            make_proc(12, "esbuild", "/x/esbuild", "--service=0.21.5", ppid=11, rss=20 * MIB),
        ], scoped=(11, 12))
        self.assertEqual((c.type, c.pids, c.rss, c.swap_bytes), ("orphan", [11], 120 * MIB, 200 * MIB))
        self.assertTrue(c.summary.startswith("孤児 (親が PID 1): 開発サーバ pid 11 ×2 "))

    def test_other_candidates_are_subtracted(self):
        # tmux の木の中の孤児 (作業ディレクトリが消えた preview) は孤児の行で数え、置き去りの合計から引く
        procs = [
            make_proc(40, "tmux: server", "tmux", rss=5 * MIB),
            make_proc(52, "bash", "-bash", ppid=40, rss=4 * MIB),
            make_proc(520, "node", "node", "/x/vite/bin/vite.js", "preview", ppid=52, rss=300 * MIB, cwd=self.GONE),
            make_proc(53, "bash", "-bash", ppid=40, rss=4 * MIB),
            make_proc(530, "python3", "python3", "notebook.py", ppid=53, rss=60 * MIB),
        ]
        self.assertEqual([(c.type, c.pids) for c in self.find(procs, scoped=(40,))], [("orphan", [520])])
        procs[-1].rss = 150 * MIB
        found = self.find(procs, scoped=(40,))
        self.assertEqual([(c.type, c.pids) for c in found], [("orphan", [520]), ("leftover", [40])])
        self.assertEqual(found[1].rss, (5 + 4 + 4 + 150) * MIB)


class IgnoreTest(TmpTestCase):
    """config.toml の why.ignore (procs-ignore)。12/22 に置き去りに出た zenn preview と同じ形:
    sh -c npm run preview (700、親は PID 1) → npm run preview (701) → sh -c zenn preview (702) → node zenn preview (703、148MB)。
    710 は親が PID 1 の python3 probe_server.py (120MB)。721 は agentseats ignore add を演じるプロセス (720 はそれを起動したシェル)。
    起動から 10 時間 (proc/uptime は 45000 秒)、cgroup は session-5.scope"""

    AGENTSEATS_PID = 721

    def setUp(self):
        super().setUp()
        self.root = os.path.join(self.tmp, "root")
        shutil.copytree(os.path.join(FIXTURES, "procs-ignore"), self.root, symlinks=True)

    def write_config(self, text):
        path = self.mkdir("config", "agentseats")
        with open(os.path.join(path, "config.toml"), "w") as f:
            f.write(text)

    def report(self):
        with (
            mock.patch("agentseats.why.big_dirs", return_value=(T0, [])),
            mock.patch("os.sysconf", return_value=CLOCK_TICKS),
        ):
            return report(root=self.root, self_pid=self.AGENTSEATS_PID)

    def run_why(self, argv):
        out, err = io.StringIO(), io.StringIO()
        with (
            mock.patch("agentseats.cli.report", side_effect=self.report),
            mock.patch("time.time", return_value=T0),
            contextlib.redirect_stdout(out),
            contextlib.redirect_stderr(err),
        ):
            code = main(argv)
        return code, out.getvalue(), err.getvalue()

    def candidates(self, lines):
        return lines[lines.index("止めると空く候補") + 1:lines.index("ディスクの大物: なし (いま測った)")]

    def test_without_config(self):
        result = self.report()
        self.assertEqual([(c.type, c.pids) for c in result.candidates], [("leftover", [701]), ("leftover", [710])])
        self.assertEqual(result.candidates[0].summary, "置き去り: npm run preview → zenn preview (pid 701、起動から 10 時間、親なし)")
        self.assertEqual(result.ignored, 0)
        code, out, err = self.run_why(["why"])
        self.assertEqual((code, err), (0, ""))
        self.assertNotIn("除外", out)
        self.assertEqual(json.loads(self.run_why(["why", "--json"])[1])["ignored"], 0)

    def test_zenn_preview_is_ignored(self):
        self.write_config('[why]\n# 候補に出さないもの\nignore = ["zenn preview"]\n')
        # 3.11 以上 (tomllib) でも 3.10 (tomllib なし) でも同じ
        for tomllib in (config.tomllib, None):
            with self.subTest(tomllib=tomllib), mock.patch.object(config, "tomllib", tomllib):
                result = self.report()
                self.assertEqual([(c.type, c.pids) for c in result.candidates], [("leftover", [710])])
                self.assertEqual(result.ignored, 1)
                code, out, err = self.run_why(["why"])
                self.assertEqual((code, err), (0, ""))
                self.assertEqual(self.candidates(out.splitlines()), [
                    "  120MB  置き去り: python3 /home/user/work/probe/probe_server.py --port 9000 (pid 710、起動から 10 時間、親なし)",
                    "  除外 1 本 (config.toml の why.ignore)",
                ])
                data = json.loads(self.run_why(["why", "--json"])[1])
                self.assertEqual(data["ignored"], 1)
                self.assertEqual([c["pids"] for c in data["candidates"]], [[710]])

    def test_ignored_tree_stays_in_outside(self):
        # 重さは見えたままにする: セッション外の上位には残る
        self.write_config('[why]\nignore = ["zenn preview"]\n')
        result = self.report()
        self.assertEqual(
            [(t.pid, t.command, t.rss, t.swap_bytes) for t in result.outside[:2]],
            [(703, "zenn preview", 100 * MIB, 48 * MIB), (710, "python3 probe_server.py", 120 * MIB, 0)],
        )
        lines = self.run_why(["why"])[1].splitlines()
        self.assertIn("  148MB (うち swap 48MB)  pid 703  zenn preview", lines)

    def test_cmdline_substring(self):
        # probe_server.py はコマンドの型 (python3 probe_server.py) とは違うが、cmdline に含まれる
        self.write_config('[why]\nignore = ["probe_server.py"]\n')
        result = self.report()
        self.assertEqual([(c.type, c.pids) for c in result.candidates], [("leftover", [701])])
        self.assertEqual(result.ignored, 1)

    def test_all_ignored(self):
        self.write_config('[why]\nignore = [\n  "zenn preview",  # 本の原稿\n  "probe_server.py",\n]\n')
        lines = self.run_why(["why"])[1].splitlines()
        i = lines.index("止めると空く候補: なし")
        self.assertEqual(lines[i + 1], "  除外 2 本 (config.toml の why.ignore)")

    def test_broken_config_warns_and_ignores_nothing(self):
        for text in ('[why]\nignore = ["zenn preview"\n', '[why]\nignore = "zenn preview"\n'):
            with self.subTest(text=text):
                self.write_config(text)
                code, out, err = self.run_why(["why"])
                self.assertEqual(code, 0)
                self.assertEqual(len(err.splitlines()), 1)
                self.assertIn("除外なしで続ける", err)
                self.assertEqual(len(self.candidates(out.splitlines())), 2)
                self.assertNotIn("除外 ", out)

    def test_hits(self):
        # 当たったプロセスのうち祖先が当たっていないもの (702 の sh) を 1 本とし、その下でいちばん重いもの (703) を出す。
        # agentseats 自身 (721) と、それを起動したシェル (720) は語を含むが数えない
        self.assertEqual(ignore_hits("zenn preview", root=self.root, self_pid=self.AGENTSEATS_PID), [("zenn preview", 703)])
        self.assertEqual(ignore_hits("zenn preview", root=self.root, self_pid=0), [
            ("zenn preview", 703), ("python3 agentseats", 721),
        ])
        # 広い語でも、いちばん上の当たり (700 の sh -c npm run preview) で 1 本
        self.assertEqual(ignore_hits("preview", root=self.root, self_pid=self.AGENTSEATS_PID), [("zenn preview", 703)])
        self.assertEqual(ignore_hits("probe_server.py", root=self.root, self_pid=self.AGENTSEATS_PID), [
            ("python3 probe_server.py", 710),
        ])
        self.assertEqual(ignore_hits("nothing-matches", root=self.root, self_pid=self.AGENTSEATS_PID), [])

    def test_ignore_add_prints_hits(self):
        out = io.StringIO()
        with (
            mock.patch("agentseats.cli.ignore_hits", side_effect=lambda word: ignore_hits(word, self.root, 721)),
            contextlib.redirect_stdout(out),
        ):
            code = main(["ignore", "add", "zenn preview"])
        self.assertEqual(code, 0)
        path = os.path.join(self.tmp, "config", "agentseats", "config.toml")
        self.assertEqual(out.getvalue().splitlines(), [
            f"追加した: zenn preview ({path})",
            "いま当たるもの 1 本: zenn preview (pid 703)",
        ])
        self.assertEqual(self.report().ignored, 1)


class IgnoreShapeTest(TmpTestCase):
    """why.ignore に当たったプロセスとその子孫だけを、候補の判定の前に取り除く。
    置き去りの大きさ・重複の本数は残りで測り直し、「除外 N 本」は消えた行の数。cgroup は session-3.scope"""

    SCOPE = "0::/user.slice/user-1000.slice/session-3.scope\n"
    SEVEN_HOURS_AGO = round((UPTIME - 7 * HOUR) * CLOCK_TICKS)

    def setUp(self):
        super().setUp()
        # cwd は root (self.tmp) の下のパス
        self.mkdir("repos", "site", ".git")
        self.repo = "/repos/site"

    def find(self, procs, ignore, scoped=()):
        """(ignore を効かせた候補, 除外の本数)。report と同じく、効かせる前と比べて数える"""
        for pid in scoped:
            with open(os.path.join(self.mkdir("proc", str(pid)), "cgroup"), "w") as f:
                f.write(self.SCOPE)
        sessions, outside = group_sessions(procs, self_pid=0)
        before = find_candidates(sessions, outside, root=self.tmp, uptime=UPTIME, clock_ticks=CLOCK_TICKS)
        after = find_candidates(sessions, outside, root=self.tmp, uptime=UPTIME, clock_ticks=CLOCK_TICKS, ignore=ignore)
        return after, ignored_count(before, after)

    def test_rest_of_the_tree_stays(self):
        # tmux の別のペインの止め忘れ (notebook.py) は、zenn preview を外しても残る。大きさは残りで測る
        procs = [
            make_proc(40, "tmux: server", "tmux", rss=5 * MIB),
            make_proc(52, "bash", "-bash", ppid=40, rss=4 * MIB),
            make_proc(520, "node", "node", "/x/node_modules/.bin/zenn", "preview", ppid=52, rss=150 * MIB),
            make_proc(53, "bash", "-bash", ppid=40, rss=4 * MIB),
            make_proc(530, "python3", "python3", "notebook.py", ppid=53, rss=150 * MIB),
        ]
        [c], ignored = self.find(procs, ["zenn preview"], scoped=(40,))
        self.assertEqual((c.type, c.pids, c.rss), ("leftover", [40], (5 + 4 + 4 + 150) * MIB))
        self.assertEqual(c.summary, "置き去り: tmux → python3 notebook.py (pid 40、起動から 8 時間、親なし)")
        self.assertEqual(ignored, 0)

    def test_leftover_below_100mb_after_ignoring_is_gone(self):
        procs = [
            make_proc(10, "sh", "sh", "-c", "npm run preview", rss=MIB),
            make_proc(11, "npm run preview", "npm run preview", ppid=10, rss=15 * MIB),
            make_proc(12, "sh", "sh", "-c", "zenn preview", ppid=11, rss=MIB),
            make_proc(13, "node", "node", "/x/node_modules/.bin/zenn", "preview", ppid=12, rss=148 * MIB),
        ]
        self.assertEqual(self.find(procs, ["zenn preview"], scoped=(11,)), ([], 1))
        # 当たらない語なら今と同じ
        [c], ignored = self.find(procs, ["zenn dev"], scoped=(11,))
        self.assertEqual((c.pids, ignored), ([11], 0))

    def test_duplicate_devservers_are_counted_again(self):
        # 除外した astro preview を数えず、Claude が立てた astro dev 2 本の重複は残る
        repo = self.repo
        procs = [
            make_proc(10, "claude", "claude", cwd=repo),
            make_proc(11, "node", "node", "/x/node_modules/.bin/astro", "dev", ppid=10, rss=100 * MIB, cwd=repo),
            make_proc(12, "node", "node", "/x/node_modules/.bin/astro", "dev", ppid=10, rss=100 * MIB, cwd=repo),
            make_proc(20, "claude", "claude", cwd=repo),
            make_proc(21, "node", "node", "/x/node_modules/.bin/astro", "preview", ppid=20, rss=100 * MIB, cwd=repo),
        ]
        [c], ignored = self.find(procs, ["astro preview"])
        self.assertEqual((c.type, c.pids, c.rss), ("devserver-duplicate", [11, 12], 200 * MIB))
        self.assertIn("で開発サーバが 2 本 (pid 11、pid 12)", c.summary)
        self.assertEqual(ignored, 0)
        # 1 本になれば行ごと消える
        self.assertEqual(self.find([p for p in procs if p.pid != 12], ["astro preview"]), ([], 1))

    def test_orphan_long_chrome_and_mcp_copy(self):
        for procs, word in (
            ([make_proc(11, "node", "node", "/x/node_modules/.bin/vite", rss=MIB)], "vite"),
            ([
                make_proc(10, "claude", "claude"),
                make_proc(11, "chrome", "/opt/google/chrome/chrome", ppid=10, rss=MIB, starttime=self.SEVEN_HOURS_AGO),
            ], "chrome"),
            ([
                make_proc(10, "claude", "claude"),
                make_proc(11, "node", "node", "/x/mcp/server.js", ppid=10, rss=MIB),
                make_proc(20, "claude", "claude"),
                make_proc(21, "node", "node", "/x/mcp/server.js", ppid=20, rss=MIB),
            ], "mcp/server.js"),
        ):
            with self.subTest(word=word):
                self.assertEqual(len(self.find(procs, [])[0]), 1)
                self.assertEqual(self.find(procs, [word]), ([], 1))

    def test_claude_is_matched_by_command_type_only(self):
        # claude の cmdline (--chrome・プロンプト全文) は見ない。型 (comm) が当たれば、その下ごと外す
        procs = [
            make_proc(10, "claude", "claude", "--chrome", "-p", "zenn preview を止めないで"),
            make_proc(11, "chrome", "/opt/google/chrome/chrome", ppid=10, rss=MIB, starttime=self.SEVEN_HOURS_AGO),
        ]
        for word in ("--chrome", "zenn preview"):
            with self.subTest(word=word):
                [c], ignored = self.find(procs, [word])
                self.assertEqual((c.type, ignored), ("long-chrome", 0))
        self.assertEqual(self.find(procs, ["claude"]), ([], 1))

    def test_shell_is_matched_by_cmdline(self):
        procs = [
            make_proc(10, "bash", "bash", "/home/user/bin/start-preview.sh"),
            make_proc(11, "node", "node", "/x/server.js", ppid=10, rss=150 * MIB),
        ]
        [c], _ = self.find(procs, [], scoped=(11,))
        self.assertEqual(c.pids, [11])
        self.assertEqual(self.find(procs, ["start-preview.sh"], scoped=(11,)), ([], 1))

    def test_case_is_kept(self):
        procs = [make_proc(11, "node", "node", "/x/node_modules/.bin/vite", rss=MIB)]
        self.assertEqual(len(self.find(procs, ["Vite"])[0]), 1)


class IgnoreReportTest(FixtureTestCase):
    def test_sessions_and_outside_are_kept(self):
        # astro dev を外すと開発サーバの重複は消えるが、セッションの内訳とセッション外はそのまま
        with (
            mock.patch("agentseats.why.big_dirs", return_value=(T0, [])),
            mock.patch("os.sysconf", return_value=CLOCK_TICKS),
        ):
            before = report(root=self.root, self_pid=SELF_PID, ignore=[])
            after = report(root=self.root, self_pid=SELF_PID, ignore=["astro dev"])
        self.assertIn("devserver-duplicate", {c.type for c in before.candidates})
        self.assertNotIn("devserver-duplicate", {c.type for c in after.candidates})
        self.assertEqual((before.ignored, after.ignored), (0, 1))
        self.assertEqual(after.sessions, before.sessions)
        self.assertEqual(after.outside, before.outside)


class SwapWeightTest(unittest.TestCase):
    """重さは RSS + VmSwap。合計・セッション外の上位・候補の並び順のどれも"""

    def test_outside_top5(self):
        _, outside = group_sessions([
            make_proc(10, "gnome-shell", "/usr/bin/gnome-shell", rss=200 * MIB),
            make_proc(11, "notesapp", "python3", "/x/.venv/bin/notesapp", "--headless-test", rss=MIB, swap=700 * MIB),
            make_proc(12, "swapped", "/usr/bin/swapped", swap=5 * MIB),
            make_proc(13, "kthreadd", rss=0),
        ], self_pid=0)
        trees = heavy_outside(outside)
        self.assertEqual([(t.pid, t.rss, t.swap_bytes) for t in trees], [
            (11, MIB, 700 * MIB), (10, 200 * MIB, 0), (12, 0, 5 * MIB),
        ])

    def test_sessions_and_kinds(self):
        sessions, _ = group_sessions([
            make_proc(10, "claude", "claude", rss=400 * MIB),
            make_proc(20, "claude", "claude", rss=300 * MIB),
            make_proc(21, "node", "node", "/x/node_modules/.bin/vitest", ppid=20, rss=100 * MIB, swap=300 * MIB),
        ], self_pid=0)
        rows = session_rows(sessions)
        # total_rss と rss は RSS のまま。並びは RSS + swap
        self.assertEqual(
            [(r.root_pid, r.total_rss, r.swap_bytes) for r in rows], [(20, 400 * MIB, 300 * MIB), (10, 400 * MIB, 0)]
        )
        self.assertEqual(rows[0].kinds, [KindTotal("test-app", 100 * MIB, 1, 300 * MIB), KindTotal("self", 300 * MIB, 1)])

    def test_candidates(self):
        sessions, outside = group_sessions([
            make_proc(11, "node", "node", "/x/node_modules/.bin/vite", rss=30 * MIB),
            make_proc(12, "node", "node", "/x/astro.mjs", "preview", rss=2 * MIB, swap=80 * MIB),
        ], self_pid=0)
        found = find_candidates(sessions, outside, uptime=UPTIME, clock_ticks=CLOCK_TICKS)
        self.assertEqual(
            [(c.pids, c.rss, c.swap_bytes) for c in found], [([12], 2 * MIB, 80 * MIB), ([11], 30 * MIB, 0)]
        )

    def test_ledger_peak_is_rss(self):
        # 台帳が読むセッションの合計と種類別は RSS のまま
        [s], _ = group_sessions([
            make_proc(10, "claude", "claude", rss=300 * MIB, swap=100 * MIB),
        ], self_pid=0)
        self.assertEqual((s.total_rss, s.by_kind), (300 * MIB, {"self": 300 * MIB}))


class WorktreeTest(TmpTestCase):
    def setUp(self):
        super().setUp()
        self.main = self.mkdir("repos", "agentseats")
        gitdir = self.mkdir("repos", "agentseats", ".git", "worktrees", "run-1")
        with open(os.path.join(gitdir, "commondir"), "w") as f:
            f.write("../..\n")
        self.work = self.mkdir("worktrees", "run-1")
        with open(os.path.join(self.work, ".git"), "w") as f:
            f.write(f"gitdir: {gitdir}\n")

    def test_git_root(self):
        self.assertEqual(git_root(os.path.join(self.main, "src")), self.main)
        self.assertEqual(git_root(self.work), self.work)
        self.assertIsNone(git_root(self.mkdir("plain")))
        self.assertIsNone(git_root(None))

    def test_git_root_under_root(self):
        self.mkdir("root", "home", "user", "repos", "site", ".git")
        self.assertEqual(git_root("/home/user/repos/site/src", os.path.join(self.tmp, "root")), "/home/user/repos/site")

    def test_session_repo_is_main_repo(self):
        # 台帳と同じく、worktree は本体の repo 名にする
        sessions, _ = group_sessions([make_proc(10, "claude", "claude", cwd=self.work)], self_pid=0)
        self.assertEqual(session_rows(sessions)[0].repo, "agentseats")

    def test_devservers_in_main_and_worktree_are_not_duplicates(self):
        procs = [
            make_proc(10, "claude", "claude", cwd=self.main),
            make_proc(11, "node", "node", "/x/.bin/vite", ppid=10, rss=MIB, cwd=self.main),
            make_proc(20, "claude", "claude", cwd=self.work),
            make_proc(21, "node", "node", "/x/.bin/vite", ppid=20, rss=MIB, cwd=self.work),
        ]
        sessions, outside = group_sessions(procs, self_pid=0)
        self.assertEqual(find_candidates(sessions, outside, uptime=UPTIME, clock_ticks=CLOCK_TICKS), [])


class DuTest(TmpTestCase):
    def write(self, *parts, size):
        path = os.path.join(self.tmp, *parts)
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "wb") as f:
            # 圧縮するファイルシステムでも小さくならないように
            f.write(os.urandom(size))

    def test_counts_nested_files(self):
        self.write("d", "a", size=64 * KIB)
        self.write("d", "sub", "deeper", "b", size=128 * KIB)
        size, truncated = du(os.path.join(self.tmp, "d"))
        self.assertFalse(truncated)
        self.assertGreaterEqual(size, 192 * KIB)
        self.assertLess(size, 256 * KIB)

    def test_does_not_follow_symlinks(self):
        self.write("big", "file", size=MIB)
        self.write("d", "a", size=4 * KIB)
        os.symlink(os.path.join(self.tmp, "big"), os.path.join(self.tmp, "d", "link"))
        size, _ = du(os.path.join(self.tmp, "d"))
        self.assertLess(size, MIB)

    def test_stops_after_timeout(self):
        for name in ("a", "b", "c"):
            self.write("d", name, "file", size=64 * KIB)
        ticks = iter([0, 5, 11])
        size, truncated = du(os.path.join(self.tmp, "d"), timeout=10, clock=lambda: next(ticks))
        self.assertTrue(truncated)
        full, _ = du(os.path.join(self.tmp, "d"))
        self.assertGreaterEqual(size, 64 * KIB)
        self.assertLess(size, full)


class BigDirsTest(TmpTestCase):
    def setUp(self):
        super().setUp()
        self.npm = self.mkdir("npm")
        self.work = self.mkdir("work")
        self.paths = (self.npm, self.work)
        self.cache = os.path.join(self.tmp, "cache", "agentseats", "du.json")
        self.free = 5 * GIB
        patcher = mock.patch("os.statvfs", lambda path: types.SimpleNamespace(f_bavail=self.free // 4096, f_frsize=4096))
        patcher.start()
        self.addCleanup(patcher.stop)
        sizes = {self.npm: 12 * GIB, self.work: 3 * GIB}
        patcher = mock.patch("agentseats.why.du", side_effect=lambda path: (sizes[path], False))
        self.du = patcher.start()
        self.addCleanup(patcher.stop)

    def big_dirs(self, now, **kwargs):
        return big_dirs(**{"paths": self.paths, "cache_path": self.cache, "now": now, **kwargs})

    def test_biggest_first(self):
        measured_at, dirs = self.big_dirs(T0)
        self.assertEqual(measured_at, T0)
        self.assertEqual(dirs, [BigDir(self.npm, 12 * GIB, False), BigDir(self.work, 3 * GIB, False)])

    def test_cache_within_an_hour_is_not_measured_again(self):
        self.big_dirs(T0)
        self.assertEqual(self.du.call_count, 2)
        measured_at, dirs = self.big_dirs(T0 + HOUR - 1)
        self.assertEqual(self.du.call_count, 2)
        self.assertEqual(measured_at, T0)
        self.assertEqual(dirs, [BigDir(self.npm, 12 * GIB, False), BigDir(self.work, 3 * GIB, False)])

    def test_cache_after_an_hour_is_measured_again(self):
        self.big_dirs(T0)
        measured_at, _ = self.big_dirs(T0 + HOUR)
        self.assertEqual(self.du.call_count, 4)
        self.assertEqual(measured_at, T0 + HOUR)

    def test_freeing_1gb_measures_again(self):
        # 掃除した直後の why は、1 時間以内でも減った値を出す
        self.big_dirs(T0)
        self.free += GIB
        measured_at, _ = self.big_dirs(T0 + 60)
        self.assertEqual(self.du.call_count, 4)
        self.assertEqual(measured_at, T0 + 60)

    def test_small_or_negative_change_keeps_cache(self):
        self.big_dirs(T0)
        self.free += GIB - 4096
        self.big_dirs(T0 + 60)
        # ビルドなどで空きが減っただけなら測り直さない
        self.free -= 3 * GIB
        self.big_dirs(T0 + 120)
        self.assertEqual(self.du.call_count, 2)

    def test_cache_from_the_future_is_measured_again(self):
        self.big_dirs(T0)
        self.big_dirs(T0 - 60)
        self.assertEqual(self.du.call_count, 4)

    def test_truncated_is_cached_with_its_mark(self):
        self.du.side_effect = lambda path: (GIB, True)
        self.big_dirs(T0)
        _, dirs = self.big_dirs(T0 + 60)
        self.assertEqual(self.du.call_count, 2)
        self.assertTrue(all(d.truncated for d in dirs))

    def test_missing_path_is_skipped(self):
        shutil.rmtree(self.work)
        _, dirs = self.big_dirs(T0)
        self.assertEqual(dirs, [BigDir(self.npm, 12 * GIB, False)])

    def test_other_paths_are_measured_again(self):
        self.big_dirs(T0)
        self.big_dirs(T0 + 60, paths=(self.npm,))
        self.assertEqual(self.du.call_count, 3)

    def test_broken_cache_is_measured_again(self):
        os.makedirs(os.path.dirname(self.cache))
        for text in ("{", "[]", '{"paths": 1}'):
            with self.subTest(text=text):
                with open(self.cache, "w") as f:
                    f.write(text)
                self.du.reset_mock()
                self.big_dirs(T0)
                self.assertEqual(self.du.call_count, 2)

    def test_unwritable_cache_is_ignored(self):
        blocker = os.path.join(self.tmp, "file")
        open(blocker, "w").close()
        cache = os.path.join(blocker, "du.json")
        self.big_dirs(T0, cache_path=cache)
        _, dirs = self.big_dirs(T0 + 60, cache_path=cache)
        self.assertEqual(self.du.call_count, 4)
        self.assertEqual(len(dirs), 2)


class ReportTest(FixtureTestCase):
    def test_report_on_fixtures(self):
        disk = [BigDir("~/.npm", 11 * GIB, False)]
        with mock.patch("agentseats.why.big_dirs", return_value=(T0, disk)):
            result = report(root=self.root, self_pid=SELF_PID)
        self.assertEqual([s.root_pid for s in result.sessions], [100, 300, 200])
        self.assertEqual(len(result.outside), 5)
        self.assertEqual(
            {c.type for c in result.candidates}, {"devserver-duplicate", "long-chrome", "orphan", "mcp-duplicate"}
        )
        self.assertEqual((result.disk, result.disk_measured_at), (disk, T0))
        json.dumps(dataclasses.asdict(result))


class WhyCommandTest(unittest.TestCase):
    REPORT = Report(
        sessions=[
            SessionRow(100, "site", "/home/user/repos/site", 1668 * MIB, [
                KindTotal("test-app", 791 * MIB, 2), KindTotal("chrome", 518 * MIB, 7), KindTotal("self", 359 * MIB, 1),
            ]),
            SessionRow(200, None, "/srv/work", 449 * MIB, [KindTotal("self", 441 * MIB, 1), KindTotal("mcp", 8 * MIB, 7)]),
        ],
        outside=[Tree(1265, "chrome", "chrome", 1269 * MIB, 31), Tree(933, "other", "fluidsynth", 144 * MIB, 1)],
        candidates=[
            Candidate("long-chrome", "Chrome が 7 時間開きっぱなし: pid 110 ×7 (セッション pid 100 site)", [110], 518 * MIB),
        ],
        disk=[BigDir("~/.npm", round(11.8 * GIB), False), BigDir("/tmp", round(3.6 * GIB), True)],
        disk_measured_at=T0 - 12 * 60,
    )

    def run_main(self, argv, result=REPORT):
        out, err = io.StringIO(), io.StringIO()
        with (
            mock.patch("agentseats.cli.report", side_effect=[result]) as report_mock,
            mock.patch("time.time", return_value=T0),
            contextlib.redirect_stdout(out),
            contextlib.redirect_stderr(err),
        ):
            code = main(argv)
        report_mock.assert_called_once_with()
        return code, out.getvalue(), err.getvalue()

    def test_text(self):
        code, out, err = self.run_main(["why"])
        self.assertEqual(code, 0)
        self.assertEqual(err, "")
        self.assertEqual(out.splitlines(), [
            "セッション 2 本 (重い順)",
            "  1,668MB  pid 100  site       テスト用アプリ ×2 791MB、Chrome ×7 518MB、本体 359MB",
            "    449MB  pid 200  /srv/work  本体 441MB、MCP ×7 8MB",
            "セッション外 (重い順に 2 本)",
            "  1,269MB  pid 1265  chrome ×31",
            "    144MB  pid 933   fluidsynth",
            "止めると空く候補",
            "  518MB  Chrome が 7 時間開きっぱなし: pid 110 ×7 (セッション pid 100 site)",
            "ディスクの大物 (12 分前に測った)",
            "  ~/.npm  11.8GB",
            "  /tmp    3.6GB 以上 (打ち切り)",
        ])

    def test_text_when_nothing(self):
        empty = Report(sessions=[], outside=[], candidates=[], disk=[], disk_measured_at=T0)
        _, out, _ = self.run_main(["why"], empty)
        self.assertEqual(out.splitlines(), [
            "Claude のセッションなし",
            "セッション外: なし",
            "止めると空く候補: なし",
            "ディスクの大物: なし (いま測った)",
        ])

    def test_json(self):
        for argv in (["why", "--json"], ["--json", "why"]):
            with self.subTest(argv=argv):
                code, out, _ = self.run_main(argv)
                self.assertEqual(code, 0)
                data = json.loads(out)
                self.assertEqual(set(data), {"sessions", "outside", "candidates", "disk", "disk_measured_at", "ignored"})
                self.assertEqual(
                    data["sessions"][0]["kinds"][0], {"kind": "test-app", "rss": 791 * MIB, "count": 2, "swap_bytes": 0}
                )
                self.assertEqual(data["candidates"], [{
                    "type": "long-chrome",
                    "summary": "Chrome が 7 時間開きっぱなし: pid 110 ×7 (セッション pid 100 site)",
                    "pids": [110],
                    "rss": 518 * MIB,
                    "swap_bytes": 0,
                }])
                self.assertEqual(data["disk"][1], {"path": "/tmp", "bytes": round(3.6 * GIB), "truncated": True})

    def test_text_with_swap(self):
        result = Report(
            sessions=[
                SessionRow(100, "site", "/home/user/repos/site", 500 * MIB, [
                    KindTotal("test-app", 100 * MIB, 2, 300 * MIB), KindTotal("self", 400 * MIB, 1),
                ], 300 * MIB),
                SessionRow(200, "hub", "/home/user/repos/hub", 449 * MIB, [KindTotal("self", 449 * MIB, 1)]),
            ],
            outside=[Tree(500, "other", "python3 notesapp", MIB, 1, 726 * MIB), Tree(1265, "chrome", "chrome", 369 * MIB, 31)],
            candidates=[
                Candidate("orphan", "孤児 (親が PID 1・作業ディレクトリが消えている): 開発サーバ pid 510", [510], 2 * MIB, 80 * MIB),
                Candidate("orphan", "孤児 (親が PID 1): 開発サーバ pid 400", [400], 60 * MIB),
            ],
            disk=[],
            disk_measured_at=T0,
        )
        _, out, _ = self.run_main(["why"], result)
        self.assertEqual(out.splitlines()[:9], [
            "セッション 2 本 (重い順)",
            "  800MB (うち swap 300MB)  pid 100  site  テスト用アプリ ×2 400MB (うち swap 300MB)、本体 400MB",
            "  449MB                    pid 200  hub   本体 449MB",
            "セッション外 (重い順に 2 本)",
            "  727MB (うち swap 726MB)  pid 500   python3 notesapp",
            "  369MB                    pid 1265  chrome ×31",
            "止めると空く候補",
            "  82MB (うち swap 80MB)  孤児 (親が PID 1・作業ディレクトリが消えている): 開発サーバ pid 510",
            "  60MB                   孤児 (親が PID 1): 開発サーバ pid 400",
        ])

    def test_small_swap_is_not_shown(self):
        # 1MB 未満の swap は「うち swap 0MB」になるだけなので添えない (重さには入れる)
        result = Report(
            sessions=[], outside=[Tree(933, "other", "fluidsynth", 144 * MIB, 1, 768 * KIB)], candidates=[], disk=[],
            disk_measured_at=T0,
        )
        _, out, _ = self.run_main(["why"], result)
        self.assertIn("  145MB  pid 933  fluidsynth", out.splitlines())

    def test_failure_still_exits_0(self):
        code, out, err = self.run_main(["why"], OSError("no proc"))
        self.assertEqual(code, 0)
        self.assertEqual(out, "")
        self.assertIn("測れない", err)


class NoSignalTest(unittest.TestCase):
    def test_no_code_sends_signals(self):
        # why は候補を出すだけで、どのプロセスも止めない
        for name in sorted(os.listdir(SRC)):
            if not name.endswith(".py"):
                continue
            with open(os.path.join(SRC, name)) as f:
                source = f.read()
            for word in ("os.kill", "killpg", ".kill(", "send_signal", ".terminate(", "import signal", "subprocess"):
                with self.subTest(file=name, word=word):
                    self.assertNotIn(word, source)


@unittest.skipUnless(os.path.isdir("/proc/self"), "needs /proc")
class RealProcTest(unittest.TestCase):
    def test_report(self):
        with mock.patch("agentseats.why.big_dirs", return_value=(T0, [])):
            result = report()
        pids = [pid for c in result.candidates for pid in c.pids] + [t.pid for t in result.outside]
        self.assertNotIn(os.getpid(), pids)
        json.dumps(dataclasses.asdict(result))


if __name__ == "__main__":
    unittest.main()
