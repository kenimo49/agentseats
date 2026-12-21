import os
import unittest
from unittest import mock

from agentseats.sessions import Proc, classify, group_sessions, read_procs

FIXTURE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "fixtures", "procs")
# VmSwap の行を持つ止め忘れのプロセス (500・510・520)
LEFTOVER_FIXTURE = os.path.join(os.path.dirname(FIXTURE), "procs-leftover")
KIB = 1024
MIB = 1024 ** 2
# fixture の中で agentseats を演じるプロセス (セッション A の Bash ツール 150 の子)
SELF_PID = 151


def make_proc(pid, comm, *argv, ppid=1, rss=0):
    return Proc(pid=pid, comm=comm, ppid=ppid, starttime=0, cmdline=list(argv), rss=rss, cwd=None)


def all_pids(sessions, outside):
    return [p.pid for s in sessions for p in s.procs] + [p.pid for p in outside]


class ReadProcsTest(unittest.TestCase):
    def setUp(self):
        self.procs = {p.pid: p for p in read_procs(root=FIXTURE)}

    def test_stat(self):
        p = self.procs[100]
        self.assertEqual((p.pid, p.comm, p.ppid, p.starttime), (100, "claude", 50, 10000))

    def test_comm_with_space(self):
        self.assertEqual(self.procs[40].comm, "tmux: server")
        self.assertEqual(self.procs[40].ppid, 1)

    def test_cmdline(self):
        self.assertEqual(
            self.procs[120].cmdline,
            ["node", "/home/user/repos/site/node_modules/.bin/astro", "dev", "--port", "4321"],
        )

    def test_rss_in_bytes(self):
        self.assertEqual(self.procs[111].rss, 100 * KIB)

    def test_kernel_thread(self):
        self.assertEqual(self.procs[2].cmdline, [])
        self.assertEqual(self.procs[2].rss, 0)
        self.assertEqual(self.procs[2].swap, 0)

    def test_swap_in_bytes(self):
        procs = {p.pid: p for p in read_procs(root=LEFTOVER_FIXTURE)}
        self.assertEqual((procs[500].rss, procs[500].swap), (MIB, 700 * MIB))

    def test_no_vmswap_line_is_0(self):
        # procs の status には VmSwap の行が無い (古いカーネル・権限なしと同じ形)
        self.assertEqual(self.procs[111].swap, 0)
        self.assertEqual(self.procs[111].rss, 100 * KIB)

    def test_deleted_cwd_keeps_the_mark(self):
        procs = {p.pid: p for p in read_procs(root=LEFTOVER_FIXTURE)}
        self.assertEqual(procs[510].cwd, "/home/user/work/loop/wt-21 (deleted)")

    def test_cwd(self):
        self.assertEqual(self.procs[100].cwd, "/home/user/repos/site")

    def test_unreadable_cwd_is_none(self):
        self.assertIsNone(self.procs[1].cwd)

    def test_vanished_pid_is_skipped(self):
        # 999 はディレクトリだけ残って stat が読めない
        self.assertNotIn(999, self.procs)
        self.assertEqual(len(self.procs), 21)


