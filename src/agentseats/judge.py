import dataclasses

GIB = 1024 ** 3
MIB = 1024 ** 2

# 席の数
RESERVE_BYTES = GIB // 2  # 予備
DEFAULT_PER_AGENT_BYTES = GIB // 2  # 1 本の見込み (台帳から渡されないとき)

# 指標ごとの閾値 (黄 / 赤)
PSI_YELLOW = 2.0  # /proc/pressure/memory some avg10 (%)。以上で
PSI_RED = 10.0
SWAPIN_YELLOW = 200  # PSI が無いときの pswpin (1 秒あたり)。以上で
SWAPIN_RED = 1000
DISK_YELLOW_BYTES = 20 * GIB  # 空きがこれ未満で
DISK_RED_BYTES = 10 * GIB
TEMP_YELLOW_C = 85.0  # 以上で
THROTTLE_HOLD_SECONDS = 5 * 60  # throttle の増分を見つけてから赤を保つ長さ

GREEN = "green"
YELLOW = "yellow"
RED = "red"


@dataclasses.dataclass
class Indicator:
    name: str
    value: str
    level: str | None  # None は「取れない」(判定から外す)


@dataclasses.dataclass
class Verdict:
    seats: int
    per_agent_bytes: int
    level: str
    reasons: list[str]
    metrics: list[Indicator]
    per_agent_sessions: int = 0  # per_agent_bytes の中央値に使ったセッションの数。既定の 0.5GB なら 0


def judge(metrics, per_agent_bytes=DEFAULT_PER_AGENT_BYTES, swapin_per_sec=None, throttled=False, per_agent_sessions=0):
    """Metrics から空き席と判定を出す。/proc は読まない
    (PSI が無いときの pswpin の 1 秒あたりと、throttle の有無は呼ぶ側が測って渡す)"""
    room = max(int((metrics.mem_available_bytes - RESERVE_BYTES) // per_agent_bytes), 0)
    checks = [
        _mem_available(metrics.mem_available_bytes, room, per_agent_bytes),
        _memory_wait(metrics.psi_some_avg10, swapin_per_sec),
        _disk(metrics.disk_free_bytes),
        _heat(metrics.temps_c, metrics.throttle_count, throttled),
    ]
    indicators = [indicator for indicator, _ in checks]
    reasons = [f"{i.name} {i.value} ({why})" for i, why in checks if i.level == RED]
    levels = {i.level for i in indicators}
    if RED in levels:
        level, seats = RED, 0
    elif YELLOW in levels:
        level, seats = YELLOW, min(room, 1)
    else:
        level, seats = GREEN, room
    return Verdict(seats, int(per_agent_bytes), level, reasons, indicators, per_agent_sessions)


def check_throttle(last, throttle_count, now):
    """throttle カウンタを前回値 (last.json の中身。無ければ {}) と比べ、(赤を保つか, 次に置く中身) を返す。
    増分を見つけたら時刻を残し、そこから THROTTLE_HOLD_SECONDS は赤を保つ。
    前回値が無いときとカウンタが減ったとき (再起動) は、増分 0 として今の値を基準に置き直す"""
    if throttle_count is None:
        return False, last
    prev = last.get("throttle_count")
    throttled_at = last.get("throttled_at")
    if not isinstance(throttled_at, (int, float)):
        throttled_at = None
    if isinstance(prev, int) and throttle_count > prev:
        throttled_at = now
    throttled = throttled_at is not None and now - throttled_at < THROTTLE_HOLD_SECONDS
    return throttled, {"throttle_count": throttle_count, "throttled_at": throttled_at}


def exit_code(seats):
    """0 = 空き 2 席以上 / 1 = あと 1 席 / 2 = 満席"""
    if seats >= 2:
        return 0
    return 1 if seats == 1 else 2


def format_gb(n):
    return f"{n / GIB:.1f}GB"


def format_mb(n):
    return f"{n / MIB:,.0f}MB"


def _mem_available(available, room, per_agent_bytes):
    level = GREEN if room > 0 else RED
    why = f"予備 {format_gb(RESERVE_BYTES)} + 1 本 {format_gb(per_agent_bytes)} に届かない"
    return Indicator("空きメモリ", format_gb(available), level), why


def _memory_wait(psi, swapin_per_sec):
    if psi is not None:
        level = _at_least(psi, PSI_YELLOW, PSI_RED)
        return Indicator("メモリの待ち", f"PSI {psi:.1f}%", level), f"≥ {PSI_RED:g}%"
    if swapin_per_sec is not None:
        level = _at_least(swapin_per_sec, SWAPIN_YELLOW, SWAPIN_RED)
        return Indicator("メモリの待ち", f"pswpin {swapin_per_sec:.0f}/秒", level), f"≥ {SWAPIN_RED}/秒"
    return Indicator("メモリの待ち", "取れない", None), ""


def _disk(free):
    if free < DISK_RED_BYTES:
        level = RED
    elif free < DISK_YELLOW_BYTES:
        level = YELLOW
    else:
        level = GREEN
    return Indicator("ディスク", f"残り {format_gb(free)}", level), f"< {DISK_RED_BYTES // GIB}GB"


def _heat(temp_c, throttle_count, throttled):
    if temp_c is None and throttle_count is None:
        return Indicator("熱", "取れない", None), ""
    throttled = throttled and throttle_count is not None
    values = []
    if temp_c is not None:
        values.append(f"{temp_c:.0f}℃")
    if throttle_count is not None:
        values.append("throttle あり" if throttled else "throttle なし")
    if throttled:
        level = RED
    elif temp_c is not None and temp_c >= TEMP_YELLOW_C:
        level = YELLOW
    else:
        level = GREEN
    return Indicator("熱", "・".join(values), level), f"直近 {THROTTLE_HOLD_SECONDS // 60} 分"


def _at_least(value, yellow, red):
    if value >= red:
        return RED
    if value >= yellow:
        return YELLOW
    return GREEN
