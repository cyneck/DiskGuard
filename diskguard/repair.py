"""修复/缓解动作注册表与编排。所有写入动作由 Executor 控制，默认 DRY-RUN。"""

import datetime
import json
import os
import re
import subprocess
from dataclasses import dataclass
from typing import Callable, Dict, List, Optional

from . import identity as devid
from . import isolation
from .assess import Assessment
from .safety import Executor, audit, die, preflight, require_root
from .smart import smartctl

PLAN_FOR = {
    "stop_power": ["backup", "retire"],
    "retire_soon": ["backup", "isolate", "retire"],
    "migrate": ["backup"],
    "limited_cold": ["isolate", "checksum", "verify"],
    "need_baseline": [],
}

STRATEGIES = {
    "isolate": "分区级软屏蔽：坏区留成未分配空间，可用分区自动收敛到上限内",
    "single-ext4": "单分区 + ext4 坏块表：容量全用，只屏蔽已知坏块",
    "single-raw": "单分区，不做任何屏蔽：完全依赖固件重映射（不推荐）",
}

# 文件系统注册表。只有 ext4 支持把坏块写进文件系统（mke2fs -l），
# 其余文件系统没有坏块表机制，只能走分区级软屏蔽（坏区留未分配）。
FILESYSTEMS = {
    "ext4": {"name": "ext4", "badblocks": True, "min_mib": 16, "label_max": 16,
             "blocks": [1024, 2048, 4096], "block_note": "块大小可选 1K / 2K / 4K",
             "desc": "Linux 默认；支持坏块表，已知坏块写入坏块 inode"},
    "xfs": {"name": "xfs", "badblocks": False, "min_mib": 300, "label_max": 12,
            "blocks": [4096], "block_note": "块大小固定 4K",
            "desc": "大文件友好；无坏块表，必须靠分区软屏蔽"},
    "btrfs": {"name": "btrfs", "badblocks": False, "min_mib": 114, "label_max": 255,
              "blocks": [], "block_note": "扇区/节点大小由 mkfs 自动决定",
              "desc": "快照/校验强；无坏块表且对坏块敏感"},
    "ntfs": {"name": "ntfs", "badblocks": False, "min_mib": 16, "label_max": 32,
             "blocks": [4096], "block_note": "簇大小固定 4K",
             "desc": "Windows / 影音播放器兼容；无坏块表"},
    "exfat": {"name": "exfat", "badblocks": False, "min_mib": 16, "label_max": 11,
              "blocks": [], "block_note": "簇大小由 mkfs 自动决定",
              "desc": "跨平台大文件（相机/播放机通用）；无坏块表"},
    "vfat": {"name": "vfat", "badblocks": False, "min_mib": 16, "label_max": 11,
             "blocks": [], "block_note": "簇大小由 mkfs 自动决定",
             "desc": "兼容性最好，单文件 4 GiB 上限；无坏块表"},
}
DEFAULT_FS = "ext4"
LABEL_RE = re.compile(r"^[A-Za-z0-9._-]+$")


def fs_info(fs):
    fs = (fs or DEFAULT_FS).strip().lower()
    if fs not in FILESYSTEMS:
        die(f"不支持的文件系统: {fs}（可选 {', '.join(FILESYSTEMS)}）")
    return FILESYSTEMS[fs]


def strategies_for(fs):
    """当前文件系统可用的策略。非 ext4 没有坏块表，只能分区软屏蔽。"""
    out = {"isolate": STRATEGIES["isolate"]}
    if fs_info(fs)["badblocks"]:
        out["single-ext4"] = STRATEGIES["single-ext4"]
    out["single-raw"] = STRATEGIES["single-raw"]
    return out


def validate_label(fs, label):
    """校验卷标长度与字符集，避免 mkfs 静默截断或直接报错。

    vfat/exfat 的卷标限制最严（11 字符），xfs 12，ext4 16；
    统一只允许字母数字与 . _ -，避免空格/中文在不同 mkfs 上行为不一致。
    """
    info = fs_info(fs)
    lab = str(label or "").strip()
    if not lab:
        return ""
    if len(lab) > info["label_max"]:
        die(f"卷标过长：{info['name']} 最多 {info['label_max']} 个字符（当前 {len(lab)}）")
    if not LABEL_RE.match(lab):
        die("卷标只能包含字母、数字、点、下划线、连字符")
    return lab


