"""SMART 取证与解析（只读）。"""

import os
import re
import shutil
import subprocess
from dataclasses import dataclass, field
from typing import Dict, List, Optional

from .safety import die

LABELS = {
    1: "Read_Error_Rate", 5: "Reallocated_Sector_Ct", 7: "Seek_Error_Rate",
    9: "Power_On_Hours", 10: "Spin_Retry_Count", 12: "Power_Cycle_Count",
    191: "G-Sense_Error_Rate", 192: "Power-Off_Retract_Count",
    193: "Load_Cycle_Count", 194: "Temperature_Celsius",
    196: "Reallocated_Event_Count", 197: "Current_Pending_Sector",
    198: "Offline_Uncorrectable", 199: "UDMA_CRC_Error_Count",
    220: "Disk_Shift",
}


@dataclass
class Attribute:
    id: int
    name: str
    raw: int
    label: str = ""

    def to_dict(self):
        return {"id": self.id, "name": self.name, "raw": self.raw, "label": self.label}

    @classmethod
    def from_dict(cls, d):
        return cls(d["id"], d["name"], d["raw"], d.get("label", ""))


@dataclass
class SmartError:
    type: str
    sectors: int
    lba: int
    power_on_hours: Optional[int] = None

    def to_dict(self):
        return {"type": self.type, "sectors": self.sectors,
                "lba": self.lba, "power_on_hours": self.power_on_hours}

    @classmethod
    def from_dict(cls, d):
        return cls(d["type"], d["sectors"], d["lba"], d.get("power_on_hours"))


@dataclass
class Snapshot:
    device: str
    captured_at: str
    model: str = "unknown"
    firmware: str = "unknown"
    serial: str = "unknown"
    capacity: str = "unknown"
    sector_sizes: str = "unknown"
    health: str = "unknown"
    ata_error_count: int = 0
    attributes: Dict[int, Attribute] = field(default_factory=dict)
    errors: List[SmartError] = field(default_factory=list)
    error_lifetimes: Dict[int, int] = field(default_factory=dict)
    uuid: str = ""          # 稳定标识：serial:/wwn:/by-id:/weak:，见 identity.py

    def to_dict(self):
        return {
            "device": self.device,
            "uuid": self.uuid,
            "captured_at": self.captured_at,
            "model": self.model,
            "firmware": self.firmware,
            "serial": self.serial,
            "capacity": self.capacity,
            "sector_sizes": self.sector_sizes,
            "health": self.health,
            "ata_error_count": self.ata_error_count,
            "attributes": {str(k): v.to_dict() for k, v in self.attributes.items()},
            "errors": [e.to_dict() for e in self.errors],
            "error_lifetimes": {str(k): v for k, v in self.error_lifetimes.items()},
        }

    @classmethod
    def from_dict(cls, d):
        s = cls(d["device"], d.get("captured_at", ""))
        s.model = d.get("model", "unknown")
        s.firmware = d.get("firmware", "unknown")
        s.serial = d.get("serial", "unknown")
        s.capacity = d.get("capacity", "unknown")
        s.sector_sizes = d.get("sector_sizes", "unknown")
        s.health = d.get("health", "unknown")
        s.ata_error_count = d.get("ata_error_count", 0)
        s.attributes = {int(k): Attribute.from_dict(v)
                        for k, v in d.get("attributes", {}).items()}
        s.errors = [SmartError.from_dict(e) for e in d.get("errors", [])]
        s.error_lifetimes = {int(k): v for k, v in d.get("error_lifetimes", {}).items()}
        s.uuid = d.get("uuid", "")
        return s


def smartctl(dev, flag="-a", dev_type=None):
    """dev_type 用于 USB 桥接常见的 -d sat / -d sat,auto 场景。"""
    if not shutil.which("smartctl"):
        die("缺少 smartctl，请安装 smartmontools")
    env = os.environ.copy()
    env["LC_ALL"] = "C"
    cmd = ["smartctl"]
    if dev_type:
        cmd += ["-d", dev_type]
    if isinstance(flag, (list, tuple)):
        cmd += [str(x) for x in flag]
    else:
        cmd += [flag]
    cmd += [dev]
    p = subprocess.run(cmd, text=True,
                       stdout=subprocess.PIPE, stderr=subprocess.PIPE, env=env)
    if "SMART support is: Unavailable" in p.stdout:
        die("设备不提供 SMART（USB 桥接可能未透传）；试 --device-type sat 或直连 SATA")
    return p.stdout


def _one(pattern, text, default="unknown"):
    m = re.search(pattern, text, re.M)
    return m.group(1).strip() if m else default


def parse(text, device, captured_at):
    s = Snapshot(device, captured_at)
    s.model = _one(r"^Device Model:\s*(.+)$", text)
    s.firmware = _one(r"^Firmware Version:\s*(.+)$", text)
    s.serial = _one(r"^Serial Number:\s*(.+)$", text)
    s.capacity = _one(r"^User Capacity:\s*(.+)$", text)
    s.sector_sizes = _one(r"^Sector Sizes:\s*(.+)$", text)
    s.health = _one(r"SMART overall-health self-assessment test result:\s*(\S+)", text)
    m = re.search(r"ATA Error Count:\s*(\d+)", text)
    s.ata_error_count = int(m.group(1)) if m else 0

    pat = re.compile(
        r"^\s*(\d+)\s+(\S+)\s+0x[0-9A-Fa-f]+\s+\d+\s+\d+\s+\d+\s+"
        r"\S+\s+\S+\s+\S+\s+(.+)$"
    )
    for line in text.splitlines():
        m = pat.match(line)
        if not m:
            continue
        try:
            raw = int(m.group(3).strip().split()[0])
        except ValueError:
            continue
        aid = int(m.group(1))
        s.attributes[aid] = Attribute(aid, m.group(2), raw, LABELS.get(aid, m.group(2)))

    for line in text.splitlines():
        m = re.search(r"Error (\d+) occurred at disk power-on lifetime: (\d+) hours", line)
        if m:
            s.error_lifetimes[int(m.group(1))] = int(m.group(2))
        m = re.search(r"Error: (\w+)\s+(\d+) sectors at LBA = 0x[0-9a-fA-F]+ = (\d+)", line)
        if m:
            s.errors.append(SmartError(m.group(1), int(m.group(2)), int(m.group(3))))
    return s


def capture(device, captured_at, dev_type=None):
    s = parse(smartctl(device, "-a", dev_type), device, captured_at)
    # 序列号以 lsblk/sysfs 的稳定标识为准：SMART 里有少数桥接会返回空或
    # 错误序列号，而记录归属完全依赖它。
    try:
        from . import identity as devid
        ident = devid.identity(device)
        s.uuid = ident["uuid"]
        if ident["serial"] and (s.serial in ("", "unknown") or not s.serial):
            s.serial = ident["serial"]
    except Exception:
        pass
    return s
