#!/usr/bin/env python3
"""
机械硬盘评估工具：SMART 取证 → 五层定位 → 趋势判定 → 处置定级。

用法:
  sudo python3 hdd_assess.py assess /dev/sdb \
      --data-value rebuildable --baseline old-assessment.json

  python3 hdd_assess.py report assessment.json

设计原则：
  1. 全程只读，不对磁盘发任何写命令
  2. 证据优先于猜测：结论必须来自 SMART / 错误日志 / 用户输入的症状
  3. 趋势优先于单次读数：有 baseline 才判定 stable/growing，否则标记 unknown
  4. 输出 JSON 供 hdd_repair.py 消费，同时输出人读的 Markdown
"""

import argparse
import datetime
import json
import os
import re
import shutil
import stat
import subprocess
import sys

ATTR_NAMES = {
    1: "Read_Error_Rate", 5: "Reallocated_Sector_Ct", 7: "Seek_Error_Rate",
    9: "Power_On_Hours", 10: "Spin_Retry_Count", 12: "Power_Cycle_Count",
    191: "G-Sense_Error_Rate", 192: "Power-Off_Retract_Count",
    193: "Load_Cycle_Count", 194: "Temperature_Celsius",
    196: "Reallocated_Event_Count", 197: "Current_Pending_Sector",
    198: "Offline_Uncorrectable", 199: "UDMA_CRC_Error_Count",
    220: "Disk_Shift",
}

# 趋势比较时关注的计数器
TREND_IDS = [5, 196, 197, 198, 199, 10, 191, 220]

SYMPTOM_LAYER = {
    "not_detected": ((1, 2), "不识别 / 容量异常"),
    "crc": ((1,), "拷贝报 CRC / 随机掉盘"),
    "no_spin": ((1, 5), "通电不起 / 电机不转"),
    "slow_read": ((4,), "目录卡死 / 读速骤降"),
    "fs_error": ((3,), "文件系统报错 / 乱码"),
    "clicking": ((5,), "咔哒声 / 重复起转"),
    "hot": ((1,), "温度过高"),
    "slow_general": ((3, 5), "读写正常但变慢"),
}

LAYER_NAMES = {
    1: "连接与供电层", 2: "固件与分区层", 3: "文件系统逻辑层",
    4: "介质坏道层", 5: "机械结构层",
}


def die(msg):
    sys.exit("错误: " + msg)


def sh(cmd):
    env = os.environ.copy()
    env["LC_ALL"] = "C"          # 强制英文输出，避免多语言解析失败
    return subprocess.run(cmd, text=True, stdout=subprocess.PIPE,
                          stderr=subprocess.PIPE, env=env)


def check_dev(dev):
    if not os.path.exists(dev):
        die(f"{dev} 不存在。请在宿主机真实终端运行。")
    if not stat.S_ISBLK(os.stat(dev).st_mode):
        die(f"{dev} 不是块设备")
    for line in open("/proc/mounts"):
        if line.split()[0].startswith(dev):
            die(f"{dev} 已挂载，评估前请先卸载（只读评估也不需要挂载）")
    if not shutil.which("smartctl"):
        die("缺少 smartctl，请安装 smartmontools")
    r = sh(["smartctl", "-a", dev])
    if "SMART support is: Unavailable" in r.stdout:
        die("该设备不提供 SMART（可能是 USB 桥接未透传），换直连 SATA 再测")
    return r.stdout


def parse_header(text):
    out = {}
    patterns = {
        "model": r"^Device Model:\s*(.+)$",
        "serial": r"^Serial Number:\s*(.+)$",
        "firmware": r"^Firmware Version:\s*(.+)$",
        "capacity": r"^User Capacity:\s*(.+)$",
        "sectors": r"^Sector Sizes:\s*(.+)$",
    }
    for key, pat in patterns.items():
        m = re.search(pat, text, re.M)
        if m:
            out[key] = m.group(1).strip()
    m = re.search(r"SMART overall-health self-assessment test result:\s*(\S+)", text)
    out["health"] = m.group(1) if m else "unknown"
    m = re.search(r"ATA Error Count:\s*(\d+)", text)
    out["ata_error_count"] = int(m.group(1)) if m else 0
    return out