def validate_block_size(fs, block):
    """只有 ext4/xfs/ntfs 的块（簇）大小可配，其余文件系统固定。"""
    info = fs_info(fs)
    allowed = info.get("blocks") or []
    block = int(block or 4096)
    if allowed and block not in allowed:
        die(f"{info['name']} 不支持块大小 {block}（可选 {', '.join(map(str, allowed))}）")
    return block


def mkfs_command(fs, part, block=4096, label=None, bad_file=None):
    """按文件系统生成格式化命令。不支持坏块表的文件系统会忽略 bad_file。"""
    info = fs_info(fs)
    label = validate_label(fs, label)
    fs = info["name"]
    if fs == "ext4":
        cmd = ["mke2fs", "-F", "-t", "ext4", "-b", str(block)]
        if label:
            cmd += ["-L", label]
        if bad_file:
            cmd += ["-l", os.path.abspath(bad_file)]
    elif fs == "xfs":
        cmd = ["mkfs.xfs", "-f", "-b", f"size={block}"]
        if label:
            cmd += ["-L", label]
    elif fs == "btrfs":
        cmd = ["mkfs.btrfs", "-f"]
        if label:
            cmd += ["-L", label]
    elif fs == "ntfs":
        # mkfs.ntfs 不加 -f 会整卷写零并做坏道检查，870 GiB 要跑一个多小时；
        # 坏块已由分区软屏蔽隔离，这里用快速格式化（与 Windows 快格等价）。
        cmd = ["mkfs.ntfs", "-f", "-F", "-c", str(block)]
        if label:
            cmd += ["-L", label]
    elif fs == "exfat":
        cmd = ["mkfs.exfat"]
        if label:
            cmd += ["-L", label]
    elif fs == "vfat":
        cmd = ["mkfs.vfat"]
        if label:
            cmd += ["-n", label.upper()]
    else:
        die(f"不支持的文件系统: {fs}")
    cmd.append(part)
    return cmd