class GroupSessionsTest(unittest.TestCase):
    def setUp(self):
        self.sessions, self.outside = group_sessions(read_procs(root=FIXTURE), self_pid=SELF_PID)
        self.a, self.b = sorted(self.sessions, key=lambda s: s.root_pid)

    def kinds(self, session):
        return {p.pid: p.kind for p in session.procs}

    def test_two_sessions(self):
        self.assertEqual([s.root_pid for s in self.sessions], [100, 200])
        self.assertEqual(self.a.cwd, "/home/user/repos/site")
        self.assertEqual(self.b.cwd, "/home/user/repos/hub")

    def test_session_a_by_kind(self):
        self.assertTrue({"chrome", "devserver", "self"} <= self.a.by_kind.keys())
        self.assertEqual(self.a.by_kind, {
            "self": 300 * KIB,
            "chrome": 300 * KIB,
            "devserver": 150 * KIB,
            "shell": 3 * KIB,
            "test-app": 720 * KIB,
        })
        self.assertEqual(self.a.total_rss, 1473 * KIB)

    def test_session_b_by_kind(self):
        self.assertTrue({"mcp", "self"} <= self.b.by_kind.keys())
        self.assertEqual(self.b.by_kind, {"self": 650 * KIB, "mcp": 60 * KIB, "shell": 3 * KIB})
        self.assertEqual(self.b.total_rss, 713 * KIB)

    def test_child_claude_belongs_to_b(self):
        # B → bash (Bash ツール) → claude-latest -p は別セッションにならない
        self.assertNotIn(211, [s.root_pid for s in self.sessions])
        self.assertEqual(self.kinds(self.b)[211], "self")

    def test_outside(self):
        self.assertEqual([p.pid for p in self.outside], [1, 2, 40, 50, 51, 60])
        python = [p for p in self.outside if p.comm == "python3"]
        self.assertEqual([p.pid for p in python], [60])

    def test_excludes_self_and_launching_shell(self):
        pids = all_pids(self.sessions, self.outside)
        self.assertNotIn(SELF_PID, pids)
        self.assertNotIn(150, pids)
        # 自分を起動したシェルの上の claude と端末のシェルは数える
        self.assertIn(100, pids)
        self.assertIn(50, pids)

    def test_self_pid_defaults_to_getpid(self):
        with mock.patch("os.getpid", return_value=SELF_PID):
            sessions, outside = group_sessions(read_procs(root=FIXTURE))
        self.assertNotIn(SELF_PID, all_pids(sessions, outside))

    def test_counts_self_when_pid_differs(self):
        sessions, outside = group_sessions(read_procs(root=FIXTURE), self_pid=99999)
        a = min(sessions, key=lambda s: s.root_pid)
        self.assertEqual(a.by_kind["other"], 25 * KIB)
        self.assertEqual(a.by_kind["shell"], 6 * KIB)

    def test_bash_wrapper_is_shell(self):
        # cmdline は eval 'pkill -f chrome; uv run ... --with playwright ...' を持つ
        self.assertEqual(self.kinds(self.a)[130], "shell")
        self.assertEqual(self.kinds(self.b)[210], "shell")

    def test_test_runner_and_its_app(self):
        kinds = self.kinds(self.a)
        self.assertEqual(kinds[131], "test-app")
        # テスト対象のアプリは自分の cmdline では other、ランナーから test-app を継ぐ
        self.assertEqual(kinds[132], "test-app")


class ClassifyTest(unittest.TestCase):
    def kind(self, comm, *argv):
        return classify(make_proc(10, comm, *argv))

    def test_claude_is_self_before_cmdline(self):
        self.assertEqual(self.kind("claude", "claude", "--chrome"), "self")
        self.assertEqual(self.kind("claude-latest", "claude-latest", "-p", "mcp と astro dev を見て"), "self")

    def test_claude_exe_is_not_claude(self):
        self.assertEqual(self.kind("claude.exe", "/mnt/c/claude.exe", "--chrome-native-host"), "chrome")

    def test_shell_by_comm(self):
        self.assertEqual(self.kind("bash", "/bin/bash", "-c", "eval 'claude mcp list'"), "shell")
        self.assertEqual(self.kind("dash", "/bin/sh", "-c", "astro dev"), "shell")

    def test_chrome(self):
        self.assertEqual(self.kind("chrome-headless", "/x/chrome-headless-shell", "--headless"), "chrome")
        self.assertEqual(self.kind("chromium", "/usr/lib/chromium/chromium", "--type=gpu-process"), "chrome")

    def test_test_app(self):
        self.assertEqual(self.kind("node", "node", "/x/node_modules/.bin/vitest", "run"), "test-app")
        self.assertEqual(self.kind("node", "node", "/x/node_modules/.bin/jest"), "test-app")
        self.assertEqual(self.kind("npx", "npx", "playwright", "test"), "test-app")
        self.assertEqual(self.kind("python3", "python3", "-m", "pytest", "tests"), "test-app")

    def test_devserver(self):
        self.assertEqual(self.kind("node", "node", "/x/node_modules/.bin/astro", "dev", "--port", "4321"), "devserver")
        self.assertEqual(self.kind("node", "node", "/x/node_modules/.bin/vite"), "devserver")
        self.assertEqual(self.kind("node", "node", "/x/node_modules/.bin/next", "dev"), "devserver")
        self.assertEqual(self.kind("node", "node", "/x/node_modules/.bin/wrangler", "dev"), "devserver")
        # npm は process.title で argv を 1 つの文字列に書き換える
        self.assertEqual(self.kind("npm", "npm run dev"), "devserver")

    def test_preview(self):
        self.assertEqual(self.kind("node", "node", "/x/node_modules/.bin/astro", "preview"), "devserver")
        self.assertEqual(self.kind("node", "node", "/x/node_modules/.bin/vite", "preview"), "devserver")
        self.assertEqual(self.kind("node", "node", "/x/node_modules/.bin/astro", "build"), "other")

    def test_script_suffix_is_dropped(self):
        # node が起動するスクリプトは拡張子を持つ (実機の止め忘れはこの形)
        self.assertEqual(self.kind("node", "node", "/x/astro/astro.mjs", "preview", "--port", "4334"), "devserver")
        self.assertEqual(self.kind("node", "node", "/x/node_modules/astro/astro.js", "dev"), "devserver")
        self.assertEqual(self.kind("node", "node", "/x/node_modules/vite/bin/vite.js", "preview"), "devserver")
        self.assertEqual(self.kind("node", "node", "/x/node_modules/next/dist/bin/next.cjs", "dev"), "devserver")
        # 外すのは .js・.mjs・.cjs だけ、それも末尾の 1 つだけ
        self.assertEqual(self.kind("node", "node", "/x/astro.ts", "dev"), "other")
        self.assertEqual(self.kind("node", "node", "/x/vite.config.js"), "other")

    def test_vite_matches_by_word(self):
        self.assertEqual(self.kind("node", "node", "/x/vite-plugin-foo/build.js"), "other")
        self.assertEqual(self.kind("node", "node", "/x/node_modules/vitest/vitest.mjs", "run"), "test-app")

    def test_mcp(self):
        self.assertEqual(self.kind("node", "node", "/x/mcp/server.js"), "mcp")

    def test_lsp(self):
        self.assertEqual(self.kind("node", "node", "/x/typescript/lib/tsserver.js"), "lsp")
        self.assertEqual(self.kind("node", "node", "/x/bash-language-server/out/cli.js", "start"), "lsp")

    def test_other(self):
        self.assertEqual(self.kind("python3", "python3", "-m", "http.server"), "other")