def parse_attrs(text):
    attrs = {}
    pat = re.compile(
        r"^\s*(\d+)\s+(\S+)\s+0x[0-9A-Fa-f]+\s+\d+\s+\d+\s+\d+\s+"
        r"\S+\s+\S+\s+\S+\s+(.+)$"
    )
    for line in text.splitlines():
        m = pat.match(line)
        if not m:
            continue
        aid = int(m.group(1))
        raw = m.group(3).strip().split()[0]
        try:
            raw_val = int(raw)
        except ValueError:
            continue
        attrs[aid] = {
            "name": m.group(2),
            "raw": raw_val,
            "label": ATTR_NAMES.get(aid, m.group(2)),
        }
    return attrs


def parse_errors(text):
    errs = []
    lifetimes = {}
    for line in text.splitlines():
        m = re.search(r"Error (\d+) occurred at disk power-on lifetime: (\d+) hours", line)
        if m:
            lifetimes[int(m.group(1))] = int(m.group(2))
        m = re.search(r"Error: (\w+)\s+(\d+) sectors at LBA = 0x([0-9a-fA-F]+) = (\d+)", line)
        if m:
            errs.append({
                "type": m.group(1),
                "sectors": int(m.group(2)),
                "lba": int(m.group(4)),
            })
    for e in errs:
        e["power_on_hours"] = None
    return errs, lifetimes


def judge_trend(attrs, baseline):
    if not baseline:
        return "unknown", ["无 baseline，无法判定趋势；建议 2-4 周后复测对比"]
    prev = baseline.get("attributes", {})
    grew = []
    for aid in TREND_IDS:
        cur = attrs.get(aid, {}).get("raw", 0)
        old = prev.get(str(aid), {}).get("raw", 0)
        if cur > old:
            grew.append(f"{ATTR_NAMES.get(aid, aid)} {old} → {cur}")
    if grew:
        return "growing", grew
    return "stable", ["关键计数器与 baseline 持平"]


def collect_flags(attrs, errs, symptoms, health):
    flags = []

    def add(layer, sev, evidence, action):
        flags.append({"layer": layer, "layer_name": LAYER_NAMES[layer],
                      "severity": sev, "evidence": evidence, "action": action})

    def raw(aid):
        return attrs.get(aid, {}).get("raw", 0)

    if health == "FAILED":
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
    unc = [e for e in errs if e["type"] == "UNC"]
    if unc:
        lbs = ", ".join(str(e["lba"]) for e in unc[:6])
        add(4, "critical", f"错误日志含 {len(unc)} 条 UNC，LBA: {lbs}", "物理介质损伤，不可软件修复")

    for s in symptoms or []:
        if s not in SYMPTOM_LAYER:
            continue
        layers, desc = SYMPTOM_LAYER[s]
        for layer in layers:
            add(layer, "reported", f"用户报告症状: {desc}", f"按{LAYER_NAMES[layer]}排查")
    return flags


def decide(trend, data_value, flags):
    if trend == "growing" and data_value == "unique":
        return "stop_power", "停止上电，ddrescue 镜像或专业恢复"
    if trend == "growing":
        return "retire_soon", "尽快退役：可继续读，停止写入，备份后迁移"
    if trend == "stable" and data_value == "unique":
        return "migrate", "迁移到健康盘，不要赌稳定期"
    if trend == "stable":
        return "limited_cold", "限用冷备：双副本 + SHA-256 定期校验"
    critical = [f for f in flags if f["severity"] == "critical"]
    if critical and data_value == "unique":
        return "migrate", "虽趋势未知，但存在严重证据且数据唯一：先迁移"
    return "need_baseline", "先建基线，2-4 周后复测再定级"


