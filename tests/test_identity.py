"""identity 模块回归测试。不需要 root、不接触真磁盘：

    python3 tests/test_identity.py

用临时目录伪造 /sys/block 与 /dev/disk/by-id，覆盖"换插槽后仍能认回同一块盘"
的几条关键判定：标识优先级、别名解析、旧记录兼容、跨盘拒绝。
"""

import os
import sys
import tempfile

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from diskguard import identity as I  # noqa: E402


def fake_disk(root, name, model="", serial="", wwid="", by_id=(), size_sectors=100):
    base = os.path.join(root, "sys/block", name)
    os.makedirs(os.path.join(base, "device"), exist_ok=True)
    with open(os.path.join(base, "size"), "w") as f:
        f.write(str(size_sectors))
    if model:
        with open(os.path.join(base, "device/model"), "w") as f:
            f.write(model + "\n")
    if serial:
        with open(os.path.join(base, "device/serial"), "w") as f:
            f.write(serial + "\n")
    if wwid:
        with open(os.path.join(base, "wwid"), "w") as f:
            f.write(wwid + "\n")
    for b in by_id:
        d = os.path.join(root, "dev/disk/by-id")
        os.makedirs(d, exist_ok=True)
        link = os.path.join(d, b)
        if os.path.lexists(link):
            os.remove(link)
        os.symlink("../../" + name, link)


def setup_root():
    root = tempfile.mkdtemp(prefix="dg-id-")
    fake_disk(root, "sda", model="WDC WD10", serial="WD-AAA111", by_id=("ata-WDC_WD10_WD-AAA111",))
    fake_disk(root, "sdb", model="Seagate ST2000", wwid="0x5000c500abc",
              by_id=("wwn-0x5000c500abc",))
    fake_disk(root, "sdc", model="Generic USB", by_id=("usb-Generic_USB_0123-0:0",))
    fake_disk(root, "sdd", model="NoSerial Controller")
    return root


def test_priority(root):
    # 序列号 > WWN > by-id > 名字
    a = I.identity("/dev/sda", root)
    assert a["uuid"] == "serial:WD-AAA111", a
    assert a["stable"] and a["tag"] == "WD_AAA111", a
    assert a["by_id"] == "ata-WDC_WD10_WD-AAA111"

    b = I.identity("/dev/sdb", root)
    assert b["uuid"] == "wwn:0x5000c500abc", b
    assert b["by_id"] == "wwn-0x5000c500abc"

    c = I.identity("/dev/sdc", root)
    assert c["uuid"] == "by-id:usb-Generic_USB_0123-0:0", c
    assert c["stable"]

    d = I.identity("/dev/sdd", root)
    assert d["uuid"] == "weak:sdd" and not d["stable"], d


def test_partition_maps_to_disk(root):
    p = I.identity("/dev/sda1", root)
    assert p["uuid"] == "serial:WD-AAA111" and p["partition"], p


def test_aliases_and_resolve(root):
    a = I.identity("/dev/sda", root)
    # 同一块盘的不同写法都能解析到同一个节点
    for alias in ("serial:WD-AAA111", "by-id:ata-WDC_WD10_WD-AAA111", a["uuid"]):
        assert I.resolve(alias, root) == "/dev/sda", alias
    assert I.resolve("weak:sdd", root) == "/dev/sdd"
    assert I.resolve("serial:NOT-THERE", root) == ""
    assert I.resolve("", root) == ""


def test_match_same_disk_across_ports(root):
    """旧记录按 /dev/sdb 记的，盘插到别的口变成 sdc —— 仍要认出来。"""
    rec = {"device": "/dev/sdb", "serial": "WD-AAA111", "model": "WDC WD10"}
    level, note = I.match(rec, I.identity("/dev/sda", root))
    assert level == "serial", (level, note)

    # 已经写入 uuid 的记录，按 uuid 命中
    assert I.match({"uuid": "serial:WD-AAA111"}, I.identity("/dev/sda", root))[0] == "uuid"


def test_match_rejects_other_disk(root):
    """名字可能撞车：序列号对不上就必须拒绝，不能按 sdX 放行。"""
    assert I.match({"device": "/dev/sda", "serial": "OTHER"}, I.identity("/dev/sda", root))[0] is None
    # 同名但容量不同的也算另一块盘
    level, _ = I.match({"device": "/dev/sda", "capacity_bytes": 1},
                       I.identity("/dev/sda", root))
    assert level is None


def test_match_legacy_name_only(root):
    """完全没标识的旧记录只能按名字放行，但要标明是弱匹配。"""
    level, note = I.match({"device": "/dev/sda", "serial": "unknown"},
                          I.identity("/dev/sda", root))
    assert level == "name" and "同名" in note
    assert I.match({"device": "/dev/sdz"}, I.identity("/dev/sda", root))[0] is None


def test_stamp(root):
    rec = {"device": "/dev/sdb", "serial": "WD-AAA111"}
    I.stamp(rec, I.identity("/dev/sda", root))
    assert rec["uuid"] == "serial:WD-AAA111"
    assert rec["device"] == "/dev/sda"        # 只记"最后一次见到"
    assert rec["by_id"].startswith("ata-")


def main():
    root = setup_root()
    I._lsblk_disks = lambda: []            # 只信伪造的 sysfs，排除宿主机干扰
    test_priority(root)
    test_partition_maps_to_disk(root)
    test_aliases_and_resolve(root)
    test_match_same_disk_across_ports(root)
    test_match_rejects_other_disk(root)
    test_match_legacy_name_only(root)
    test_stamp(root)
    print("identity: 7 组用例全部通过")


if __name__ == "__main__":
    main()
