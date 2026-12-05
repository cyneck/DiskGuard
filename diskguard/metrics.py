"""概览页实时指标（只读）：CPU 使用率 / 温度、磁盘空间使用率、磁盘温度。

三条数据源，按开销从低到高排优先级：

  /proc/stat + hwmon/thermal sysfs   纯文件读，任意频率调用都不产生 IO
  os.statvfs                        每个挂载点一次系统调用，5 秒缓存
  smartctl -A                       唯一需要 root 且可能唤醒磁盘的路径，只在前两者
                                     拿不到温度时才走，按盘缓存 30 秒

概览每 3 秒刷一次，热的路径全是内存读，不会把盘叫醒；SATA 盘没有 sysfs 温度，
只能用 SMART，所以缓存窗口必须大于轮询间隔。
"""

import datetime
import glob
import json
import os
import re
import subprocess
import threading
import time

CPU_MIN_GAP = 0.30      # 距上次采样不足这个间隔就补一次窗口，避免除零
CPU_WINDOW = 0.20       # 首次调用（无历史值）时的采样窗口
SPACE_TTL = 5.0         # 空间使用率缓存：statvfs 便宜，但没必要每个请求都扫一遍
TEMP_TTL = 30.0         # 磁盘温度缓存：SMART 查询会唤醒休眠盘
SMART_TIMEOUT = 6.0

# CPU 温度优先看这些 hwmon 驱动：coretemp/k10temp 是 x86 的封装温度，
# 比 acpitz 准确（后者常年卡在 70℃ 的假读数上）。
CPU_HWMON = ("coretemp", "k10temp", "zenpower", "cpu_thermal", "soc_thermal")
CPU_THERMAL = ("x86_pkg_temp", "cpu-thermal", "cpu_thermal", "soc_thermal")

_cpu_lock = threading.Lock()
_cpu_last = None        # (idle, total, monotonic)

_cache_lock = threading.Lock()
_space_cache = (0.0, {})
_temp_cache = {}        # dev → (ts, {"c":.., "source":.., "note":..})


def _read(path, default=None):
    try:
        with open(path) as f:
            return f.read().strip()
    except OSError:
        return default


def _read_int(path, scale=1.0):
    v = _read(path)
    if v is None or not v.lstrip("-").isdigit():
        return None
    return int(v) / scale


# ---------------------------------------------------------------- CPU

def _times():
    """返回 (idle_all, total)，取自 /proc/stat 的汇总 cpu 行（第一行）。"""
    text = _read("/proc/stat", "")
    lines = text.splitlines() if text else []
    if not lines or not lines[0].startswith("cpu "):
        return None
    try:
        vals = [int(x) for x in lines[0].split()[1:]]
    except ValueError:
        return None
    if len(vals) < 4:
        return None
    idle = vals[3] + (vals[4] if len(vals) > 4 else 0)   # idle + iowait
    return idle, sum(vals)


def cpu_usage():
    """从上一次采样算差值。没有历史值（刚启动/长时间无请求）时补 200ms 窗口。"""
    global _cpu_last
    with _cpu_lock:
        cur = _times()
        if cur is None:
            return None
        prev = _cpu_last
        if prev is not None and (time.monotonic() - prev[2]) >= CPU_MIN_GAP:
            d_idle, d_tot = cur[0] - prev[0], cur[1] - prev[1]
            _cpu_last = (cur[0], cur[1], time.monotonic())
            if d_tot > 0:
                return round(100.0 * (d_tot - d_idle) / d_tot, 1)
        time.sleep(CPU_WINDOW)
        nxt = _times()
        if nxt is None:
            return None
        d_idle, d_tot = nxt[0] - cur[0], nxt[1] - cur[1]
        _cpu_last = (nxt[0], nxt[1], time.monotonic())
        if d_tot <= 0:
            return None
        return round(100.0 * (d_tot - d_idle) / d_tot, 1)


