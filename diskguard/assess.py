"""评估引擎：五层定位 → 趋势判定 → 处置定级。全程只读，不接触磁盘写入。"""

import datetime
from dataclasses import dataclass, field
from typing import Dict, List, Optional, Tuple

from .smart import Snapshot

TREND_IDS = [5, 196, 197, 198, 199, 10, 191, 220]

LAYER_NAMES = {
    1: "连接与供电层", 2: "固件与分区层", 3: "文件系统逻辑层",
    4: "介质坏道层", 5: "机械结构层",
}

SYMPTOMS = {
    "not_detected": ((1, 2), "不识别 / 容量异常"),
    "crc": ((1,), "拷贝报 CRC / 随机掉盘"),
    "no_spin": ((1, 5), "通电不起 / 电机不转"),
    "slow_read": ((4,), "目录卡死 / 读速骤降"),
    "fs_error": ((3,), "文件系统报错 / 乱码"),
    "clicking": ((5,), "咔哒声 / 重复起转"),
    "hot": ((1,), "温度过高"),
    "slow_general": ((3, 5), "读写正常但变慢"),
}

PLAN = {
    "stop_power": [
        "停止一切上电试探，有异响的盘不要再通电",
        "使用 repair backup 做 ddrescue 位镜像",
        "数据唯一时送专业恢复，不要自行低格或修复",
    ],
    "retire_soon": [
        "先备份到健康盘",
        "使用 repair isolate 扫描并隔离坏区",
        "数据迁出后停止写入，尽快退役",
    ],
    "migrate": [
        "使用 repair backup 做位镜像",
        "恢复到健康盘后校验 SHA-256",
        "旧盘退役",
    ],
    "limited_cold": [
        "可选：repair isolate 分区隔离坏区",
        "repair checksum 生成清单，存到另一块盘",
        "每 6-12 个月通电执行 repair verify，保持双副本",
    ],
    "need_baseline": [
        "保存本次 assessment.json 作为 baseline",
        "2-4 周后复测并传 --baseline",
        "对比 05/C5/C6/C7 后再定级",
    ],
}


@dataclass
class Finding:
    layer: int
    severity: str
    evidence: str
    action: str

    def to_dict(self):
        return {"layer": self.layer, "layer_name": LAYER_NAMES[self.layer],
                "severity": self.severity, "evidence": self.evidence,
                "action": self.action}


@dataclass
class Assessment:
    snapshot: Snapshot
    trend: str
    trend_notes: List[str]
    data_value: str
    symptoms: List[str]
    findings: List[Finding]
    verdict: str
    verdict_text: str
    actions: List[str]
    created_at: str = field(default_factory=lambda: datetime.datetime.now().isoformat(timespec="seconds"))

    def to_dict(self):
        return {
            "schema": "diskguard/assessment/1",
            "created_at": self.created_at,
            "snapshot": self.snapshot.to_dict(),
            "trend": self.trend,
            "trend_notes": self.trend_notes,
            "data_value": self.data_value,
            "symptoms": self.symptoms,
            "findings": [f.to_dict() for f in self.findings],
            "verdict": self.verdict,
            "verdict_text": self.verdict_text,
            "actions": self.actions,
        }

    @classmethod
    def from_dict(cls, d):
        return cls(
            Snapshot.from_dict(d["snapshot"]),
            d["trend"], d.get("trend_notes", []),
            d.get("data_value", "rebuildable"), d.get("symptoms", []),
            [Finding(f["layer"], f["severity"], f["evidence"], f["action"])
             for f in d.get("findings", [])],
            d["verdict"], d.get("verdict_text", ""), d.get("actions", []),
            d.get("created_at", ""),
        )


def same_device(cur: Snapshot, baseline: Snapshot) -> bool:
    """趋势对比必须锁定同一块盘，否则换盘后会得出错误的 stable/growing。

    优先比 uuid（换插槽不变）；uuid 形态不同（by-id ↔ serial）时，序列号能对上
    仍算同一块盘。uuid 都对不上且序列号不同的，直接拒绝，避免"同一插槽换了另一
    块盘"被当成同一块。
    """
    if cur.uuid and baseline.uuid and cur.uuid != baseline.uuid:
        return bool(cur.serial and cur.serial == baseline.serial)
    if cur.serial and baseline.serial and cur.serial != baseline.serial:
        return False
    if cur.model and baseline.model and cur.model != baseline.model:
        return False
    return True


