import unittest

from agentseats.judge import (
    GREEN,
    RED,
    THROTTLE_HOLD_SECONDS,
    YELLOW,
    check_throttle,
    exit_code,
    judge,
)
from agentseats.metrics import Metrics

GIB = 1024 ** 3
HALF_GIB = GIB // 2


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


def indicator(verdict, name):
    return next(i for i in verdict.metrics if i.name == name)


class SeatsTest(unittest.TestCase):
    def test_all_green(self):
        v = judge(metrics(), per_agent_bytes=HALF_GIB)
        self.assertEqual(v.seats, 4)
        self.assertEqual(exit_code(v.seats), 0)
        self.assertEqual(v.level, GREEN)
        self.assertEqual(v.reasons, [])

    def test_per_agent_defaults_to_half_gb(self):
        v = judge(metrics())
        self.assertEqual(v.per_agent_bytes, HALF_GIB)
        self.assertEqual(v.seats, 4)

    def test_per_agent_from_argument(self):
        v = judge(metrics(), per_agent_bytes=GIB)
        self.assertEqual(v.seats, 2)
        self.assertEqual(v.per_agent_bytes, GIB)

    def test_floor(self):
        v = judge(metrics(mem_available_bytes=int(2.2 * GIB)))
        self.assertEqual(v.seats, 3)

    def test_short_memory_is_full(self):
        v = judge(metrics(mem_available_bytes=int(0.8 * GIB)))
        self.assertEqual(v.seats, 0)
        self.assertEqual(exit_code(v.seats), 2)
        self.assertEqual(v.level, RED)
        self.assertEqual(v.reasons, ["空きメモリ 0.8GB (予備 0.5GB + 1 本 0.5GB に届かない)"])

    def test_never_negative(self):
        v = judge(metrics(mem_available_bytes=int(0.2 * GIB)))
        self.assertEqual(v.seats, 0)


class MemoryWaitTest(unittest.TestCase):
    def test_psi_red_is_full(self):
        v = judge(metrics(psi_some_avg10=12.0))
        self.assertEqual(v.seats, 0)
        self.assertEqual(exit_code(v.seats), 2)
        self.assertEqual(v.level, RED)
        self.assertEqual(v.reasons, ["メモリの待ち PSI 12.0% (≥ 10%)"])

    def test_psi_yellow_caps_at_one(self):
        v = judge(metrics(psi_some_avg10=3.0, mem_available_bytes=4 * GIB))
        self.assertEqual(v.seats, 1)
        self.assertEqual(exit_code(v.seats), 1)
        self.assertEqual(v.level, YELLOW)
        self.assertEqual(v.reasons, [])

    def test_psi_thresholds(self):
        for psi, level in ((1.9, GREEN), (2.0, YELLOW), (9.9, YELLOW), (10.0, RED)):
            with self.subTest(psi=psi):
                self.assertEqual(indicator(judge(metrics(psi_some_avg10=psi)), "メモリの待ち").level, level)

    def test_swapin_when_no_psi(self):
        for rate, level in ((50, GREEN), (200, YELLOW), (999, YELLOW), (1000, RED)):
            with self.subTest(rate=rate):
                v = judge(metrics(psi_some_avg10=None, psi_full_avg10=None), swapin_per_sec=rate)
                self.assertEqual(indicator(v, "メモリの待ち").level, level)

    def test_swapin_red_is_full(self):
        v = judge(metrics(psi_some_avg10=None, psi_full_avg10=None), swapin_per_sec=1200)
        self.assertEqual(v.seats, 0)
        self.assertEqual(v.reasons, ["メモリの待ち pswpin 1200/秒 (≥ 1000/秒)"])

    def test_swapin_ignored_when_psi(self):
        v = judge(metrics(psi_some_avg10=0.0), swapin_per_sec=5000)
        self.assertEqual(v.level, GREEN)
        self.assertEqual(indicator(v, "メモリの待ち").value, "PSI 0.0%")


class DiskTest(unittest.TestCase):
    def test_red_is_full(self):
        v = judge(metrics(disk_free_bytes=5 * GIB))
        self.assertEqual(v.seats, 0)
        self.assertEqual(exit_code(v.seats), 2)
        self.assertEqual(v.reasons, ["ディスク 残り 5.0GB (< 10GB)"])

    def test_yellow_caps_at_one(self):
        v = judge(metrics(disk_free_bytes=15 * GIB))
        self.assertEqual(v.seats, 1)
        self.assertEqual(v.level, YELLOW)

    def test_thresholds(self):
        for free_gb, level in ((20, GREEN), (19, YELLOW), (10, YELLOW), (9, RED)):
            with self.subTest(free_gb=free_gb):
                v = judge(metrics(disk_free_bytes=free_gb * GIB))
                self.assertEqual(indicator(v, "ディスク").level, level)


