"""metrics 模块回归测试。不需要 root、不接触真磁盘和真 SMART：

    python3 tests/test_metrics.py

覆盖四条容易出错的判定：CPU 差值算法（含首次无历史值）、sysfs 温度选点
（Composite/Package 优先）、SMART 文本解析、使用率按已挂载分区汇总。
"""

import os
import sys
import tempfile
import time

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from diskguard import metrics as M  # noqa: E402


def fake_sys(root, path, value):
    full = os.path.join(root, path)
    os.makedirs(os.path.dirname(full), exist_ok=True)
    with open(full, "w") as f:
        f.write(str(value) + "\n")


def test_cpu_delta():
    """两次采样之间 75/100 的忙碌比例 → 75%。"""
    # 第一行 total=1000/idle+iowait=800，第二行 total=1100/idle+iowait=825
    samples = iter([
        "cpu  100 0 100 700 100 0 0 0 0 0\ncpu0 50 0 50 350 50 0 0 0 0 0\n",
        "cpu  200 0 75 800 25 0 0 0 0 0\n",
    ])
    M._read = lambda p, d=None: next(samples) if p == "/proc/stat" else d
    M._cpu_last = None
    M.CPU_WINDOW = 0          # 测试里不真的 sleep
    try:
        v = M.cpu_usage()
    finally:
        M._read = _orig_read
    assert v == 75.0, v


def test_cpu_delta_stale_gap():
    """有历史值且间隔够久时直接用差值，不再采样第二次。"""
    M._read = lambda p, d=None: "cpu  200 0 100 1600 100 0 0 0 0 0\n"
    M._cpu_last = (1600, 1900, time.monotonic() - 5)   # 5 秒前的快照
    try:
        v = M.cpu_usage()
    finally:
        M._read = _orig_read
    # 新快照 idle=1700 total=2000，增量全是 idle → 0%
    assert v == 0.0, v


def test_cpu_temp_prefers_package(tmp_path=None):
    root = tempfile.mkdtemp()
    fake_sys(root, "class/hwmon/hwmon1/name", "coretemp")
    fake_sys(root, "class/hwmon/hwmon1/temp1_input", 69000)
    fake_sys(root, "class/hwmon/hwmon1/temp1_label", "Package id 0")
    fake_sys(root, "class/hwmon/hwmon1/temp2_input", 75000)
    fake_sys(root, "class/hwmon/hwmon1/temp2_label", "Core 0")
    t = M.cpu_temp(root)
    assert t["source"] == "hwmon" and t["c"] == 69.0, t
    assert "Package" in t["label"], t


def test_cpu_temp_thermal_fallback():
    root = tempfile.mkdtemp()
    fake_sys(root, "class/thermal/thermal_zone0/type", "acpitz")
    fake_sys(root, "class/thermal/thermal_zone0/temp", 70000)
    fake_sys(root, "class/thermal/thermal_zone6/type", "x86_pkg_temp")
    fake_sys(root, "class/thermal/thermal_zone6/temp", 58000)
    t = M.cpu_temp(root)
    assert t["source"] == "thermal" and t["c"] == 58.0, t


def test_temp_sysfs_composite():
    root = tempfile.mkdtemp()
    dev = os.path.join(root, "block/nvme0n1/device/hwmon0")
    os.makedirs(dev)
    fake_sys(root, "block/nvme0n1/device/hwmon0/temp1_input", 38850)
    fake_sys(root, "block/nvme0n1/device/hwmon0/temp1_label", "Composite")
    fake_sys(root, "block/nvme0n1/device/hwmon0/temp2_input", 55000)
    fake_sys(root, "block/nvme0n1/device/hwmon0/temp2_label", "Sensor 1")
    t = M._temp_sysfs("/dev/nvme0n1", root)
    assert t and t["c"] == 38.9 and t["note"] == "Composite", t
    assert M._temp_sysfs("/dev/sda", root) is None       # SATA 无 sysfs 温度


def test_smart_parse():
    ata = ("ID# ATTRIBUTE_NAME          FLAG     VALUE WORST THRESH TYPE      "
           "UPDATED  WHEN_FAILED RAW_VALUE\n"
           "194 Temperature_Celsius     0x0022   105   091   000    Old_age   "
           "Always       -       42 (Min/Max 20/52)\n")
    nvme = "Temperature:                        38 Celsius\n"
    assert M._TEMP_ATA.search(ata).group(1) == "42"
    assert M._TEMP_NVME.search(nvme).group(1) == "38"
    # 194 缺失时按属性名兜底（部分盘把温度放在 190 Airflow 上）
    airflow = ("  190 Airflow_Temperature_Cel 0x0022   070   055   045    Old_age   "
               "Always       -       31 (Min/Max 22/40)\n")
    assert M._TEMP_ANY.search(airflow).group(1) == "31"
    # 休眠盘不能算作 0℃，必须落到“未唤醒”分支
    assert M._TEMP_ATA.search("Device is in STANDBY mode") is None


def test_disk_space_groups_partitions():
    """整盘使用率 = 各已挂载分区之和；未挂载的盘 pct 为 None。"""
    M._space_cache = (0.0, {})
    M._lsblk_tree = lambda: [
        {"name": "sda", "type": "disk", "mountpoint": None,
         "children": [{"name": "sda1", "type": "part", "mountpoint": "/"}]},
        {"name": "sdb", "type": "disk", "mountpoint": None,
         "children": [{"name": "sdb1", "type": "part", "mountpoint": None}]},
        {"name": "loop0", "type": "loop", "mountpoint": None},
    ]
    try:
        space = M.disk_space()
    finally:
        M._lsblk_tree = _orig_tree
        M._space_cache = (0.0, {})
    assert "/dev/sda" in space and space["/dev/sda"]["mounts"] == ["/"]
    assert 0 <= space["/dev/sda"]["pct"] <= 100
    assert space["/dev/sdb"]["pct"] is None
    assert "/dev/loop0" not in space


_orig_read = M._read
_orig_tree = M._lsblk_tree
M.CPU_WINDOW_SAVED = M.CPU_WINDOW


def main():
    test_cpu_delta()
    test_cpu_delta_stale_gap()
    test_cpu_temp_prefers_package()
    test_cpu_temp_thermal_fallback()
    test_temp_sysfs_composite()
    test_smart_parse()
    test_disk_space_groups_partitions()
    M.CPU_WINDOW = M.CPU_WINDOW_SAVED
    print("metrics: 7 组用例全部通过")


if __name__ == "__main__":
    main()
