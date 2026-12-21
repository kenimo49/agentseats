import os
import types
import unittest
from unittest import mock

from agentseats.metrics import read_metrics, swap_rate

FIXTURES = os.path.join(os.path.dirname(os.path.abspath(__file__)), "fixtures")
GIB = 1024 ** 3


def fake_statvfs(free_by_path):
    def statvfs(path):
        if path not in free_by_path:
            raise FileNotFoundError(path)
        return types.SimpleNamespace(f_bavail=free_by_path[path] // 4096, f_frsize=4096)

    return statvfs


def read_fixture(name, free_by_path, **kwargs):
    with mock.patch("os.statvfs", fake_statvfs(free_by_path)):
        return read_metrics(root=os.path.join(FIXTURES, name), **kwargs)


class LinuxMetricsTest(unittest.TestCase):
    def setUp(self):
        self.m = read_fixture("linux", {".": 50 * GIB, "/mnt/c": 5 * GIB})

    def test_mem_available(self):
        self.assertEqual(self.m.mem_available_bytes, 2147483648)

    def test_psi(self):
        self.assertEqual(self.m.psi_some_avg10, 1.5)
        self.assertEqual(self.m.psi_full_avg10, 0.4)

    def test_vmstat(self):
        self.assertEqual(self.m.pswpin, 1000)
        self.assertEqual(self.m.pswpout, 2000)

    def test_thermal(self):
        self.assertEqual(self.m.temps_c, 85.0)
        self.assertEqual(self.m.throttle_count, 3)

    def test_not_wsl(self):
        self.assertFalse(self.m.is_wsl)

    def test_disk_ignores_mnt_c(self):
        self.assertEqual(self.m.disk_free_bytes, 50 * GIB)

    def test_disk_takes_smallest_of_paths(self):
        m = read_fixture("linux", {"/a": 30 * GIB, "/b": 12 * GIB}, paths=["/a", "/b"])
        self.assertEqual(m.disk_free_bytes, 12 * GIB)


class WslMetricsTest(unittest.TestCase):
    def setUp(self):
        self.m = read_fixture("wsl", {".": 50 * GIB, "/mnt/c": 5 * GIB})

    def test_mem_available(self):
        self.assertEqual(self.m.mem_available_bytes, 4294967296)

    def test_no_psi(self):
        self.assertIsNone(self.m.psi_some_avg10)
        self.assertIsNone(self.m.psi_full_avg10)

    def test_vmstat(self):
        self.assertEqual(self.m.pswpin, 500)
        self.assertEqual(self.m.pswpout, 600)

    def test_no_thermal(self):
        self.assertIsNone(self.m.temps_c)
        self.assertIsNone(self.m.throttle_count)

    def test_is_wsl(self):
        self.assertTrue(self.m.is_wsl)

    def test_disk_takes_smaller_of_cwd_and_mnt_c(self):
        self.assertEqual(self.m.disk_free_bytes, 5 * GIB)

    def test_disk_without_mnt_c(self):
        m = read_fixture("wsl", {".": 50 * GIB})
        self.assertEqual(m.disk_free_bytes, 50 * GIB)


class SwapRateTest(unittest.TestCase):
    def test_per_second(self):
        self.assertEqual(swap_rate(1000, 3000, 2), 1000.0)

    def test_no_change(self):
        self.assertEqual(swap_rate(500, 500, 10), 0.0)


if __name__ == "__main__":
    unittest.main()