def render_md(a):
    lines = [
        f"# 硬盘评估：{a.get('device')}",
        "",
        f"- 时间：{a['time']}",
        f"- 型号：{a.get('model', 'unknown')}  固件：{a.get('firmware', 'unknown')}  序列：{a.get('serial', 'unknown')}",
        f"- 容量：{a.get('capacity', 'unknown')}",
        f"- SMART 健康：{a.get('health')}   ATA 错误计数：{a.get('ata_error_count')}",
        f"- 趋势：**{a['trend']}**   数据价值：{a['data_value']}",
        f"- 定级：**{a['verdict']}** — {a['verdict_text']}",
        "",
        "## 关键计数器",
        "",
        "| SMART ID | 名称 | raw |",
        "|---|---|---|",
    ]
    for aid in sorted(a["attributes"].keys(), key=int):
        v = a["attributes"][aid]
        lines.append(f"| {aid} | {v['label']} | {v['raw']} |")
    lines += ["", "## 分层问题清单", "", "| 层 | 严重度 | 证据 | 处置 |", "|---|---|---|---|"]
    for f in a["flags"]:
        lines.append(f"| {f['layer_name']} | {f['severity']} | {f['evidence']} | {f['action']} |")
    lines += ["", "## 趋势说明", ""]
    lines += [f"- {t}" for t in a["trend_notes"]]
    lines += ["", "## 错误日志 LBA（强制隔离候选）", ""]
    if a["error_lbas"]:
        lines.append(", ".join(str(e["lba"]) for e in a["error_lbas"]))
    else:
        lines.append("无")
    lines += ["", "## 建议动作", ""]
    for i, act in enumerate(a["actions"], 1):
        lines.append(f"{i}. {act}")
    return "\n".join(lines) + "\n"


def cmd_assess(args):
    text = check_dev(args.dev)
    header = parse_header(text)
    attrs = parse_attrs(text)
    errs, lifetimes = parse_errors(text)
    trend, notes = judge_trend(attrs, None)
    if args.baseline:
        with open(args.baseline) as f:
            baseline = json.load(f)
        trend, notes = judge_trend(attrs, baseline)
    flags = collect_flags(attrs, errs, args.symptom, header["health"])
    verdict, verdict_text = decide(trend, args.data_value, flags)
    actions = {
        "stop_power": ["不要反复上电", "用 ddrescue 做位镜像", "送专业恢复或只取可重建数据"],
        "retire_soon": ["立即备份到健康盘", "停止向该盘写入", "评估分区隔离后限用或直接退役"],
        "migrate": ["用 ddrescue 迁移到健康盘", "校验 SHA-256", "旧盘退役"],
        "limited_cold": ["可选：分区隔离坏区", "只放可重建素材", "双副本 + 6-12 个月校验"],
        "need_baseline": ["保存本次为 baseline", "2-4 周后复测", "对比 05/C5/C6/C7 再定级"],
    }[verdict]
    a = {
        "time": datetime.datetime.now().isoformat(timespec="seconds"),
        "device": args.dev,
        **header,
        "attributes": attrs,
        "error_lbas": errs,
        "error_lifetimes": lifetimes,
        "trend": trend,
        "trend_notes": notes,
        "symptoms": args.symptom or [],
        "data_value": args.data_value,
        "flags": flags,
        "verdict": verdict,
        "verdict_text": verdict_text,
        "actions": actions,
    }
    with open(args.out, "w") as f:
        json.dump(a, f, ensure_ascii=False, indent=2)
    print(render_md(a))
    print(f"\nJSON 已保存: {args.out}")


def cmd_report(args):
    with open(args.json) as f:
        a = json.load(f)
    print(render_md(a))


def main():
    ap = argparse.ArgumentParser(description="机械硬盘评估（只读）")
    sub = ap.add_subparsers(dest="cmd")
    p1 = sub.add_parser("assess")
    p1.add_argument("dev")
    p1.add_argument("--data-value", choices=["rebuildable", "unique"], default="rebuildable")
    p1.add_argument("--baseline", help="上次评估生成的 JSON，用于趋势对比")
    p1.add_argument("--out", default="assessment.json")
    p1.add_argument("--symptom", nargs="*", choices=list(SYMPTOM_LAYER))
    p1.set_defaults(func=cmd_assess)
    p2 = sub.add_parser("report")
    p2.add_argument("json")
    p2.set_defaults(func=cmd_report)
    args = ap.parse_args()
    if not getattr(args, "func", None):
        ap.print_help()
        return
    args.func(args)


if __name__ == "__main__":
    main()