class InheritKindTest(unittest.TestCase):
    def kinds(self, procs):
        sessions, outside = group_sessions(procs, self_pid=0)
        return {p.pid: p.kind for s in sessions for p in s.procs} | {p.pid: p.kind for p in outside}

    def test_inherits_through_shell(self):
        kinds = self.kinds([
            make_proc(10, "claude", "claude"),
            make_proc(11, "node", "node", "/x/node_modules/.bin/vite", ppid=10),
            make_proc(12, "sh", "sh", "-c", "esbuild --service", ppid=11),
            make_proc(13, "esbuild", "/x/esbuild", "--service=0.19.0", ppid=12),
        ])
        self.assertEqual(kinds[13], "devserver")

    def test_shell_and_self_do_not_pass(self):
        kinds = self.kinds([
            make_proc(10, "claude", "claude", "--chrome"),
            make_proc(11, "bash", "/bin/bash", "-c", "eval 'pkill -f chrome; python3 run.py'", ppid=10),
            make_proc(12, "python3", "python3", "run.py", ppid=11),
        ])
        self.assertEqual(kinds[12], "other")

    def test_does_not_inherit_across_claude(self):
        kinds = self.kinds([
            make_proc(10, "node", "node", "/x/mcp/server.js"),
            make_proc(11, "claude", "claude", "-p", "hi", ppid=10),
            make_proc(12, "python3", "python3", "run.py", ppid=11),
        ])
        self.assertEqual(kinds[12], "other")

    def test_claude_exe_under_chrome_is_not_a_session(self):
        sessions, outside = group_sessions([
            make_proc(10, "chrome", "/opt/google/chrome/chrome"),
            make_proc(11, "claude.exe", "/mnt/c/claude.exe", "--chrome-native-host", ppid=10),
        ], self_pid=0)
        self.assertEqual(sessions, [])
        self.assertEqual([p.pid for p in outside], [10, 11])

    def test_parent_cycle_does_not_hang(self):
        # 読む間に pid が使い回されると、親子が輪になることがある
        sessions, outside = group_sessions([
            make_proc(10, "claude", "claude", ppid=11),
            make_proc(11, "node", "node", "x.js", ppid=10),
        ], self_pid=0)
        self.assertEqual([[p.pid for p in s.procs] for s in sessions], [[10, 11]])
        self.assertEqual(outside, [])


@unittest.skipUnless(os.path.isdir("/proc/self"), "needs /proc")
class RealProcTest(unittest.TestCase):
    def test_reads_own_process(self):
        self.assertIn(os.getpid(), [p.pid for p in read_procs()])

    def test_group_excludes_self(self):
        sessions, outside = group_sessions(read_procs())
        self.assertNotIn(os.getpid(), all_pids(sessions, outside))


if __name__ == "__main__":
    unittest.main()