class HeatTest(unittest.TestCase):
    def test_unavailable_does_not_affect(self):
        v = judge(metrics(temps_c=None, throttle_count=None), throttled=True)
        self.assertEqual(v.seats, 4)
        self.assertEqual(v.level, GREEN)
        heat = indicator(v, "熱")
        self.assertEqual(heat.value, "取れない")
        self.assertIsNone(heat.level)

    def test_throttled_is_full(self):
        v = judge(metrics(), throttled=True)
        self.assertEqual(v.seats, 0)
        self.assertEqual(v.reasons, ["熱 50℃・throttle あり (直近 5 分)"])

    def test_hot_is_yellow(self):
        v = judge(metrics(temps_c=85.0))
        self.assertEqual(v.seats, 1)
        self.assertEqual(indicator(v, "熱").level, YELLOW)

    def test_temp_only(self):
        v = judge(metrics(temps_c=90.0, throttle_count=None))
        self.assertEqual(indicator(v, "熱").value, "90℃")
        self.assertEqual(indicator(v, "熱").level, YELLOW)

    def test_throttle_only(self):
        v = judge(metrics(temps_c=None), throttled=True)
        self.assertEqual(indicator(v, "熱").value, "throttle あり")
        self.assertEqual(v.level, RED)


class ReasonsTest(unittest.TestCase):
    def test_every_red_is_a_reason(self):
        v = judge(metrics(psi_some_avg10=12.0, disk_free_bytes=5 * GIB, temps_c=90.0))
        self.assertEqual(len(v.reasons), 2)
        self.assertTrue(v.reasons[0].startswith("メモリの待ち"))
        self.assertTrue(v.reasons[1].startswith("ディスク"))


class ExitCodeTest(unittest.TestCase):
    def test_codes(self):
        for seats, code in ((5, 0), (2, 0), (1, 1), (0, 2)):
            with self.subTest(seats=seats):
                self.assertEqual(exit_code(seats), code)


class CheckThrottleTest(unittest.TestCase):
    NOW = 1_000_000.0

    def test_first_run_sets_baseline(self):
        throttled, last = check_throttle({}, 3, self.NOW)
        self.assertFalse(throttled)
        self.assertEqual(last, {"throttle_count": 3, "throttled_at": None})

    def test_increase_is_red(self):
        throttled, last = check_throttle({"throttle_count": 3, "throttled_at": None}, 4, self.NOW)
        self.assertTrue(throttled)
        self.assertEqual(last, {"throttle_count": 4, "throttled_at": self.NOW})

    def test_red_holds_for_five_minutes(self):
        last = {"throttle_count": 4, "throttled_at": self.NOW}
        throttled, _ = check_throttle(last, 4, self.NOW + THROTTLE_HOLD_SECONDS - 1)
        self.assertTrue(throttled)
        throttled, kept = check_throttle(last, 4, self.NOW + THROTTLE_HOLD_SECONDS)
        self.assertFalse(throttled)
        self.assertEqual(kept, last)

    def test_old_baseline_still_counts(self):
        throttled, _ = check_throttle({"throttle_count": 3, "throttled_at": None}, 4, self.NOW + 3 * 86400)
        self.assertTrue(throttled)

    def test_counter_decrease_resets_baseline(self):
        throttled, last = check_throttle({"throttle_count": 10, "throttled_at": None}, 0, self.NOW)
        self.assertFalse(throttled)
        self.assertEqual(last, {"throttle_count": 0, "throttled_at": None})

    def test_unavailable_keeps_last(self):
        last = {"throttle_count": 3, "throttled_at": None}
        self.assertEqual(check_throttle(last, None, self.NOW), (False, last))

    def test_broken_values_mean_no_baseline(self):
        throttled, last = check_throttle({"throttle_count": "3", "throttled_at": "x"}, 5, self.NOW)
        self.assertFalse(throttled)
        self.assertEqual(last, {"throttle_count": 5, "throttled_at": None})


if __name__ == "__main__":
    unittest.main()
