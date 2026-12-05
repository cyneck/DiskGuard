"""稳定设备标识：持久记录一律绑 UUID，不绑 /dev/sdX。

`/dev/sdX` 由内核按探测顺序分配。同一块盘换一个 SATA 口、USB 口，甚至只是
先插了另一块盘，名字就会从 sdb 变 sdc，或者两块盘的名字互换。把体检记录、
扫描检查点、坏块文件、镜像、修复标记挂在这种名字上，就等于把数据绑在
"此刻这个插槽"上，换一次线就全部失效。

本模块只做一件事：给每块盘一个不随插槽变化的名字，并负责旧记录与新名字的
对齐。

标识优先级（越靠前越可信）：

    serial:<序列号>    SATA / NVMe / 多数 USB 桥接都会透传，换口不变
    wwn:<WWN/EUI>      SCSI/SAS 与 NVMe 的全球唯一名，出厂即定
    by-id:<udev 名>    序列号读不到时用 udev 的稳定名兜底（含 model）
    weak:<sdX>         固件完全没有标识时才兜底；标记 stable=False

落盘字段约定：`uuid` 存上面的字符串，`device` 只记录"最后一次见到的路径"，
仅作显示，不参与归属判断。分区一律归到它所在的整盘，UUID 与整盘一致。
"""

import json
import os
import re
import stat
import subprocess

SECTOR = 512

# 这些节点不是"可操作的物理盘"，列盘时跳过（md/dm 由 physical_disks 回溯）
SKIP_PREFIX = ("loop", "ram", "zram", "sr", "fd", "nbd", "dm-", "md")

PART_RE = re.compile(
    r"^(?:(nvme\d+n\d+|mmcblk\d+)(?:p\d+)?|((?:sd|hd|vd|xvd)[a-z]+)\d*)$")


# --------------------------------------------------------------------------- 基础

def _read(path, default=""):
    try:
        with open(path) as f:
            return f.read().strip()
    except OSError:
        return default


def parent_disk(path):
    """把设备节点归到承载它的盘：/dev/sdb1 → sdb，/dev/nvme0n1p1 → nvme0n1。"""
    base = os.path.basename(os.path.realpath(path))
    for pat in (r"^(nvme\d+n\d+)p\d+$", r"^(mmcblk\d+)p\d+$",
                r"^((?:sd|hd|vd|xvd)[a-z]+)\d+$", r"^((?:md|dm)-\d+)p\d+$"):
        m = re.match(pat, base)
        if m:
            return m.group(1)
    return base


def _is_partition(path):
    return parent_disk(path) != os.path.basename(os.path.realpath(path))


def _sanitize(s):
    return re.sub(r"[^A-Za-z0-9]", "_", str(s or "")).strip("_")


def _lsblk_disks():
    """一次拿到全部整盘的 序列号 / WWN / 型号 / 容量。

    serial 走 lsblk 而不是 /sys/block/*/device/serial：后者在部分 NVMe 与
    SATA 控制器上为空，而 udev 数据库里其实有（由 ata_id 从 IDENTIFY 取）。
    """
    try:
        p = subprocess.run(["lsblk", "-J", "-b", "-d",
                            "-o", "NAME,SERIAL,WWN,MODEL,SIZE,TYPE"],
                           text=True, stdout=subprocess.PIPE,
                           stderr=subprocess.DEVNULL)
        data = json.loads(p.stdout or "{}")
    except (OSError, ValueError):
        return []
    out = []
    for d in data.get("blockdevices") or []:
        name = (d.get("name") or "").strip()
        if not name or name.startswith(SKIP_PREFIX):
            continue
        if (d.get("type") or "disk") != "disk":
            continue
        try:
            size = int(d.get("size") or 0)
        except (TypeError, ValueError):
            size = 0
        out.append({"name": name, "serial": (d.get("serial") or "").strip(),
                    "wwn": (d.get("wwn") or "").strip(),
                    "model": (d.get("model") or "").strip(), "size": size})
    return out


