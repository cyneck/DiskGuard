"""评估报告渲染（Markdown）。"""

from .assess import Assessment
from .safety import RED_LINE_ADVICE


def render(a: Assessment) -> str:
    s = a.snapshot
    lines = [
        f"# 硬盘评估：{s.device}",
        "",
        f"- 采集时间：{s.captured_at}",
        f"- 型号：{s.model}　固件：{s.firmware}　序列：{s.serial}",
        f"- 容量：{s.capacity}　扇区：{s.sector_sizes}",
        f"- SMART 健康：**{s.health}**　ATA 错误计数：{s.ata_error_count}",
        f"- 趋势：**{a.trend}**　数据价值：{a.data_value}",
        f"- 定级：**{a.verdict}** — {a.verdict_text}",
        "",
        "## 关键计数器", "",
        "| ID | 名称 | raw |", "|---|---|---|",
    ]
    for aid in sorted(s.attributes):
        attr = s.attributes[aid]
        lines.append(f"| {aid} | {attr.label} | {attr.raw} |")
    lines += ["", "## 分层问题清单", "", "| 层 | 严重度 | 证据 | 处置 |", "|---|---|---|---|"]
    for f in a.findings:
        lines.append(f"| 层 {f.layer} | {f.severity} | {f.evidence} | {f.action} |")
    lines += ["", "## 趋势说明", ""]
    lines += [f"- {n}" for n in a.trend_notes]
    lines += ["", "## 错误日志 LBA（隔离候选）", ""]
    lbs = sorted({e.lba for e in s.errors})
    lines.append(", ".join(str(x) for x in lbs) if lbs else "无")
    lines += ["", "## 建议动作", ""]
    lines += [f"{i}. {x}" for i, x in enumerate(a.actions, 1)]
    lines += ["", "## 红线", ""]
    lines += [f"- {x}" for x in RED_LINE_ADVICE]
    return "\n".join(lines) + "\n"
