import contextlib
import io
import os
import tempfile
import unittest
from unittest import mock

from agentseats.cli import main
from agentseats.metrics import Metrics

GIB = 1024 ** 3


class SmokeTest(unittest.TestCase):
    def setUp(self):
        # 実機の台帳に貯まった中央値で席の数が変わらないよう、空の置き場にする
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        patcher = mock.patch.dict(os.environ, {"AGENTSEATS_STATE_DIR": tmp.name})
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_main_runs(self):
        # 実機の /proc・~/.cache・待ち時間に左右されないよう、指標と last.json の置き場を差し替える
        cases = ((1.5, 0), (1.0, 1), (0.8, 2))  # MemAvailable (GB) → 終了コード (2 席・1 席・満席)
        with tempfile.TemporaryDirectory() as tmp:
            for mem_gb, code in cases:
                m = Metrics(
                    mem_available_bytes=int(mem_gb * GIB),
                    psi_some_avg10=0.0,
                    psi_full_avg10=0.0,
                    pswpin=0,
                    pswpout=0,
                    disk_free_bytes=50 * GIB,
                    temps_c=None,
                    throttle_count=None,
                    is_wsl=False,
                )
                with (
                    self.subTest(mem_gb=mem_gb),
                    mock.patch("agentseats.cli.read_metrics", return_value=m),
                    mock.patch("agentseats.cli.STATE_PATH", os.path.join(tmp, "last.json")),
                    contextlib.redirect_stdout(io.StringIO()),
                ):
                    self.assertEqual(main([]), code)


if __name__ == "__main__":
    unittest.main()