def cpu_temp(root="/sys"):
    """→ {"c": 69.0, "label": "coretemp Package id 0", "source": "hwmon"}"""
    best = None
    for drv in CPU_HWMON:
        for hw in glob.glob(os.path.join(root, "class/hwmon/hwmon*")):
            if _read(os.path.join(hw, "name")) != drv:
                continue
            for inp in sorted(glob.glob(os.path.join(hw, "temp*_input"))):
                c = _read_int(inp, 1000.0)
                if c is None or c <= 0:
                    continue
                label = _read(inp[:-6] + "_label") or drv
                # Package / Tctl 代表整颗 CPU，其余是单核，只在没有包温时兜底
                primary = any(k in label for k in ("Package", "Tctl", "Tdie"))
                cand = (0 if primary else 1, -c, c, f"{drv} {label}")
                if best is None or cand < best:
                    best = cand
            if best:
                break
        if best:
            break
    if best:
        return {"c": round(best[2], 1), "label": best[3], "source": "hwmon"}
    for tz in glob.glob(os.path.join(root, "class/thermal/thermal_zone*")):
        t = _read(os.path.join(tz, "type")) or ""
        if t not in CPU_THERMAL:
            continue
        c = _read_int(os.path.join(tz, "temp"), 1000.0)
        if c and c > 0:
            return {"c": round(c, 1), "label": t, "source": "thermal"}
    return {"c": None, "label": "", "source": "", "note": "本机未暴露 CPU 温度传感器"}


# ---------------------------------------------------------------- 磁盘空间

def _lsblk_tree():
    cmd = ["lsblk", "-J", "-b", "-o", "NAME,TYPE,MOUNTPOINT"]
    try:
        p = subprocess.run(cmd, text=True, stdout=subprocess.PIPE,
                           stderr=subprocess.DEVNULL, timeout=5)
        return json.loads(p.stdout).get("blockdevices", [])
    except Exception:
        return []


def _mounts_of(node, acc):
    if node.get("mountpoint"):
        acc.append(node["mountpoint"])
    for child in node.get("children") or []:
        _mounts_of(child, acc)
    return acc


def disk_space():
    """{"/dev/sda": {"total":.., "used":.., "pct":.., "mounts":[..]}}，按整盘汇总。"""
    global _space_cache
    with _cache_lock:
        ts, cached = _space_cache
        if cached and time.time() - ts < SPACE_TTL:
            return cached
    out = {}
    for d in _lsblk_tree():
        if d.get("type") != "disk":
            continue
        name = d.get("name", "")
        if name.startswith(("loop", "ram", "zram")):
            continue
        mounts = _mounts_of(d, [])
        total = used = 0
        real = []
        for mp in mounts:
            try:
                st = os.statvfs(mp)
            except OSError:
                continue
            size = st.f_blocks * st.f_frsize
            if not size:
                continue
            total += size
            used += (st.f_blocks - st.f_bfree) * st.f_frsize
            real.append(mp)
        rec = {"total": total, "used": used, "mounts": real,
               "pct": round(100.0 * used / total, 1) if total else None}
        out["/dev/" + name] = rec
    with _cache_lock:
        _space_cache = (time.time(), out)
    return out


# ---------------------------------------------------------------- 磁盘温度

def _temp_sysfs(dev, root="/sys"):
    """NVMe 等驱动会把温度挂到块设备下面，不需要 root。"""
    name = os.path.basename(dev)
    best = None
    for inp in glob.glob(os.path.join(root, "block", name, "device/hwmon*/temp*_input")):
        c = _read_int(inp, 1000.0)
        if c is None or c <= 0:
            continue
        label = _read(inp[:-6] + "_label") or "hwmon"
        # Composite 是整盘温度，其余 Sensor N 是单点；优先 Composite
        primary = "Composite" in label
        cand = (0 if primary else 1, -c, c, label)
        if best is None or cand < best:
            best = cand
    if best:
        return {"c": round(best[2], 1), "source": "sysfs", "note": best[3]}
    return None


_TEMP_ATA = re.compile(r"^\s*194\s+Temperature_Celsius\s+\S+\s+\d+\s+\d+\s+\d+\s+"
                       r"\S+\s+\S+\s+\S+\s+(-?\d+)", re.M)
