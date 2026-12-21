import dataclasses
import glob
import os

# WSL では vhdx の置き場 (通常ここ) の空きも見る
WSL_HOST_DISK = "/mnt/c"


@dataclasses.dataclass
class Metrics:
    mem_available_bytes: int
    psi_some_avg10: float | None
    psi_full_avg10: float | None
    pswpin: int
    pswpout: int
    disk_free_bytes: int
    temps_c: float | None
    throttle_count: int | None
    is_wsl: bool


def read_metrics(root="/", paths=(".",)):
    """指標を 1 回読む。root を差し替えると /proc と /sys をその下から読む (statvfs は paths の実パス)"""
    is_wsl = _is_wsl(root)
    psi = _read_psi_avg10(root)
    vmstat = _read_vmstat(root)
    temps = [value / 1000 for value in _read_ints(root, "sys/class/thermal/thermal_zone*/temp")]
    throttles = _read_ints(root, "sys/devices/system/cpu/cpu*/thermal_throttle/*_throttle_count")
    return Metrics(
        mem_available_bytes=_read_mem_available_bytes(root),
        psi_some_avg10=psi.get("some"),
        psi_full_avg10=psi.get("full"),
        pswpin=vmstat["pswpin"],
        pswpout=vmstat["pswpout"],
        disk_free_bytes=_disk_free_bytes(paths, is_wsl),
        temps_c=max(temps) if temps else None,
        throttle_count=sum(throttles) if throttles else None,
        is_wsl=is_wsl,
    )


def swap_rate(prev, cur, seconds):
    """pswpin / pswpout の累積値 2 つから 1 秒あたりを出す"""
    return (cur - prev) / seconds


def _read_mem_available_bytes(root):
    with open(os.path.join(root, "proc/meminfo")) as f:
        for line in f:
            fields = line.split()
            if fields and fields[0] == "MemAvailable:":
                return int(fields[1]) * 1024
    raise ValueError("MemAvailable not found in proc/meminfo")


def _read_psi_avg10(root):
    try:
        with open(os.path.join(root, "proc/pressure/memory")) as f:
            text = f.read()
    except OSError:
        return {}
    avg10 = {}
    for line in text.splitlines():
        kind, _, rest = line.partition(" ")
        for pair in rest.split():
            key, _, value = pair.partition("=")
            if key == "avg10":
                avg10[kind] = float(value)
    return avg10


def _read_vmstat(root):
    vmstat = {}
    with open(os.path.join(root, "proc/vmstat")) as f:
        for line in f:
            fields = line.split()
            if len(fields) == 2:
                vmstat[fields[0]] = int(fields[1])
    return vmstat


def _read_ints(root, pattern):
    values = []
    for path in sorted(glob.glob(os.path.join(glob.escape(root), pattern))):
        try:
            with open(path) as f:
                values.append(int(f.read()))
        except OSError:
            continue
    return values


def _is_wsl(root):
    try:
        with open(os.path.join(root, "proc/sys/kernel/osrelease")) as f:
            release = f.read().lower()
    except OSError:
        return False
    return "microsoft" in release or "wsl" in release


def _disk_free_bytes(paths, is_wsl):
    free = [_statvfs_free_bytes(path) for path in paths]
    if is_wsl:
        try:
            free.append(_statvfs_free_bytes(WSL_HOST_DISK))
        except OSError:
            pass
    return min(free)


def _statvfs_free_bytes(path):
    st = os.statvfs(path)
    return st.f_bavail * st.f_frsize