def judge_trend(cur: Snapshot, baseline: Optional[Snapshot]) -> Tuple[str, List[str]]:
    if baseline is None:
        return "unknown", ["无 baseline，无法判定趋势；建议 2-4 周后复测对比"]
    if not same_device(cur, baseline):
        return ("unknown",
                [f"baseline 属于另一块盘（{baseline.model}/{baseline.serial}），拒绝跨盘对比"])
    grew = []
    for aid in TREND_IDS:
        a = cur.attributes.get(aid)
        b = baseline.attributes.get(aid)
        if a and b and a.raw > b.raw:
            grew.append(f"{a.label} {b.raw} → {a.raw} (+{a.raw - b.raw})")
    if grew:
        return "growing", grew
    return "stable", ["关键计数器与 baseline 持平"]


def collect_findings(s: Snapshot, symptoms: List[str]) -> List[Finding]:
    out = []

    def add(layer, sev, ev, act):
        out.append(Finding(layer, sev, ev, act))

    def raw(aid):
        a = s.attributes.get(aid)
        return a.raw if a else 0

    if s.health == "FAILED":
        add(4, "critical", "SMART 自检 FAILED", "立即备份，准备退役")
    if raw(5) > 0:
        add(4, "watch", f"05 重映射扇区 = {raw(5)}", "看趋势；稳定可限用，增长则退役")
    if raw(197) > 0:
        add(4, "critical", f"C5 待处理扇区 = {raw(197)}", "当前读不出，优先 ddrescue 备份")
    if raw(198) > 0:
        add(4, "critical", f"C6 不可纠正扇区 = {raw(198)}", "数据已损坏，退役")
    if raw(199) > 0:
        add(1, "watch", f"C7 UDMA CRC = {raw(199)}", "换 SATA 线或 USB 盒后再测，不要动盘内数据")
    if raw(10) > 0:
        add(5, "critical", f"0A Spin Retry = {raw(10)}", "机械/供电异常，避免反复上电")
    if raw(191) > 0 or raw(220) > 0:
        add(5, "watch", f"BF G-Sense={raw(191)}, DC Disk Shift={raw(220)}", "怀疑摔碰/机械应力")
    temp = raw(194)
    if temp and temp > 45:
        add(1, "watch", f"C2 温度 = {temp}°C", "改善散热")
    unc = [e for e in s.errors if e.type == "UNC"]
    if unc:
        lbs = ", ".join(str(e.lba) for e in unc[:6])
        add(4, "critical", f"错误日志含 {len(unc)} 条 UNC，LBA: {lbs}",
            "物理介质损伤，不可软件修复")

    for key in symptoms or []:
        if key not in SYMPTOMS:
            continue
        layers, desc = SYMPTOMS[key]
        for layer in layers:
            add(layer, "reported", f"用户报告症状: {desc}", f"按{LAYER_NAMES[layer]}排查")
    return out


def decide(trend, data_value, findings):
    if trend == "growing" and data_value == "unique":
        return "stop_power", "停止上电，ddrescue 镜像或专业恢复"
    if trend == "growing":
        return "retire_soon", "尽快退役：可继续读，停止写入，备份后迁移"
    if trend == "stable" and data_value == "unique":
        return "migrate", "迁移到健康盘，不要赌稳定期"
    if trend == "stable":
        return "limited_cold", "限用冷备：双副本 + SHA-256 定期校验"
    if any(f.severity == "critical" for f in findings) and data_value == "unique":
        return "migrate", "趋势未知但存在严重证据且数据唯一：先迁移"
    return "need_baseline", "先建基线，2-4 周后复测再定级"


def assess(snapshot, data_value="rebuildable", symptoms=None, baseline=None) -> Assessment:
    trend, notes = judge_trend(snapshot, baseline)
    findings = collect_findings(snapshot, symptoms or [])
    verdict, text = decide(trend, data_value, findings)
    return Assessment(snapshot, trend, notes, data_value, symptoms or [],
                      findings, verdict, text, PLAN[verdict])
