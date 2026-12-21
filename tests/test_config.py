import contextlib
import io
import os
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

from agentseats import config
from agentseats.config import ConfigError, add_ignore, config_path, ignore_words, load_ignore, remove_ignore

HERE = os.path.dirname(os.path.abspath(__file__))
SRC = os.path.join(os.path.dirname(HERE), "src")


class ConfigCases:
    """config.toml の読み書き。tomllib (3.11 以上) と 3.10 用の読み取り (_loads) の両方で、同じ結果になること。
    どちらで読むかは、これを継いだクラスの use_reader が決める"""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = tmp.name
        patcher = mock.patch.dict(os.environ, {"XDG_CONFIG_HOME": os.path.join(tmp.name, "config")})
        patcher.start()
        self.addCleanup(patcher.stop)
        self.path = os.path.join(tmp.name, "config", "agentseats", "config.toml")
        self.use_reader()

    def write(self, text):
        os.makedirs(os.path.dirname(self.path), exist_ok=True)
        with open(self.path, "w", encoding="utf-8", newline="") as f:
            f.write(text)

    def read(self):
        with open(self.path, encoding="utf-8", newline="") as f:
            return f.read()

    def call(self, func, *args):
        """(戻り値, stderr の行)"""
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            result = func(*args)
        return result, err.getvalue().splitlines()

    def test_path_follows_xdg_config_home(self):
        self.assertEqual(config_path(), self.path)

    def test_missing_file_is_empty_without_warning(self):
        self.assertEqual(self.call(load_ignore), ([], []))
        self.assertFalse(os.path.exists(os.path.dirname(self.path)))

    def test_reads_ignore(self):
        self.write(
            "# agentseats\n"
            "[why]\n"
            "# 候補に出さないもの\n"
            'ignore = ["zenn preview", \'probe_server.py\']  # 行末\n'
        )
        self.assertEqual(self.call(load_ignore), (["zenn preview", "probe_server.py"], []))

    def test_reads_multiline_array_with_comments_and_trailing_comma(self):
        self.write(
            "[why]\n"
            "ignore = [\n"
            '  "zenn preview",  # 本の原稿\n'
            "  # 間のコメント\n"
            '  "probe_server.py",\n'
            "]\n"
        )
        self.assertEqual(self.call(load_ignore), (["zenn preview", "probe_server.py"], []))

    def test_reads_crlf_and_other_tables(self):
        self.write('[other]\r\nkey = "value"\r\n\r\n[why]\r\nignore = ["a"]\r\n')
        self.assertEqual(self.call(load_ignore), (["a"], []))

    def test_without_why_or_ignore_is_empty(self):
        for text in ('[other]\nkey = "value"\n', "[why]\n", "# comment only\n", ""):
            with self.subTest(text=text):
                self.write(text)
                self.assertEqual(self.call(load_ignore), ([], []))

    def test_broken_toml_warns_once_and_ignores_nothing(self):
        for text in (
            '[why]\nignore = ["zenn preview"\n',
            '[why\nignore = ["zenn preview"]\n',
            '[why]\nignore = ["zenn preview"] x\n',
            '[why]\nignore = ["a"]\nignore = ["b"]\n',
            "[why]\nignore = \n",
        ):
            with self.subTest(text=text):
                self.write(text)
                words, err = self.call(load_ignore)
                self.assertEqual(words, [])
                self.assertEqual(len(err), 1)
                self.assertTrue(err[0].startswith(f"agentseats: {self.path} を読めない ("), err[0])
                self.assertTrue(err[0].endswith("。除外なしで続ける"))

    def test_wrong_type_warns_once_and_ignores_nothing(self):
        for text, what in (
            ('[why]\nignore = "zenn preview"\n', "why.ignore が文字列の配列でない"),
            ('[why]\nignore = [["zenn preview"]]\n', "why.ignore が文字列の配列でない"),
            ('why = "zenn preview"\n', "why が表でない"),
        ):
            with self.subTest(text=text):
                self.write(text)
                self.assertEqual(self.call(load_ignore), ([], [f"agentseats: {self.path} の {what}。除外なしで続ける"]))

    def test_unreadable_file_warns_once(self):
        os.makedirs(self.path)
        words, err = self.call(load_ignore)
        self.assertEqual(words, [])
        self.assertEqual(len(err), 1)
        self.assertIn("除外なしで続ける", err[0])

    def test_words_are_normalized_and_empty_ones_dropped(self):
        # 全角の英数字・空白は半角にそろえ、前後の空白を除く。空・空白だけの要素は捨てて 1 行警告し、ほかは効かせる
        self.write('[why]\nignore = ["ｚｅｎｎ　preview ", "", "  ", " probe_server.py", "Zenn Preview"]\n')
        self.assertEqual(self.call(load_ignore), (
            ["zenn preview", "probe_server.py", "Zenn Preview"],
            [f"agentseats: {self.path} の why.ignore の空の要素を捨てた"],
        ))

    def test_escapes(self):
        self.write('[why]\nignore = ["a\\"b", "c\\\\d", "\\u3042", \'e\\f\']\n')
        self.assertEqual(self.call(load_ignore), (['a"b', "c\\d", "あ", "e\\f"], []))

    def test_add_creates_file_and_directory(self):
        self.assertEqual(add_ignore("zenn preview"), ("zenn preview", True))
        self.assertEqual(self.read(), (
            "[why]\n"
            "# 候補に出さないもの。コマンドの型 (台帳と同じ正規化) か、cmdline の部分一致\n"
            'ignore = ["zenn preview"]\n'
        ))
        self.assertEqual(ignore_words(), ["zenn preview"])

    def test_add_twice_keeps_one_and_other_lines(self):
        text = (
            "# agentseats の設定\n"
            "[why]\n"
            "# 候補に出さないもの\n"
            'ignore = ["probe_server.py"]  # 行末のコメント\n'
            "\n"
            "[other]\n"
            'key = "value"  # 残る\n'
        )
        self.write(text)
        self.assertEqual(add_ignore("zenn preview"), ("zenn preview", True))
        self.assertEqual(add_ignore("zenn preview"), ("zenn preview", False))
        self.assertEqual(self.read(), text.replace(
            'ignore = ["probe_server.py"]', 'ignore = ["probe_server.py", "zenn preview"]'
        ))
        self.assertEqual(ignore_words(), ["probe_server.py", "zenn preview"])

    def test_add_rewrites_multiline_array_in_one_line(self):
        # 配列の中の行末コメントは消える (README に書いてある)
        self.write(
            "[why]\n"
            "  ignore = [\n"
            '    "zenn preview",  # 本の原稿\n'
            "    # 間のコメント\n"
            "  ]  # 閉じ括弧の後は残る\n"
            "# 後ろの行\n"
        )
        add_ignore("probe_server.py")
        self.assertEqual(self.read(), (
            "[why]\n"
            '  ignore = ["zenn preview", "probe_server.py"]  # 閉じ括弧の後は残る\n'
            "# 後ろの行\n"
        ))

    def test_add_puts_ignore_under_existing_why(self):
        self.write("[why]  # 見出し\n# 中身はまだ\n\n[other]\n")
        add_ignore("zenn preview")
        self.assertEqual(self.read(), '[why]  # 見出し\nignore = ["zenn preview"]\n# 中身はまだ\n\n[other]\n')
        self.write("# no newline at end\n[why]")
        add_ignore("zenn preview")
        self.assertEqual(self.read(), '# no newline at end\n[why]\nignore = ["zenn preview"]\n')

    def test_add_appends_why_table(self):
        self.write('# 設定\n[other]\nkey = "value"')
        add_ignore("zenn preview")
        self.assertEqual(self.read(), (
            '# 設定\n[other]\nkey = "value"\n\n'
            "[why]\n"
            "# 候補に出さないもの。コマンドの型 (台帳と同じ正規化) か、cmdline の部分一致\n"
            'ignore = ["zenn preview"]\n'
        ))
        self.assertEqual(ignore_words(), ["zenn preview"])

    def test_add_normalizes_word(self):
        self.assertEqual(add_ignore(" ｚｅｎｎ　preview "), ("zenn preview", True))
        self.assertEqual(add_ignore("zenn preview"), ("zenn preview", False))
        self.assertEqual(ignore_words(), ["zenn preview"])

    def test_add_quotes_word(self):
        add_ignore('say "hi" \\ there')
        self.assertIn('ignore = ["say \\"hi\\" \\\\ there"]', self.read())
        self.assertEqual(ignore_words(), ['say "hi" \\ there'])

    def test_empty_word_is_refused(self):
        for word in ("", "   ", "　"):
            with self.subTest(word=word), self.assertRaises(ConfigError) as cm:
                add_ignore(word)
            self.assertEqual(str(cm.exception), "空の語は登録できない")
        self.assertFalse(os.path.exists(self.path))

    def test_add_does_not_touch_unreadable_file(self):
        for text in ('[why]\nignore = ["zenn preview"\n', '[why]\nignore = "zenn preview"\n', 'why = "x"\n'):
            with self.subTest(text=text):
                self.write(text)
                for func in (add_ignore, remove_ignore):
                    with self.assertRaises(ConfigError):
                        func("zenn preview")
                self.assertEqual(self.read(), text)

    def test_remove(self):
        self.write('[why]\nignore = ["zenn preview", "probe_server.py"]  # c\n')
        self.assertEqual(remove_ignore("zenn preview"), ("zenn preview", True))
        self.assertEqual(ignore_words(), ["probe_server.py"])
        self.assertEqual(remove_ignore("zenn preview"), ("zenn preview", False))
        self.assertEqual(remove_ignore("probe_server.py"), ("probe_server.py", True))
        self.assertEqual(self.read(), "[why]\nignore = []  # c\n")
        self.assertEqual(ignore_words(), [])

    def test_remove_without_file_does_not_create_it(self):
        self.assertEqual(remove_ignore("zenn preview"), ("zenn preview", False))
        self.assertFalse(os.path.exists(self.path))

    def test_add_follows_symlink(self):
        # dotfiles で管理しているリンクは残し、リンク先を書き換える
        target = os.path.join(self.tmp, "dotfiles", "agentseats.toml")
        os.makedirs(os.path.dirname(target))
        with open(target, "w") as f:
            f.write("[why]\nignore = []\n")
        os.makedirs(os.path.dirname(self.path))
        os.symlink(target, self.path)
        add_ignore("zenn preview")
        self.assertTrue(os.path.islink(self.path))
        with open(target) as f:
            self.assertEqual(f.read(), '[why]\nignore = ["zenn preview"]\n')