def _by_id_index(root="/"):
    """盘名 → [该节点的 by-id 名字]，按可信度排序。

    用盘名而不是 realpath 作键：真实环境里两者等价，测试时把 root 指到临时
    目录也能对上（realpath 会离开 root）。
    """
    d = os.path.join(root, "dev/disk/by-id")
    try:
        names = os.listdir(d)
    except OSError:
        return {}
    order = ("wwn-", "nvme-eui.", "scsi-", "ata-", "nvme-", "usb-", "virtio-", "mmc-")

    def rank(n):
        for i, p in enumerate(order):
            if n.startswith(p):
                return i
        return len(order)

    idx = {}
    for name in names:
        if re.search(r"-part\d+$", name) or name.startswith("dm-uuid-"):
            continue
        target = os.path.basename(os.path.realpath(os.path.join(d, name)))
        idx.setdefault(target, []).append(name)
    return {k: sorted(v, key=rank) for k, v in idx.items()}


# --------------------------------------------------------------------------- 身份

def identity(dev, root="/", catalog=None):
    """给出一个设备的稳定身份。不存在或非块设备时也返回结构，但 exists=False。

    catalog 允许调用方先批量取一次 lsblk 结果，避免逐盘各起一次子进程。
    """
    exists = bool(dev) and os.path.exists(dev)
    real = os.path.realpath(dev) if dev else ""
    name = parent_disk(real) if real else ""
    part = _is_partition(real) if real else False

    # 普通文件（救援演练的镜像副本）不参与盘的身份体系，单独一类
    try:
        is_file = exists and stat.S_ISREG(os.stat(dev).st_mode)
    except OSError:
        is_file = False

    base = os.path.join(root, "sys/block", name) if name else ""
    model = _read(base + "/device/model") or _read(base + "/model") if base else ""
    serial = _read(base + "/device/serial") if base else ""
    wwn = _read(base + "/wwid") if base else ""
    try:
        sectors = _read(base + "/size") if base else ""
        capacity = int(sectors) * SECTOR if sectors.isdigit() else 0
    except (TypeError, ValueError):
        capacity = 0

    by_ids = []
    if name:
        by_ids = _by_id_index(root).get(name, [])
        # lsblk 的序列号最全，覆盖 sysfs 读不到的情况
        for d in (catalog.values() if catalog is not None else _lsblk_disks()):
            if d["name"] != name:
                continue
            serial = serial or d["serial"]
            wwn = wwn or d["wwn"]
            model = model or d["model"]
            capacity = capacity or d["size"]
            break
    if not capacity and exists:
        try:
            capacity = os.path.getsize(dev)
        except OSError:
            capacity = 0

    by_id = by_ids[0] if by_ids else ""
    if is_file:
        kind, uuid = "file", "file:" + os.path.basename(real)
    elif serial:
        kind, uuid = "serial", "serial:" + serial
    elif wwn:
        kind, uuid = "wwn", "wwn:" + wwn
    elif by_id:
        kind, uuid = "by-id", "by-id:" + by_id
    else:
        kind, uuid = "weak", "weak:" + (name or os.path.basename(real) or "unknown")

    aliases = [uuid]
    if serial:
        aliases.append("serial:" + serial)
    if wwn:
        aliases.append("wwn:" + wwn)
    aliases += ["by-id:" + n for n in by_ids]
    aliases = list(dict.fromkeys(aliases))

    # tag 沿用历史命名规则（序列号优先），已有 badblocks_<tag>.txt 不会失联
    tag = _sanitize(serial) or _sanitize(wwn) or _sanitize(by_id) or _sanitize(name) or "unknown"

    return {
        "device": "/dev/" + name if name and not is_file else (dev or ""),
        "name": name, "partition": part,
        "uuid": uuid, "kind": kind, "stable": kind != "weak",
        "aliases": aliases, "by_id": by_id, "by_ids": by_ids,
        "serial": serial, "wwn": wwn, "model": model or "unknown",
        "capacity_bytes": capacity, "tag": tag,
        "file": is_file, "exists": exists,
    }


def all_identities(root="/"):
    """当前在位的所有整盘，按 sdX 顺序。"""
    catalog = {d["name"]: d for d in _lsblk_disks()}
    names = []
    sysblock = os.path.join(root, "sys/block")
    try:
        names = [n for n in os.listdir(sysblock) if not n.startswith(SKIP_PREFIX)]
    except OSError:
        names = list(catalog)
    return [identity("/dev/" + n, root, catalog) for n in sorted(names)]


