import contextlib
import io
import json
import os
import tempfile
import unittest
from unittest import mock

from agentseats.cli import main
from agentseats.ledger import ledger_path
from agentseats.metrics import Metrics
from agentseats.paths import cache_dir, state_dir
from agentseats.sessions import read_procs

HERE = os.path.dirname(os.path.abspath(__file__))
FIXTURE = os.path.join(HERE, "fixtures", "procs")
GIB = 1024 ** 3


class PathsTest(unittest.TestCase):
    def setUp(self):
        # ~ を一時ディレクトリにし、置き場を変える環境変数を外す (patch.dict が終わりに元へ戻す)
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.home = tmp.name
        patcher = mock.patch.dict(os.environ, {"HOME": self.home})
        patcher.start()
        self.addCleanup(patcher.stop)
        for name in ("AGENTSEATS_STATE_DIR", "XDG_STATE_HOME", "XDG_CACHE_HOME"):
            os.environ.pop(name, None)

    def test_defaults(self):
        self.assertEqual(ledger_path(), os.path.join(self.home, ".local", "state", "agentseats", "ledger.sqlite"))
        self.assertEqual(cache_dir(), os.path.join(self.home, ".cache", "agentseats"))

    def test_absolute_xdg_is_used(self):
        os.environ["XDG_STATE_HOME"] = "/xdg/state"
        os.environ["XDG_CACHE_HOME"] = "/xdg/cache"
        self.assertEqual(ledger_path(), "/xdg/state/agentseats/ledger.sqlite")
        self.assertEqual(cache_dir(), "/xdg/cache/agentseats")

    def test_relative_xdg_is_ignored(self):
        for value in ("xdg/state", "./state", "~/state", ""):
            with self.subTest(value=value):
                os.environ["XDG_STATE_HOME"] = value
                os.environ["XDG_CACHE_HOME"] = value
                self.assertEqual(state_dir(), os.path.join(self.home, ".local", "state", "agentseats"))
                self.assertEqual(cache_dir(), os.path.join(self.home, ".cache", "agentseats"))

    def test_agentseats_state_dir_wins(self):
        os.environ["XDG_STATE_HOME"] = "/xdg/state"
        os.environ["AGENTSEATS_STATE_DIR"] = "/custom"
        self.assertEqual(ledger_path(), "/custom/ledger.sqlite")

    def test_record_and_ledger_use_xdg_state_home(self):
        xdg = os.path.join(self.home, "xdg-state")
        os.environ["XDG_STATE_HOME"] = xdg
        m = Metrics(
            mem_available_bytes=int(2.5 * GIB),
            psi_some_avg10=0.0,
            psi_full_avg10=0.0,
            pswpin=0,
            pswpout=0,
            disk_free_bytes=50 * GIB,
            temps_c=None,
            throttle_count=None,
            is_wsl=False,
        )
        procs = read_procs(root=FIXTURE)
        # 2 回目は astro dev (120) が消えたことにして、1 行確定させる
        later = [p for p in procs if p.pid != 120]
        with (
            mock.patch("agentseats.ledger.read_procs", side_effect=[procs, later]),
            mock.patch("agentseats.ledger.read_metrics", return_value=m),
        ):
            self.assertEqual(main(["record"]), 0)
            self.assertEqual(main(["record"]), 0)
        self.assertTrue(os.path.exists(os.path.join(xdg, "agentseats", "ledger.sqlite")))
        self.assertFalse(os.path.exists(os.path.join(self.home, ".local")))
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            self.assertEqual(main(["ledger", "--json"]), 0)
        self.assertEqual([row["command"] for row in json.loads(out.getvalue())], ["astro dev"])


if __name__ == "__main__":
    unittest.main()