@unittest.skipIf(config.tomllib is None, "needs tomllib (Python 3.11+)")
class TomllibTest(ConfigCases, unittest.TestCase):
    def use_reader(self):
        self.assertIsNotNone(config.tomllib)


class Python310Test(ConfigCases, unittest.TestCase):
    """tomllib を隠して、3.10 用の読み取りで読む"""

    def use_reader(self):
        patcher = mock.patch.object(config, "tomllib", None)
        patcher.start()
        self.addCleanup(patcher.stop)


class WithoutTomllibTest(unittest.TestCase):
    def run_cli(self, argv, hide_tomllib):
        # import の前に tomllib を隠す (3.10 と同じく ImportError になる)
        hide = "sys.modules['tomllib'] = None\n" if hide_tomllib else ""
        script = (
            f"import sys\n{hide}"
            "from agentseats import config\n"
            "from agentseats.cli import main\n"
            "print('tomllib' if config.tomllib else '3.10')\n"
            f"raise SystemExit(main({argv!r}))\n"
        )
        env = dict(os.environ, PYTHONPATH=SRC, XDG_CONFIG_HOME=self.tmp)
        return subprocess.run([sys.executable, "-c", script], env=env, capture_output=True, text=True, timeout=30)

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = tmp.name
        os.makedirs(os.path.join(self.tmp, "agentseats"))
        with open(os.path.join(self.tmp, "agentseats", "config.toml"), "w") as f:
            f.write('[why]\nignore = [\n  "ｚｅｎｎ preview",  # 本の原稿\n  "probe_server.py",\n]\n')

    def test_same_result_without_tomllib(self):
        hidden = self.run_cli(["ignore", "list"], hide_tomllib=True)
        self.assertEqual((hidden.returncode, hidden.stderr), (0, ""))
        self.assertEqual(hidden.stdout, "3.10\nzenn preview\nprobe_server.py\n")
        shown = self.run_cli(["ignore", "list"], hide_tomllib=False)
        self.assertEqual(shown.returncode, 0)
        self.assertEqual(shown.stdout.splitlines()[1:], hidden.stdout.splitlines()[1:])


if __name__ == "__main__":
    unittest.main()