def normalize_isolated(ranges, total):
    """把用户给定的软屏蔽区规范化为 1 MiB 对齐、已合并的区间列表。"""
    from . import cluster
    out = []
    for r in ranges or []:
        try:
            s, e = int(r[0]), int(r[1])
        except (TypeError, IndexError, ValueError):
            die(f"软屏蔽区格式错误: {r}（应为 [start, end]）")
        s = max(0, min(s, total - 1))
        e = max(0, min(e, total - 1))
        if e < s:
            continue
        s2 = s // isolation.ALIGN * isolation.ALIGN
        e2 = min(total - 1, (e // isolation.ALIGN + 1) * isolation.ALIGN - 1)
        if e2 <= s2:
            continue
        out.append([s2, e2])
    return [list(x) for x in cluster.merge_ranges(out)]


def build_fix_plan(dev, strategy, blocks, total, block_size=4096, label="cold",
                   fs=DEFAULT_FS, max_parts=None, custom_isolated=None):
    """按修复策略生成 GPT 计划。

    custom_isolated 是用户在可视化里手工拖出来的软屏蔽区（LBA 区间）。
    一旦给出就以此为准，但必须同时满足：所有坏块被覆盖、可用分区数不超过
    max_parts；否则直接拒绝，避免把坏块留在可分配区里。
    """
    from . import cluster
    # 产品硬约束：可用分区最多 2 个。即使调用方传更大也按上限收束。
    limit = max(1, min(int(max_parts or isolation.MAX_PARTS), isolation.MAX_PARTS))
    info = fs_info(fs)
    if strategy not in strategies_for(fs):
        die(f"文件系统 {info['name']} 不支持策略 {strategy}"
            f"（可用 {', '.join(strategies_for(fs))}）")
    label = validate_label(fs, label)
    block_size = validate_block_size(fs, block_size)
    blocks = sorted(set(int(b) for b in blocks))
    bad_valid = [b for b in blocks if 0 <= b < total]
    layout = {}
    if strategy == "isolate":
        if custom_isolated:
            isolated = normalize_isolated(custom_isolated, total)
            uncovered = cluster.uncovered_blocks(bad_valid, isolated)
            if uncovered:
                die(f"自定义屏蔽区未覆盖 {len(uncovered)} 个坏块"
                    f"（如 LBA {', '.join(str(x) for x in uncovered[:5])}），请扩大边界")
            spans = cluster.spans_for(isolated, total, isolation.ALIGN,
                                      isolation.MIN_SPAN)
            if len(spans) > limit:
                die(f"当前可用分区 {len(spans)} 个，超过上限 {limit}，请合并屏蔽区")
            layout = {"source": "manual", "merges": [], "uncovered": []}
        else:
            auto = cluster.auto_isolation(bad_valid, total, max_parts=limit,
                                          margin=isolation.MARGIN,
                                          align=isolation.ALIGN,
                                          min_span=isolation.MIN_SPAN)
            isolated = [tuple(x) for x in auto["ranges"]]
            spans = [tuple(x) for x in auto["spans"]]
            if auto["uncovered"]:
                die(f"自动聚类仍有 {len(auto['uncovered'])} 个坏块未覆盖，"
                    "请手工指定屏蔽区")
            layout = {"source": "auto", "merges": auto["merges"],
                      "uncovered": auto["uncovered"],
                      "params": auto["params"], "quality": auto["quality"]}
        if not spans:
            die("没有足够大的连续好区可建分区，建议退役该盘")
    else:
        isolated = []
        spans = [(isolation.ALIGN, total - isolation.ALIGN - 1)]
        layout = {"source": "single", "merges": [], "uncovered": []}
    return {
        "schema": "diskguard/partition-plan/1",
        "created_at": datetime.datetime.now().isoformat(timespec="seconds"),
        "device": dev,
        # 写盘前按 uuid 复核：方案生成后换过插槽，名字会变，盘可能也换了
        "uuid": devid.identity(dev)["uuid"],
        "total_sectors": total,
        "bad_count": len(blocks),
        "isolated": [list(x) for x in isolated],
        "spans": [list(x) for x in spans],
        "method": strategy,
        "strategy": strategy,
        "filesystem": info["name"],
        "badblocks_table": bool(info["badblocks"] and strategy == "single-ext4"),
        "max_parts": limit,
        "layout": layout,
        "block_size": block_size,
        "label": label,
        "bad_lbas": blocks,
    }


def save_fix_plan(plan, path):
    with open(path, "w") as f:
        json.dump(plan, f, ensure_ascii=False, indent=2)
    print(f"方案已保存: {path}")


def badblocks_to_fs_blocks(blocks, partition_start=2048, fs_block=4096):
    """把 512B LBA 换算成分区内相对文件系统块号（mke2fs -l 口径）。"""
    ratio = max(1, int(fs_block) // 512)
    return sorted({(int(b) - partition_start) // ratio
                   for b in blocks if int(b) >= partition_start})


def write_badblocks_file(blocks, path, partition_start=2048, fs_block=4096):
    vals = badblocks_to_fs_blocks(blocks, partition_start, fs_block)
    with open(path, "w") as f:
        for v in vals:
            f.write(str(v) + "\n")
    return vals


@dataclass
class Context:
    target: Optional[str] = None
    partition: Optional[str] = None
    directory: Optional[str] = None
    checkfile: Optional[str] = None
    bad_file: Optional[str] = None
    plan_file: Optional[str] = None
    strategy: Optional[str] = None
    block: Optional[int] = None
    label: Optional[str] = None
    extra_bad: Optional[List[int]] = None
    fs: Optional[str] = None
    max_parts: Optional[int] = None
    custom_isolated: Optional[List[List[int]]] = None


@dataclass
class Action:
    name: str
    desc: str
    write: bool
    root: bool
    handler: Callable[[str, Context, Executor, Assessment], None]


def _require(ctx, key, action):
    val = getattr(ctx, key)
    if not val:
        print(f"  跳过 {action}: 缺少 --{key.replace('_', '-')} 参数，请手动执行")
        return None
    return val


def a_link_check(dev, ctx, ex, a):
    if not ex.apply:
        ex.run(["smartctl", "-A", dev], "只读读取 SMART 属性")
        return
    require_root()
    print(smartctl(dev, "-A"))
    print("C7 UDMA CRC 若增长，换 SATA 线 / USB 盒 / 直连主板，不要动盘内数据。")


def a_backup(dev, ctx, ex, a):
    target = _require(ctx, "target", "backup")
    if not target:
        return
    if ex.apply:
        if not __import__("shutil").which("ddrescue"):
            die("缺少 ddrescue，请安装 gddrescue")
        preflight(dev, need_root=True)
    target = os.path.abspath(target)
    if not os.path.isdir(os.path.dirname(target)):
        die(f"目标目录不存在: {os.path.dirname(target)}")
    mapfile = target + ".map"
    ex.run(["ddrescue", "-f", "-n", dev, target, mapfile],
           "第一轮：只读快速拷贝，跳过坏区", write=True)
    ex.run(["ddrescue", "-d", "-r3", dev, target, mapfile],
           "第二轮：坏区有限重试（可能很慢）", write=True,
           danger=True, phrase="YES")


def partition_for(dev):
    """NVMe / eMMC / md 的分区名是 p1，SATA/SCSI 是 1。"""
    base = os.path.basename(dev)
    if base.startswith(("nvme", "mmcblk", "md")):
        return dev + "p1"
    return dev + "1"


def partition_list(dev, count):
    """按分区数量生成设备名列表，如 /dev/sdb1、/dev/sdb2 或 /dev/nvme0n1p1..pN。"""
    first = partition_for(dev)
    prefix = first.rstrip("0123456789")
    return [f"{prefix}{i}" for i in range(1, max(1, int(count)) + 1)]


def fs_type(part):
    try:
        p = subprocess.run(["blkid", "-o", "value", "-s", "TYPE", part],
                           text=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        return p.stdout.strip()
    except Exception:
        return ""


def a_fsck_readonly(dev, ctx, ex, a):
    part = ctx.partition or partition_for(dev)
    fstype = fs_type(part) or (ctx.fs or DEFAULT_FS)
    check = fsck_readonly_command(fstype, part)
    if not check:
        ex.note(f"{fstype} 没有安全的只读检查工具，跳过（不要用写入式修复）")
        return
    if ex.apply:
        preflight(part, need_root=True)
    ex.run(check, "只读文件系统检查")


def a_fsck_fix(dev, ctx, ex, a):
    part = ctx.partition or partition_for(dev)
    fstype = fs_type(part)
    if fstype in ("xfs", "btrfs"):
        die(f"{fstype} 不适用 fsck -y，请手动评估 "
            + ("xfs_repair -L" if fstype == "xfs" else "btrfs check --repair"))
    if ex.apply:
        preflight(part, need_root=True)
    ex.run(["fsck", "-y", part], "写入式文件系统修复", write=True,
           danger=True, phrase="DESTROY")
    ex.run(["fsck", "-n", part], "复检")


def _launcher():
    return os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                        "diskguard.py")


def a_isolate(dev, ctx, ex, a):
    extra = sorted({e.lba for e in a.snapshot.errors})
    tag = isolation.device_tag(dev)
    bad_file = ctx.bad_file or f"badblocks_{tag}.txt"
    plan_file = ctx.plan_file or f"plan_{tag}.json"
    if not ex.apply:
        cmd = ["python3", _launcher(), "scan", dev,
               "--bad-file", bad_file, "--plan-file", plan_file]
        if extra:
            cmd += ["--extra-bad"] + [str(x) for x in extra]
        ex.run(cmd, "只读坏块扫描并生成隔离方案")
        return
    blocks = isolation.read_bad_file(bad_file) if os.path.exists(bad_file) else []
    if not blocks:
        blocks = isolation.scan_resumable(dev, bad_file, extra_bad=extra)
    else:
        blocks = sorted(set(blocks + extra))
    total = isolation.total_sectors(dev)
    info = isolation.isolation_with_info(blocks, total, max_parts=ctx.max_parts)
    isolated = [tuple(x) for x in info["ranges"]]
    spans = [tuple(x) for x in info["spans"]]
    if not spans:
        die("没有足够大的连续好区可建分区，建议退役该盘")
    isolation.show_plan(dev, total, len(blocks), isolated, spans)
    isolation.save_plan(dev, total, len(blocks), isolated, spans, plan_file,
                        extra={"layout": {"source": "auto",
                                          "merges": info["merges"],
                                          "params": info["params"],
                                          "quality": info["quality"]}})


def a_isolate_apply(dev, ctx, ex, a):
    if not ex.apply:
        ex.run(["python3", _launcher(), "scan", dev, "--apply"],
               "按已保存方案写入 GPT 分区表", write=True)
        return
    plan_file = ctx.plan_file or f"plan_{isolation.device_tag(dev)}.json"
    plan = isolation.load_plan(plan_file)
    isolation.apply(dev, plan, ex)


def a_apply_plan(dev, ctx, ex, a):
    plan_file = ctx.plan_file or f"plan_{isolation.device_tag(dev)}.json"
    plan = isolation.load_plan(plan_file)
    isolation.apply(dev, plan, ex)


FSCK_READONLY = {
    "ext4": ["fsck", "-n"],
    "xfs": ["xfs_repair", "-n"],
    "btrfs": ["btrfs", "check", "--readonly"],
    "vfat": ["fsck.fat", "-n"],
    "exfat": ["fsck.exfat", "-n"],
}


def fsck_readonly_command(fs, part):
    """只读检查命令；返回 None 表示该文件系统没有安全的只读检查工具。"""
    fs = fs_info(fs)["name"]
    base = FSCK_READONLY.get(fs)
    return (base + [part]) if base else None


def a_mkfs(dev, ctx, ex, a):
    """按所选文件系统格式化；仅 ext4 会顺带导入坏块表。"""
    part = ctx.partition or partition_for(dev)
    block = int(ctx.block or 4096)
    label = ctx.label or "cold"
    info = fs_info(ctx.fs or DEFAULT_FS)
    bad_file = ctx.bad_file
    if info["badblocks"] and not bad_file and ctx.strategy == "single-ext4" and a is not None:
        lbas = [e.lba for e in a.snapshot.errors]
        if lbas:
            base = os.path.dirname(ctx.plan_file or ".") or "."
            bad_file = os.path.join(base, f"badblocks_{block // 512}relative.txt")
            if ex.apply:
                write_badblocks_file(lbas, bad_file, 2048, block)
    if ex.apply:
        preflight(part, need_root=True)
    cmd = mkfs_command(info["name"], part, block, label,
                       bad_file if info["badblocks"] else None)
    desc = f"格式化 {info['name']}"
    desc += "并导入坏块表" if (info["badblocks"] and bad_file) else "（该文件系统无坏块表）"
    ex.run(cmd, desc, write=True, danger=True, phrase="FORMAT")
    check = fsck_readonly_command(info["name"], part)
    if check:
        ex.run(check, "只读文件系统检查")
    else:
        ex.note(f"{info['name']} 无安全的只读检查工具，跳过复检")


def a_checksum(dev, ctx, ex, a):
    d = _require(ctx, "directory", "checksum")
    out = _require(ctx, "checkfile", "checksum")
    if not d or not out:
        return
    d = os.path.abspath(d)
    out = os.path.abspath(out)
    if not os.path.isdir(d):
        die(f"目录不存在: {d}")
    with open(out, "w") as f:
        find = subprocess.run(["find", ".", "-type", "f", "-print0"], cwd=d,
                              stdout=subprocess.PIPE, check=True)
        p = subprocess.run(["xargs", "-0", "-r", "sha256sum"], cwd=d,
                           input=find.stdout, stdout=f, stderr=subprocess.PIPE)
        if p.returncode:
            die("生成校验和失败: " + p.stderr.decode(errors="replace"))
    audit(f"CHECKSUM {d} -> {out}")
    print(f"清单已生成: {out}（请存到另一块盘）")


def a_verify(dev, ctx, ex, a):
    d = _require(ctx, "directory", "verify")
    cf = _require(ctx, "checkfile", "verify")
    if not d or not cf:
        return
    p = subprocess.run(["sha256sum", "-c", os.path.abspath(cf)], cwd=os.path.abspath(d),
                       text=True, stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
    print(p.stdout)
    if p.returncode:
        die("校验失败：存在损坏或缺失文件")
    print("校验通过")


def a_retire(dev, ctx, ex, a):
    print("退役建议：")
    print("  - 有敏感数据：ATA Secure Erase 或物理销毁；重映射扇区无法被覆盖写入")
    print("  - 无敏感数据：可留作可重建素材的冷备，但保留双副本 + 定期校验")
    print("  - 不要再作为系统盘、下载盘或唯一副本")


ACTIONS: Dict[str, Action] = {
    "link-check": Action("link-check", "只读检查 C7 并给出线材排查建议", False, True, a_link_check),
    "backup": Action("backup", "ddrescue 位镜像（坏盘唯一正确拷贝方式）", True, True, a_backup),
    "fsck-readonly": Action("fsck-readonly", "只读文件系统检查", False, True, a_fsck_readonly),
    "fsck-fix": Action("fsck-fix", "写入式文件系统修复（危险）", True, True, a_fsck_fix),
    "isolate": Action("isolate", "只读扫描坏区并生成分区隔离方案", False, True, a_isolate),
    "isolate-apply": Action("isolate-apply", "按方案写入 GPT 分区表（危险）", True, True, a_isolate_apply),
    "apply-plan": Action("apply-plan", "按已有 JSON 方案写入 GPT 分区表（危险）", True, True, a_apply_plan),
    "mkfs": Action("mkfs", "按所选文件系统格式化分区（危险）", True, True, a_mkfs),
    "mkfs-ext4": Action("mkfs-ext4", "兼容旧名：格式化并导入 ext4 坏块表（危险）", True, True, a_mkfs),
    "checksum": Action("checksum", "生成 SHA-256 清单", False, False, a_checksum),
    "verify": Action("verify", "校验 SHA-256 清单", False, False, a_verify),
    "retire": Action("retire", "退役处置建议", False, False, a_retire),
}


def plan_for(a: Assessment) -> List[str]:
    return PLAN_FOR.get(a.verdict, [])


def resolve_device(a: Assessment) -> str:
    """把体检记录里的设备解析成当前真实节点，任何写盘动作都必须走这里。

    记录存的是采集当时的 /dev/sdb。换过插槽后它可能变成 sdc，也可能此刻
    被另一块盘占着 —— 直接拿旧路径执行，轻则找不到设备，重则写到别的盘上。
    有 uuid 就按 uuid 找；没有 uuid 的旧记录只能退回原路径，并要求设备在位。
    """
    dev = a.snapshot.device
    uid = getattr(a.snapshot, "uuid", "") or ""
    if uid:
        now = devid.resolve(uid)
        if not now:
            die(f"这条体检记录属于 {uid}，该盘当前未接入。\n"
                "  插上同一块盘再执行（换插槽不影响识别），不要用同名的其它盘顶替。")
        return now
    if not os.path.exists(dev):
        die(f"{dev} 不存在。旧记录没有稳定标识，无法确认当前哪块盘是它；"
            "请重新体检后再执行。")
    return dev


def run(a: Assessment, ex: Executor, ctx: Context, names: List[str]):
    dev = resolve_device(a)
    for name in names:
        act = ACTIONS.get(name)
        if not act:
            die(f"未知动作: {name}")
        print(f"\n=== {name}: {act.desc} ===")
        act.handler(dev, ctx, ex, a)