# 有些盘把温度放在 190(Airflow) 或厂商自定义 ID 上，194 取不到时按属性名兜底
_TEMP_ANY = re.compile(r"^\s*\d+\s+\w*[Tt]emperature\w*\s+\S+\s+\d+\s+\d+\s+\d+\s+"
                       r"\S+\s+\S+\s+\S+\s+(-?\d+)", re.M)
_TEMP_NVME = re.compile(r"^Temperature:\s+(-?\d+)\s+Celsius", re.M)
_TEMP_OTHER = re.compile(r"^Current Drive Temperature:\s+(-?\d+)", re.M)


def _temp_smart(dev):
    if os.geteuid() != 0:
        return {"c": None, "source": "", "note": "需要 root 读 SMART"}
    try:
        p = subprocess.run(["smartctl", "-A", "-n", "standby", dev],
                           text=True, stdout=subprocess.PIPE,
                           stderr=subprocess.STDOUT, timeout=SMART_TIMEOUT,
                           env=dict(os.environ, LC_ALL="C"))
    except (OSError, subprocess.TimeoutExpired):
        return {"c": None, "source": "", "note": "SMART 读取超时"}
    out = p.stdout or ""
    if "STANDBY" in out.upper() and "Temperature" not in out:
        return {"c": None, "source": "", "note": "磁盘休眠中，未唤醒"}
    for pat in (_TEMP_ATA, _TEMP_ANY, _TEMP_NVME, _TEMP_OTHER):
        m = pat.search(out)
        if m:
            try:
                c = float(m.group(1))
            except ValueError:
                continue
            if 0 < c < 120:      # 0 通常表示“不支持”，不是真的 0℃
                return {"c": round(c, 1), "source": "smart", "note": ""}
    if "Permission denied" in out or "Operation not permitted" in out:
        return {"c": None, "source": "", "note": "需要 root 读 SMART"}
    if "Unavailable" in out or "Not Supported" in out:
        return {"c": None, "source": "", "note": "该盘不提供温度"}
    return {"c": None, "source": "", "note": "SMART 未返回温度"}


def _temp_hit(dev):
    with _cache_lock:
        hit = _temp_cache.get(dev)
    if hit and time.time() - hit[0] < TEMP_TTL:
        return hit[1]
    return None


def disk_temp(dev, allow_smart=True):
    """先 sysfs（免 root 免唤醒），拿不到再 SMART。allow_smart=False 时返回“采样中”。"""
    hit = _temp_hit(dev)
    if hit is not None:
        return hit
    val = _temp_sysfs(dev)
    if val is None:
        if not allow_smart:
            return {"c": None, "source": "", "note": "采样中"}
        val = _temp_smart(dev)
    with _cache_lock:
        _temp_cache[dev] = (time.time(), val)
    return val


# ---------------------------------------------------------------- 汇总

def loadavg():
    v = _read("/proc/loadavg", "")
    try:
        return [float(x) for x in v.split()[:3]]
    except (ValueError, IndexError):
        return None


def snapshot(dev=None):
    """概览页一次取全：CPU 两项 + 每块盘的（空间、温度）。

    SMART 查询要 root 且可能唤醒磁盘，所以每轮只算聚焦盘 + 一块“最久没更新”
    的盘，几轮轮询后全部补齐；sysfs 温度（NVMe）免 root，随取随用。
    """
    space = disk_space()
    others = [d for d in space if d != dev]
    stale = [d for d in others if _temp_hit(d) is None]
    stale.sort(key=lambda d: _temp_cache.get(d, (0.0,))[0])
    warm = set(stale[:1])
    disks = {}
    for d, rec in space.items():
        t = disk_temp(d, allow_smart=(d == dev or d in warm))
        disks[d] = dict(rec, temp=t.get("c"), temp_source=t.get("source") or "",
                        temp_note=t.get("note") or "")
    cpu = {"usage": cpu_usage(), "temp": cpu_temp(), "cores": os.cpu_count(),
           "load": loadavg()}
    return {"ts": datetime.datetime.now().isoformat(timespec="seconds"),
            "cpu": cpu, "disks": disks, "focus": dev or ""}