def resolve(uuid, root="/"):
    """UUID → 当前设备节点。找不到返回空串。"""
    if not uuid:
        return ""
    if uuid.startswith("weak:"):
        name = uuid[5:]
        p = "/dev/" + name
        ok = os.path.exists(p) or os.path.isdir(os.path.join(root, "sys/block", name))
        return p if ok else ""
    if uuid.startswith("file:"):
        return ""
    if uuid.startswith("by-id:"):
        p = os.path.join(root, "dev/disk/by-id", uuid[6:])
        # lexists：链接本身存在即算，目标节点是否在位由调用方再判断
        if not os.path.lexists(p):
            return ""
        return "/dev/" + os.path.basename(os.path.realpath(p))
    for ident in all_identities(root):
        if uuid == ident["uuid"] or uuid in ident["aliases"]:
            return ident["device"]
    return ""


def uuid_tag(uuid, length=16):
    """UUID 的文件名安全形态，用于文件名后缀。"""
    s = _sanitize(str(uuid or "").split(":", 1)[-1])
    return s[:length] or "unknown"


def short(uuid):
    """界面上显示用的短标识：保留可辨认的尾部。"""
    s = str(uuid or "")
    body = s.split(":", 1)[-1] if ":" in s else s
    return body if len(body) <= 18 else body[:15] + "…"


# --------------------------------------------------------------------------- 记录归属

def match(rec, ident):
    """已落盘记录与当前盘是否同一块。

    返回 (level, note)：
        "uuid"    UUID 命中，最强
        "serial"  序列号命中（旧记录没有 uuid 字段时的主路径）
        "wwn"     WWN 命中
        "name"    仅 /dev/sdX 同名 —— 可能已经是另一块盘，调用方应向用户提示
        None      明确不是同一块盘
    """
    rec = rec or {}
    ru = (rec.get("uuid") or "").strip()
    if ru and (ru == ident["uuid"] or ru in ident["aliases"]):
        return "uuid", "UUID 一致（%s）" % ru
    rs = (rec.get("serial") or "").strip()
    if rs and rs.lower() not in ("", "unknown", "n/a"):
        if rs == ident["serial"]:
            return "serial", "序列号一致（%s）" % rs
        if len(rs) >= 6 and any(rs in b for b in ident["by_ids"]):
            return "serial", "序列号出现在 by-id 中（%s）" % rs
        return None, "序列号不符（记录 %s）" % rs
    rw = (rec.get("wwn") or "").strip()
    if rw and rw == ident["wwn"]:
        return "wwn", "WWN 一致（%s）" % rw
    old = os.path.basename((rec.get("device") or "").strip())
    if old and old == ident["name"]:
        cap = rec.get("capacity_bytes") or (rec.get("snapshot") or {}).get("capacity_bytes")
        if cap and ident["capacity_bytes"] and int(cap) != int(ident["capacity_bytes"]):
            return None, "同名但容量不同（记录 %s）" % cap
        return "name", "仅 /dev/%s 同名，无法确认是同一块盘" % old
    return None, "不匹配"


def stamp(rec, ident):
    """把稳定身份写进记录（原地更新并返回），供写入与迁移共用。"""
    rec = rec if rec is not None else {}
    rec["uuid"] = ident["uuid"]
    if ident.get("by_id"):
        rec["by_id"] = ident["by_id"]
    if ident.get("serial"):
        rec["serial"] = ident["serial"]
    if ident.get("wwn"):
        rec["wwn"] = ident["wwn"]
    if ident.get("model") and ident["model"] != "unknown":
        rec["model"] = ident["model"]
    if ident.get("device") and not ident.get("file"):
        # 只作"最后一次见到"的参考，归属判断不看它
        rec["device"] = ident["device"]
    return rec


def describe(ident):
    bits = [ident["device"] or "(未接入)"]
    if ident.get("serial"):
        bits.append("序列 " + ident["serial"])
    elif ident.get("wwn"):
        bits.append("WWN " + ident["wwn"])
    elif ident.get("by_id"):
        bits.append(ident["by_id"])
    else:
        bits.append("无固件标识（只能按插槽名识别）")
    return " · ".join(bits)
