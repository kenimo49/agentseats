import contextlib
import io
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

from agentseats.cli import main
from agentseats.metrics import Metrics

HERE = os.path.dirname(os.path.abspath(__file__))
SRC = os.path.join(os.path.dirname(HERE), "src")
MAN_PAGE = os.path.join(os.path.dirname(HERE), "contrib", "man", "agentseats.1")
GIB = 1024 ** 3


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


class CliTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = tmp.name
        self.state_path = os.path.join(tmp.name, "agentseats", "last.json")
        patcher = mock.patch("agentseats.cli.STATE_PATH", self.state_path)
        patcher.start()
        self.addCleanup(patcher.stop)
        # 実機の台帳に貯まった中央値で「1 本 ≒ 0.5GB」が変わらないよう、空の置き場にする
        patcher = mock.patch.dict(os.environ, {"AGENTSEATS_STATE_DIR": os.path.join(tmp.name, "state")})
        patcher.start()
        self.addCleanup(patcher.stop)
        patcher = mock.patch("time.sleep")
        self.sleep = patcher.start()
        self.addCleanup(patcher.stop)

    def run_main(self, argv, *readings):
        """read_metrics を readings (読んだ順) に差し替えて main を呼ぶ。(終了コード, stdout, stderr)"""
        out, err = io.StringIO(), io.StringIO()
        with (
            mock.patch("agentseats.cli.read_metrics", side_effect=list(readings)),
            contextlib.redirect_stdout(out),
            contextlib.redirect_stderr(err),
        ):
            code = main(argv)
        return code, out.getvalue(), err.getvalue()

    def test_text(self):
        code, out, _ = self.run_main([], metrics())
        self.assertEqual(code, 0)
        self.assertEqual(
            out.splitlines(),
            [
                "空き 4 席 (1 本 ≒ 0.5GB の見込み)",
                "空きメモリ: 2.5GB (緑)",
                "メモリの待ち: PSI 0.0% (緑)",
                "ディスク: 残り 50.0GB (緑)",
                "熱: 50℃・throttle なし (緑)",
            ],
        )

    def test_text_one_seat(self):
        code, out, _ = self.run_main([], metrics(psi_some_avg10=3.0))
        self.assertEqual(code, 1)
        self.assertEqual(out.splitlines()[0], "空き 1 席 (1 本 ≒ 0.5GB の見込み)")
        self.assertIn("メモリの待ち: PSI 3.0% (黄)", out.splitlines())

    def test_text_full(self):
        code, out, _ = self.run_main([], metrics(psi_some_avg10=12.0, disk_free_bytes=5 * GIB))
        self.assertEqual(code, 2)
        self.assertEqual(
            out.splitlines()[0], "満席: メモリの待ち PSI 12.0% (≥ 10%)、ディスク 残り 5.0GB (< 10GB)"
        )

    def test_text_heat_unavailable(self):
        _, out, _ = self.run_main([], metrics(temps_c=None, throttle_count=None))
        self.assertIn("熱: 取れない", out.splitlines())

    def test_json(self):
        code, out, _ = self.run_main(["--json"], metrics())
        self.assertEqual(code, 0)
        data = json.loads(out)
        self.assertEqual(set(data), {"seats", "per_agent_bytes", "level", "reasons", "metrics", "per_agent_sessions"})
        self.assertEqual(data["seats"], 4)
        self.assertEqual(data["per_agent_bytes"], GIB // 2)
        self.assertEqual(data["level"], "green")
        self.assertEqual(data["reasons"], [])
        self.assertEqual(data["metrics"][0], {"name": "空きメモリ", "value": "2.5GB", "level": "green"})

    def test_json_full(self):
        code, out, _ = self.run_main(["--json"], metrics(mem_available_bytes=int(0.8 * GIB)))
        self.assertEqual(code, 2)
        data = json.loads(out)
        self.assertEqual(data["seats"], 0)
        self.assertEqual(data["level"], "red")
        self.assertEqual(data["reasons"], ["空きメモリ 0.8GB (予備 0.5GB + 1 本 0.5GB に届かない)"])

    def test_wsl_without_psi_reads_pswpin_twice(self):
        no_psi = dict(psi_some_avg10=None, psi_full_avg10=None, temps_c=None, throttle_count=None, is_wsl=True)
        code, out, _ = self.run_main([], metrics(pswpin=0, **no_psi), metrics(pswpin=600, **no_psi))
        self.sleep.assert_called_once_with(0.5)
        self.assertEqual(code, 2)
        lines = out.splitlines()
        self.assertEqual(lines[0], "満席: メモリの待ち pswpin 1200/秒 (≥ 1000/秒)")
        self.assertIn("熱: 取れない", lines)
        self.assertEqual(lines[-1], "PSI なし。`wsl --update` で 6.x にすると精度が上がる")

    def test_json_without_psi_is_json_only(self):
        # PSI なしの注記はテキストのときだけ。--json の stdout は JSON 1 行だけ
        no_psi = dict(psi_some_avg10=None, psi_full_avg10=None, temps_c=None, throttle_count=None, is_wsl=True)
        code, out, _ = self.run_main(["--json"], metrics(pswpin=0, **no_psi), metrics(pswpin=0, **no_psi))
        self.assertEqual(code, 0)
        self.assertEqual(len(out.splitlines()), 1)
        self.assertEqual(json.loads(out)["metrics"][1]["value"], "pswpin 0/秒")

    def test_psi_does_not_wait(self):
        code, out, _ = self.run_main([], metrics())
        self.sleep.assert_not_called()
        self.assertNotIn("PSI なし", out)

    def test_throttle_increase_holds_red(self):
        self.assertEqual(self.run_main([], metrics(throttle_count=0))[0], 0)
        code, out, _ = self.run_main([], metrics(throttle_count=2))
        self.assertEqual(code, 2)
        self.assertTrue(out.startswith("満席: 熱 50℃・throttle あり"))
        # 続けて叩いても赤のまま
        self.assertEqual(self.run_main([], metrics(throttle_count=2))[0], 2)

    def test_writes_last_json(self):
        self.run_main([], metrics(throttle_count=3))
        with open(self.state_path) as f:
            self.assertEqual(json.load(f), {"throttle_count": 3, "throttled_at": None})

    def test_broken_last_json_is_ignored(self):
        os.makedirs(os.path.dirname(self.state_path))
        with open(self.state_path, "w") as f:
            f.write("{")
        code, _, err = self.run_main([], metrics(throttle_count=3))
        self.assertEqual(code, 0)
        self.assertEqual(err, "")

    def test_unwritable_last_json_is_ignored(self):
        blocker = os.path.join(self.tmp, "file")
        open(blocker, "w").close()
        with mock.patch("agentseats.cli.STATE_PATH", os.path.join(blocker, "last.json")):
            code, _, err = self.run_main([], metrics(disk_free_bytes=5 * GIB))
        self.assertEqual(code, 2)
        self.assertEqual(err, "")

    def test_cannot_measure_exits_3(self):
        code, out, err = self.run_main([], ValueError("MemAvailable not found in proc/meminfo"))
        self.assertEqual(code, 3)
        self.assertEqual(out, "")
        self.assertEqual(len(err.splitlines()), 1)
        self.assertIn("MemAvailable", err)

    def test_bad_argument_exits_3(self):
        err = io.StringIO()
        with contextlib.redirect_stderr(err), self.assertRaises(SystemExit) as cm:
            main(["--jsno"])
        self.assertEqual(cm.exception.code, 3)
        self.assertEqual(err.getvalue(), "agentseats: unrecognized arguments: --jsno\n")

    def test_version_exits_0(self):
        with contextlib.redirect_stdout(io.StringIO()), self.assertRaises(SystemExit) as cm:
            main(["--version"])
        self.assertEqual(cm.exception.code, 0)

    def test_ctrl_c_exits_130(self):
        for argv in ([], ["--json"]):
            with self.subTest(argv=argv):
                code, out, err = self.run_main(argv, KeyboardInterrupt())
                self.assertEqual(code, 130)
                self.assertEqual(out, "")
                self.assertEqual(err, "")

    def test_ctrl_c_in_subcommands_exits_130(self):
        for argv, target in ((["why"], "agentseats.cli.report"), (["ledger", "--json"], "agentseats.cli.entries")):
            with self.subTest(argv=argv), mock.patch(target, side_effect=KeyboardInterrupt):
                code, out, err = self.run_main(argv)
                self.assertEqual(code, 130)
                self.assertEqual((out, err), ("", ""))


class InterruptTest(unittest.TestCase):
    def test_sigint_has_no_traceback(self):
        # 本物の SIGINT を測っている途中で受けても、traceback を出さずに 130 で終わる
        script = (
            "import os, signal\n"
            "from unittest import mock\n"
            "from agentseats.cli import main\n"
            "with mock.patch('agentseats.cli.read_metrics', side_effect=lambda: os.kill(os.getpid(), signal.SIGINT)):\n"
            "    raise SystemExit(main([]))\n"
        )
        with tempfile.TemporaryDirectory() as tmp:
            env = dict(os.environ, PYTHONPATH=SRC, AGENTSEATS_STATE_DIR=tmp)
            proc = subprocess.run([sys.executable, "-c", script], env=env, capture_output=True, text=True, timeout=30)
        self.assertEqual(proc.returncode, 130)
        self.assertEqual(proc.stdout, "")
        self.assertNotIn("Traceback", proc.stderr)
        self.assertNotIn("KeyboardInterrupt", proc.stderr)


class HelpTest(unittest.TestCase):
    def help(self, argv):
        out = io.StringIO()
        with contextlib.redirect_stdout(out), self.assertRaises(SystemExit) as cm:
            main(argv + ["--help"])
        self.assertEqual(cm.exception.code, 0)
        return out.getvalue()

    def test_top_level_has_description_and_examples(self):
        out = self.help([])
        self.assertIn("\nこの Linux / WSL2 マシンに、コーディングエージェントをあと何本座らせられるかを出す\n", out)
        examples = out.split("\n例:\n")[1]
        for command in ("agentseats --json", "agentseats why", "agentseats ledger", "agentseats completion bash"):
            self.assertIn(f"  {command} ", examples)

    def test_subcommands_have_description_and_examples(self):
        for command in ("why", "ledger", "record", "completion"):
            with self.subTest(command=command):
                out = self.help([command])
                lines = out.splitlines()
                self.assertTrue(lines[0].startswith(f"usage: agentseats {command} "))
                # usage の次の段落が 1 行の説明
                self.assertEqual(lines[1], "")
                self.assertNotEqual(lines[2], "")
                self.assertEqual(lines[3], "")
                self.assertIn(f"agentseats {command}", out.split("\n例:\n")[1])

    def test_help_goes_to_stdout(self):
        err = io.StringIO()
        with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(err), self.assertRaises(SystemExit):
            main(["why", "--help"])
        self.assertEqual(err.getvalue(), "")


class CompletionTest(unittest.TestCase):
    def completion(self, shell):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = main(["completion", shell])
        self.assertEqual(code, 0)
        self.assertEqual(err.getvalue(), "")
        return out.getvalue()

    def test_lists_subcommands_and_options(self):
        for shell in ("bash", "zsh", "fish"):
            with self.subTest(shell=shell):
                script = self.completion(shell)
                for word in ("why", "ledger", "record", "completion", "json", "help", "version"):
                    self.assertIn(word, script)

    def test_unknown_shell_exits_3(self):
        with contextlib.redirect_stderr(io.StringIO()), self.assertRaises(SystemExit) as cm:
            main(["completion", "tcsh"])
        self.assertEqual(cm.exception.code, 3)

    @unittest.skipUnless(shutil.which("bash"), "needs bash")
    def test_bash_completes(self):
        # 補完を読み込み、COMP_WORDS (引数で渡す) の最後の語を補完した候補を出す
        complete_last = 'COMP_WORDS=("$@"); COMP_CWORD=$(($# - 1)); _agentseats; echo "${COMPREPLY[*]}"'
        script = self.completion("bash") + complete_last
        cases = (
            (["agentseats", ""], "-h --help --version --json record ledger why ignore completion"),
            (["agentseats", "w"], "why"),
            (["agentseats", "--json", "l"], "ledger"),
            (["agentseats", "ledger", "--"], "--help --json"),
            (["agentseats", "record", "--"], "--help"),
            (["agentseats", "completion", "f"], "fish"),
        )
        for words, expected in cases:
            with self.subTest(words=words):
                proc = subprocess.run(
                    ["bash", "-c", script, "bash", *words], capture_output=True, text=True, timeout=30
                )
                self.assertEqual(proc.stderr, "")
                self.assertEqual(proc.stdout.split(), expected.split())

    def test_zsh_and_fish_parse(self):
        for shell in ("zsh", "fish"):
            with self.subTest(shell=shell):
                if not shutil.which(shell):
                    self.skipTest(f"needs {shell}")
                proc = subprocess.run([shell, "-n"], input=self.completion(shell), capture_output=True, text=True,
                                      timeout=30)
                self.assertEqual((proc.returncode, proc.stderr), (0, ""))


class IgnoreCommandTest(unittest.TestCase):
    """ignore add / remove / list。設定ファイルは一時ディレクトリの XDG_CONFIG_HOME の下"""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        patcher = mock.patch.dict(os.environ, {"XDG_CONFIG_HOME": tmp.name})
        patcher.start()
        self.addCleanup(patcher.stop)
        self.path = os.path.join(tmp.name, "agentseats", "config.toml")
        # 実機の /proc に左右されないよう、いま当たるものは差し替える
        patcher = mock.patch("agentseats.cli.ignore_hits", return_value=[])
        self.hits = patcher.start()
        self.addCleanup(patcher.stop)

    def run_main(self, argv):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = main(argv)
        return code, out.getvalue(), err.getvalue()

    def read(self):
        with open(self.path) as f:
            return f.read()

    def test_add_twice_keeps_one(self):
        os.makedirs(os.path.dirname(self.path))
        with open(self.path, "w") as f:
            f.write("# 手で書いた設定\n[why]\n# 候補に出さないもの\nignore = []\n\n[other]\nkey = \"value\"\n")
        self.assertEqual(self.run_main(["ignore", "add", "zenn preview"]), (
            0, f"追加した: zenn preview ({self.path})\nいま当たるものはない\n", "",
        ))
        self.assertEqual(self.run_main(["ignore", "add", "zenn preview"]), (
            0, "もう入っている: zenn preview\nいま当たるものはない\n", "",
        ))
        self.assertEqual(
            self.read(), "# 手で書いた設定\n[why]\n# 候補に出さないもの\nignore = [\"zenn preview\"]\n\n[other]\nkey = \"value\"\n"
        )
        self.hits.assert_called_with("zenn preview")

    def test_add_creates_file(self):
        self.assertFalse(os.path.exists(os.path.dirname(self.path)))
        code, _, _ = self.run_main(["ignore", "add", "zenn preview"])
        self.assertEqual(code, 0)
        self.assertIn('ignore = ["zenn preview"]\n', self.read())

    def test_remove_and_list(self):
        self.assertEqual(self.run_main(["ignore", "list"]), (0, "why.ignore は空 (agentseats ignore add で足す)\n", ""))
        self.run_main(["ignore", "add", "zenn preview"])
        self.run_main(["ignore", "add", "probe_server.py"])
        self.assertEqual(self.run_main(["ignore", "list"]), (0, "zenn preview\nprobe_server.py\n", ""))
        self.assertEqual(self.run_main(["ignore", "remove", "zenn preview"]), (0, "消した: zenn preview\n", ""))
        self.assertEqual(self.run_main(["ignore", "list"]), (0, "probe_server.py\n", ""))
        self.assertEqual(self.run_main(["ignore", "remove", "zenn preview"]), (0, "入っていない: zenn preview\n", ""))

    def test_hits_line(self):
        cases = (
            ([("zenn preview", 13)], "いま当たるもの 1 本: zenn preview (pid 13)"),
            (
                [(f"cmd{i}", i) for i in range(1, 8)],
                "いま当たるもの 7 本: cmd1 (pid 1)、cmd2 (pid 2)、cmd3 (pid 3)、cmd4 (pid 4)、cmd5 (pid 5) ほか 2 本",
            ),
        )
        for hits, line in cases:
            with self.subTest(line=line):
                self.hits.return_value = hits
                _, out, _ = self.run_main(["ignore", "add", "zenn preview"])
                self.assertEqual(out.splitlines()[-1], line)

    def test_hits_failure_still_exits_0(self):
        self.hits.side_effect = OSError("no proc")
        code, out, err = self.run_main(["ignore", "add", "zenn preview"])
        self.assertEqual(code, 0)
        self.assertTrue(out.startswith("追加した: zenn preview"))
        self.assertEqual(len(err.splitlines()), 1)

    def test_empty_word_exits_3(self):
        for word in ("", "  ", "　"):
            with self.subTest(word=word):
                self.assertEqual(self.run_main(["ignore", "add", word]), (3, "", "agentseats: 空の語は登録できない\n"))
        self.assertFalse(os.path.exists(self.path))

    def test_unreadable_file_exits_3_without_writing(self):
        os.makedirs(os.path.dirname(self.path))
        text = '[why]\nignore = "zenn preview"\n'
        with open(self.path, "w") as f:
            f.write(text)
        for argv in (["ignore", "add", "x"], ["ignore", "remove", "zenn preview"], ["ignore", "list"]):
            with self.subTest(argv=argv):
                code, out, err = self.run_main(argv)
                self.assertEqual((code, out), (3, ""))
                self.assertEqual(err, f"agentseats: {self.path} の why.ignore が文字列の配列でない\n")
        self.assertEqual(self.read(), text)

    def test_missing_action_exits_3(self):
        with contextlib.redirect_stderr(io.StringIO()), self.assertRaises(SystemExit) as cm:
            main(["ignore"])
        self.assertEqual(cm.exception.code, 3)

    def test_help_has_description_and_examples(self):
        out = io.StringIO()
        with contextlib.redirect_stdout(out), self.assertRaises(SystemExit):
            main(["ignore", "--help"])
        lines = out.getvalue().splitlines()
        self.assertTrue(lines[0].startswith("usage: agentseats ignore "))
        self.assertEqual(lines[2], "why の候補から外すもの (config.toml の why.ignore) を足す・消す・見る")
        examples = out.getvalue().split("\n例:\n")[1]
        for command in ("agentseats ignore add ", "agentseats ignore remove ", "agentseats ignore list "):
            self.assertIn(command, examples)

    @unittest.skipUnless(shutil.which("bash"), "needs bash")
    def test_bash_completes_ignore(self):
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            main(["completion", "bash"])
        script = out.getvalue() + 'COMP_WORDS=("$@"); COMP_CWORD=$(($# - 1)); _agentseats; echo "${COMPREPLY[*]}"'
        for words, expected in ((["agentseats", "ig"], "ignore"), (["agentseats", "ignore", ""], "-h --help add remove list")):
            with self.subTest(words=words):
                proc = subprocess.run(["bash", "-c", script, "bash", *words], capture_output=True, text=True, timeout=30)
                self.assertEqual(proc.stdout.split(), expected.split())


class ManPageTest(unittest.TestCase):
    def test_man_page_lists_commands(self):
        with open(MAN_PAGE) as f:
            page = f.read()
        self.assertIn("\n.TH AGENTSEATS 1 ", page)
        for word in ("why", "ledger", "record", "completion", "\\-\\-json", "AGENTSEATS_STATE_DIR", "XDG_STATE_HOME"):
            self.assertIn(word, page)

    def test_man_page_has_config_file(self):
        with open(MAN_PAGE) as f:
            page = f.read()
        for word in ("\n.SH CONFIGURATION FILE\n", "config.toml", "why.ignore", "ignore add", "ignore list", "XDG_CONFIG_HOME"):
            self.assertIn(word, page)

    @unittest.skipUnless(shutil.which("groff"), "needs groff")
    def test_man_page_renders_without_warnings(self):
        proc = subprocess.run(
            # -k は UTF-8 の日本語 (出力の語) を preconv で読ませる。man も同じことをする
            ["groff", "-k", "-man", "-Tutf8", "-ww", "-z", MAN_PAGE], capture_output=True, text=True, timeout=30
        )
        self.assertEqual((proc.returncode, proc.stderr), (0, ""))


if __name__ == "__main__":
    unittest.main()
