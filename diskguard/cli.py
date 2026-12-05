"""diskguard 命令行入口。"""

import argparse
import datetime
import json
import os
import re
import shutil
import subprocess

from . import __version__, cluster, identity as devid, isolation, repair, report, rescue, smart
from .assess import SYMPTOMS, Assessment, assess
from .repair import ACTIONS, Context
from .safety import (AUDIT_LOG, Executor, audit, confirm, die, logical_sector_size,
                     require_root)

# 评估结论属于「这块盘不该再通电硬读」的档位。命中时禁止直接挂载原盘。
NO_DIRECT_MOUNT = ("migrate", "stop_power")


def find_verdict(dev):
    """该盘最近一次评估的结论，返回 (verdict, 评估文件) 或 (None, None)。

    按稳定标识匹配：uuid 优先，其次序列号；只有旧记录完全没有标识时才退回
    /dev/sdX 同名。这样换过插槽的盘仍能关联到自己的历史体检。
    """
    adir = os.path.abspath("assessments")
    if not os.path.isdir(adir):
        return None, None
    ident = devid.identity(dev)
    rank = {"uuid": 3, "serial": 2, "wwn": 2, "name": 1}
    best = None
    for name in sorted(os.listdir(adir)):
        if not name.endswith(".json"):
            continue
        path = os.path.join(adir, name)
        try:
            with open(path) as f:
                data = json.load(f)
        except (OSError, ValueError):
            continue
        snap = data.get("snapshot") or {}
        level, _note = devid.match({"uuid": snap.get("uuid"),
                                    "serial": snap.get("serial"),
                                    "device": snap.get("device")}, ident)
        if not level:
            continue
        key = (rank.get(level, 0), data.get("created_at") or "")
        if best is None or key >= best[0]:
            best = (key, data.get("verdict"), path)
    return (best[1], best[2]) if best else (None, None)


def load_assessment(path):
    with open(path) as f:
        d = json.load(f)
    if "snapshot" not in d:
        die(f"{path} 不是 diskguard 评估文件")
    return Assessment.from_dict(d)


def cmd_assess(args):
    require_root()
    snap = smart.capture(args.dev, datetime.datetime.now().isoformat(timespec="seconds"),
                         getattr(args, "device_type", None))
    baseline = None
    if args.baseline:
        with open(args.baseline) as f:
            d = json.load(f)
        baseline = smart.Snapshot.from_dict(d.get("snapshot", d))
    a = assess(snap, args.data_value, args.symptom, baseline)
    with open(args.out, "w") as f:
        json.dump(a.to_dict(), f, ensure_ascii=False, indent=2)
    print(report.render(a))
    print(f"评估 JSON: {args.out}")


def cmd_report(args):
    print(report.render(load_assessment(args.json)))


def cmd_plan(args):
    a = load_assessment(args.json)
    s = a.snapshot
    print(f"设备 {s.device}　定级 {a.verdict} — {a.verdict_text}")
    print(f"趋势 {a.trend}　数据价值 {a.data_value}\n")
    print("建议动作顺序:")
    for i, name in enumerate(repair.plan_for(a), 1):
        act = ACTIONS[name]
        print(f"  {i}. {name} - {act.desc}")
    if not repair.plan_for(a):
        print("  （本次无需写盘动作，先建基线后复测）")
    print("\n证据摘要:")
    for f in a.findings:
        print(f"  [{f.severity}] 层{f.layer} {f.evidence}")
    print("\n执行: python3 diskguard.py repair <评估文件> --apply [参数]")


def cmd_repair(args):
    a = load_assessment(args.json)
    names = args.action or repair.plan_for(a)
    if not names:
        print("当前定级无需执行修复动作；先保存基线，2-4 周后复测。")
        return
    ctx = Context(target=args.target, partition=args.partition,
                  directory=args.directory, checkfile=args.checkfile,
                  bad_file=args.bad_file, plan_file=args.plan_file)
    ex = Executor(apply=args.apply, assume_yes=args.yes)
    if not args.apply:
        print("DRY-RUN 模式：只打印命令，不执行。加 --apply 才真正运行。")
        ex.red_lines()
    repair.run(a, ex, ctx, names)


def cmd_scan(args):
    ex = Executor(apply=args.apply, assume_yes=args.yes)
    tag = isolation.device_tag(args.dev)
    bad_file = args.bad_file or f"badblocks_{tag}.txt"
    plan_file = args.plan_file or f"plan_{tag}.json"
    try:
        blocks = isolation.scan_resumable(
            args.dev, bad_file, extra_bad=args.extra_bad,
            segment=args.segment_gib * 1024 * 1024 * 2,
            blocks_at_once=args.blocks, block_size=args.block,
            restart=args.restart)
    except isolation.ScanCancelled as e:
        print(e)
        print("检查点已保存，再次运行同一命令即可从下一段继续。")
        return
    total = isolation.total_sectors(args.dev)
    info = isolation.isolation_with_info(
        blocks, total, margin_mib=args.margin_mib or None,
        max_parts=args.max_parts)
    isolated = [tuple(x) for x in info["ranges"]]
    spans = [tuple(x) for x in info["spans"]]
    if not spans:
        die("没有足够大的连续好区可建分区，建议退役该盘")
    print(cluster.ascii_map(blocks, total, 64, isolated))
    print(cluster.summary_text(info))
    isolation.show_plan(args.dev, total, len(blocks), isolated, spans)
    isolation.save_plan(args.dev, total, len(blocks), isolated, spans, plan_file,
                        extra={"method": "auto-cluster",
                               "layout": {"source": "auto",
                                          "params": info["params"],
                                          "merges": info["merges"],
                                          "places": info["places"],
                                          "quality": info["quality"]}})
    if args.apply:
        isolation.apply(args.dev, isolation.load_plan(plan_file), ex)


def cmd_quick_scan(args):
    tag = isolation.device_tag(args.dev)
    bad_file = args.bad_file or f"badblocks_quick_{tag}.txt"
    plan_file = args.plan_file or f"quick_plan_{tag}.json"
    try:
        r = isolation.quick_scan(
            args.dev, lbas=args.lba or None, bad_file=bad_file,
            radius=args.radius_mib * 1024 * 2,
            sample_step=args.sample_step_gib * 1024 * 1024 * 2,
            sample_size=args.sample_size_mib * 1024 * 2,
            no_sample=args.no_sample, block_size=args.block)
    except isolation.ScanCancelled as e:
        print(e)
        return
    total = r["total"]
    info = isolation.isolation_with_info(
        r["blocks"], total, margin_mib=args.margin_mib or None,
        max_parts=args.max_parts)
    isolated = [tuple(x) for x in info["ranges"]]
    spans = [tuple(x) for x in info["spans"]]
    print(cluster.ascii_map(r["blocks"], total, 64, isolated))
    print(cluster.summary_text(info))
    isolation.show_plan(args.dev, total, len(r["blocks"]), isolated, spans)
    isolation.save_plan(
        args.dev, total, len(r["blocks"]), isolated, spans, plan_file,
        extra={"coverage": "focus" if args.no_sample else "focus+sample",
               "covered_sectors": r["coverage"], "focus": r["focus"],
               "sample": r["sample"], "method": "auto-cluster",
               "layout": {"source": "auto", "params": info["params"],
                          "merges": info["merges"], "places": info["places"],
                          "quality": info["quality"]}})
    print(f"快速方案: {plan_file}（未写盘，且未覆盖全盘）")


def cmd_selftest(args):
    require_root()
    import time
    if getattr(args, "status", False):
        print(smart.smartctl(args.dev, ["-l", "selftest"],
                             getattr(args, "device_type", None)))
        return
    print(smart.smartctl(args.dev, ["-t", args.type],
                         getattr(args, "device_type", None)))
    print("盘内自检已提交，比系统逐块读快得多。查看结果：")
    print(f"  smartctl -a {args.dev} | grep -i 'Self-test execution status'")
    print(f"  smartctl -l selftest {args.dev}")
    if not args.wait:
        return
    print("等待自检完成（Ctrl+C 只退出等待，不影响盘内自检）...")
    deadline = time.time() + (1800 if args.type == "short" else 14400)
    while time.time() < deadline:
        time.sleep(30)
        out = smart.smartctl(args.dev, "-a")
        line = next((x for x in out.splitlines()
                     if "Self-test execution status" in x), "")
        if line and "in progress" not in line.lower():
            print("自检结束：")
            print(smart.smartctl(args.dev, "-l selftest")[-2000:])
            return
    print("等待超时，自检可能仍在执行，请手动查询。")


def default_bad_file(args):
    if getattr(args, "bad_file", None):
        return args.bad_file
    dev = getattr(args, "dev", None)
    if dev:
        return f"badblocks_{isolation.device_tag(dev)}.txt"
    return "badblocks-sdb.txt"   # 兼容旧用法


def cmd_scan_status(args):
    bad_file = default_bad_file(args)
    s = isolation.scan_status(args.dev, bad_file)
    got = isolation.collect_scan_blocks(args.dev, bad_file)
    if got["total"]:
        ranges = isolation.isolate_ranges(got["blocks"], got["total"])
        print(cluster.ascii_map(got["blocks"], got["total"], 64, ranges))
    if not s["exists"]:
        print("没有检查点：下次扫描将从头开始。")
        return
    print(f"设备 {s['device']}　进度 {s['done']}/{s['segments']} 段（{s['percent']}%）")
    print(f"已发现坏块 {s['bad_count']}　中断标记 {s['interrupted']}　更新 {s['updated']}")
    print("设备匹配 " + ("是" if s["identity_ok"] else "否（将重新扫描）"))
    for seg in got["segments"]:
        print(f"  段 {seg['i'] + 1:02d} LBA {seg['s']}-{seg['e']} "
              f"坏块 {seg['bad']}　{'完成' if seg['done'] else '未完成'}")


def cmd_cluster(args):
    """不重新扫描，直接从已有坏块结果聚类并输出边界。"""
    cp = isolation.load_checkpoint(
        isolation.scan_paths(args.bad_file)[1]) if args.bad_file else None
    if args.total_sectors:
        total = args.total_sectors
    elif cp and cp.get("total"):
        total = int(cp["total"])
    elif args.dev:
        total = isolation.total_sectors(args.dev)
    else:
        die("无法确定容量：请指定 --dev 或 --total-sectors")
    if not os.path.exists(args.bad_file):
        die(f"找不到坏块文件 {args.bad_file}")
    blocks = isolation.read_bad_file(args.bad_file)
    info = isolation.isolation_with_info(
        blocks, total, margin_mib=args.margin_mib or None,
        max_parts=args.max_parts)
    print(f"坏块文件 {args.bad_file}　容量 {isolation.gib(total):.1f} GiB　"
          f"坏块 {len(blocks)} 个")
    print(cluster.ascii_map(blocks, total, 64, info["ranges"]))
    print(cluster.summary_text(info))
    if args.json:
        with open(args.json, "w") as f:
            json.dump(info, f, ensure_ascii=False, indent=2)
        print(f"聚类结果 JSON: {args.json}（未写盘）")


def cmd_scan_reset(args):
    if not args.yes:
        die("清除检查点需要 --yes 确认")
    removed = isolation.reset_scan(default_bad_file(args))
    print("已清除: " + (", ".join(removed) if removed else "（无）"))


def cmd_inspect(args):
    """只读挂载分区，列出目录结构与文件类型统计。绝不写入。

    FR-01：评估结论为 migrate / stop_power 的盘，直接挂载会被拒绝——
    坏盘上遍历元数据会反复读同一批坏区，先把镜像做出来再挂镜像。
    """
    require_root()
    part = args.partition
    if not os.path.exists(part):
        die(f"分区不存在: {part}")
    disk = "/dev/" + rescue.parent_disk(part)
    verdict, src = find_verdict(disk)
    if verdict in NO_DIRECT_MOUNT:
        if not args.allow_direct:
            die(f"{disk} 最近评估结论为 {verdict}（{src}），拒绝直接挂载原盘。\n"
                f"  该档位下反复读坏区会加速扩散，先做只读镜像：\n"
                f"    sudo python3 diskguard.py rescue image {disk} --to rescues --apply --yes\n"
                f"  确需直接读原盘：加 --allow-direct，并按提示手输 DESTROY")
        if not confirm("DESTROY"):
            die("已取消，未挂载")
        audit(f"WARN DIRECT {disk}")
        print(f"警告：已绕过镜像前置门禁，直接挂载 {part}（评估结论 {verdict}）")
    mp = os.path.abspath(args.mountpoint)
    os.makedirs(mp, exist_ok=True)
    mounted = _mounted_source(mp)
    if mounted and mounted != part:
        die(f"挂载点 {mp} 已被 {mounted} 占用")
    if not mounted:
        fstype = _fstype(part)
        opts = "ro,nosuid,nodev,noexec"
        if fstype in ("ntfs", "ntfs3"):
            opts += ",ro"
        p = subprocess.run(["mount", "-t", fstype or "auto", "-o", opts, part, mp],
                           text=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        if p.returncode:
            die("只读挂载失败: " + (p.stderr.strip() or p.stdout.strip()))
        print(f"已只读挂载 {part} -> {mp}（{fstype or 'auto'}）")
    else:
        print(f"复用已有只读挂载 {part} -> {mp}")
    if not _is_readonly(mp):
        die("挂载点不是只读，出于安全拒绝继续")

    rows = []
    skip_dirs = {"$RECYCLE.BIN", "System Volume Information", ".Trash-1000"}
    max_files = args.max_files
    for root, dirs, files in os.walk(mp, onerror=lambda e: print("读取失败: " + str(e))):
        dirs[:] = [d for d in dirs if d not in skip_dirs]
        rel = os.path.relpath(root, mp)
        for name in files:
            fp = os.path.join(root, name)
            try:
                st = os.lstat(fp)
            except OSError as e:
                print("读取失败: " + str(e))
                continue
            rows.append({"path": os.path.join(rel, name) if rel != "." else name,
                         "size": st.st_size, "ext": os.path.splitext(name)[1].lower()})
            if max_files and len(rows) >= max_files:
                break
        if max_files and len(rows) >= max_files:
            break
    rows.sort(key=lambda r: r["size"])
    print(f"\n列出 {len(rows)} 个文件（按大小升序）:")
    for r in rows[:args.head]:
        print(f"  {r['size']/1024/1024:9.2f} MiB  {r['path']}")

    by_type = {}
    for r in rows:
        k = r["ext"] or "(无扩展名)"
        d = by_type.setdefault(k, [0, 0])
        d[0] += 1
        d[1] += r["size"]
    print("\n按类型统计（数量 / 总大小）:")
    for k, (n, sz) in sorted(by_type.items(), key=lambda x: -x[1][1]):
        print(f"  {k:14} {n:7d} 个  {sz/1024/1024/1024:8.3f} GiB")
    out = os.path.abspath(args.out)
    with open(out, "w") as f:
        json.dump({"partition": part, "mountpoint": mp, "total_files": len(rows),
                   "files": rows, "by_type": by_type}, f, ensure_ascii=False, indent=2)
    print(f"\n清单: {out}（只读挂载保持中，卸载: sudo umount {mp}）")


def _mounted_source(mp):
    with open("/proc/mounts") as f:
        for line in f:
            parts = line.split()
            if len(parts) > 1 and os.path.abspath(parts[1]) == mp:
                return parts[0]
    return None


def _is_readonly(mp):
    with open("/proc/mounts") as f:
        for line in f:
            parts = line.split()
            if len(parts) > 1 and os.path.abspath(parts[1]) == mp:
                return "ro" in parts[3].split(",")
    return False


def _fstype(part):
    p = subprocess.run(["blkid", "-o", "value", "-s", "TYPE", part],
                       text=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    return p.stdout.strip() or None


def cmd_unmount(args):
    """卸载 diskguard 挂载点，避免与扫描争用 I/O。"""
    mp = os.path.abspath(args.mountpoint)
    src = _mounted_source(mp)
    if not src:
        print(f"{mp} 未挂载")
        return
    p = subprocess.run(["umount", mp], text=True,
                       stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    if p.returncode:
        die("卸载失败: " + (p.stderr.strip() or p.stdout.strip()))
    print(f"已卸载 {mp}（原设备 {src}）")


def cmd_reread(args):
    """写 GPT 后刷新内核分区表，避免重启才能看到新分区。"""
    isolation.preflight(args.dev, need_root=True)
    ex = Executor(apply=True, assume_yes=True)
    ex.run(["blockdev", "--rereadpt", args.dev], "刷新内核分区表", write=True)
    print(f"已请求内核重读分区表，请检查 lsblk -o NAME,SIZE,MOUNTPOINT {args.dev}")


def cmd_apply_plan(args):
    """直接按已有 JSON 方案写 GPT，不再重新计算隔离边界。"""
    plan = isolation.load_plan(args.plan_file)
    ex = Executor(apply=args.apply, assume_yes=args.yes)
    isolation.apply(args.dev, plan, ex)


def cmd_mkfs(args):
    """格式化 ext4，可导入 4K 相对块号坏块表。"""
    isolation.preflight(args.partition, need_root=True)
    ex = Executor(apply=args.apply, assume_yes=args.yes)
    cmd = ["mke2fs", "-F", "-t", "ext4", "-b", str(args.block)]
    if args.label:
        cmd += ["-L", args.label]
    if args.bad_file:
        cmd += ["-l", os.path.abspath(args.bad_file)]
    cmd.append(args.partition)
    ex.run(cmd, "格式化 ext4 并导入坏块表", write=True,
           danger=True, phrase="FORMAT")


def parse_ranges(values):
    """解析 --isolate-range 的 "start:end" / "start-end" 写法。"""
    out = []
    for v in values or []:
        nums = re.findall(r"\d+", str(v))
        if len(nums) != 2:
            die(f"屏蔽区格式错误: {v}（示例 82880512:128749567）")
        s, e = int(nums[0]), int(nums[1])
        if e <= s:
            die(f"屏蔽区结束必须大于开始: {v}")
        out.append([s, e])
    return out


def cmd_fix(args):
    """产品级一键修复：自动聚类边界 → 写 GPT → 按文件系统格式化。"""
    tag = isolation.device_tag(args.dev)
    bad_file = args.bad_file or f"badblocks_{tag}.txt"
    plan_file = args.plan_file or f"plan_fix_{tag}.json"
    bb_file = args.bad_blocks_file or f"badblocks_{args.block // 512}relative_{tag}.txt"
    extra = list(args.extra_bad or [])
    a = None
    if args.assessment:
        a = load_assessment(args.assessment)
        extra += [e.lba for e in a.snapshot.errors]

    if os.path.exists(bad_file):
        blocks = isolation.read_bad_file(bad_file) + extra
        print(f"复用已有扫描结果 {bad_file}（{len(blocks)} 个坏块候选，含 SMART/额外 LBA）")
    else:
        blocks = isolation.scan_resumable(
            args.dev, bad_file, extra_bad=extra,
            segment=args.segment_gib * 1024 * 1024 * 2,
            blocks_at_once=args.blocks, block_size=args.block)

    total = isolation.total_sectors(args.dev)
    custom = parse_ranges(args.isolate_range)
    plan = repair.build_fix_plan(
        args.dev, args.strategy, blocks, total,
        block_size=args.block, label=args.label, fs=args.fs,
        max_parts=args.max_parts, custom_isolated=custom or None)
    isolation.show_plan(args.dev, total, plan["bad_count"],
                        [tuple(x) for x in plan["isolated"]],
                        [tuple(x) for x in plan["spans"]])
    print(f"修复策略: {args.strategy} — {repair.STRATEGIES[args.strategy]}")
    print(f"文件系统: {plan['filesystem']}　可用分区上限: {plan['max_parts']}　"
          f"坏块表: {'导入' if plan['badblocks_table'] else '不适用'}")
    q = (plan.get("layout") or {}).get("quality") or {}
    if q:
        print(f"容量: 可用 {q.get('usable_gib')} GiB · 浪费 {q.get('wasted_gib')} GiB"
              f"（{q.get('wasted_pct')}%）· 自动收束 {q.get('merge_count')} 次")
    repair.save_fix_plan(plan, plan_file)

    parts = repair.partition_list(args.dev, len(plan["spans"]))
    bad_for_mkfs = bb_file if plan["badblocks_table"] else None

    ex = Executor(apply=bool(args.apply), assume_yes=args.yes)
    isolation.apply(args.dev, plan, ex, note_format=True)
    ex.run(["blockdev", "--rereadpt", args.dev], "刷新内核分区表", write=True)
    if bad_for_mkfs:
        if args.apply:
            vals = repair.write_badblocks_file(blocks, bb_file, 2048, args.block)
            print(f"坏块表已生成: {bb_file}（{len(vals)} 块，分区内相对块号）")
        else:
            vals = repair.badblocks_to_fs_blocks(blocks, 2048, args.block)
            print(f"将生成 {bb_file}（{len(vals)} 个 {args.block // 1024}K 坏块）")
    for i, part in enumerate(parts, 1):
        label = args.label if len(parts) == 1 else f"{args.label}{i:02d}"
        cmd = repair.mkfs_command(plan["filesystem"], part, args.block, label,
                                  bad_for_mkfs if i == 1 else None)
        ex.run(cmd, f"格式化 {part} 为 {plan['filesystem']}", write=True,
               danger=True, phrase="FORMAT")
        check = repair.fsck_readonly_command(plan["filesystem"], part)
        if check:
            ex.run(check, f"只读检查 {part}")


def cmd_migrate(args):
    """按规则迁移关键数据到目标目录，生成 SHA-256 清单。默认 dry-run。"""
    require_root()
    manifest = os.path.abspath(args.manifest)
    if not os.path.exists(manifest):
        die(f"先运行 inspect 生成清单: {manifest}")
    with open(manifest) as f:
        data = json.load(f)
    mp = data["mountpoint"]
    if not _is_readonly(mp):
        die("源挂载点不是只读，拒绝迁移")

    candidates = []
    for r in data["files"]:
        size = r["size"]
        if size == 0 or size > args.max_size_mib * 1024 * 1024:
            continue
        ext = r["ext"]
        if args.include_large and ext in args.include_large:
            pass
        elif ext not in args.exts:
            continue
        candidates.append(r)
    total = sum(r["size"] for r in candidates)
    print(f"候选 {len(candidates)} 个文件，合计 {total/1024/1024/1024:.3f} GiB")
    for r in candidates[:args.head]:
        print(f"  {r['size']/1024:9.1f} KiB  {r['path']}")
    if not args.apply:
        print("\nDRY-RUN：未复制任何文件。加 --apply 才执行。")
        return

    dest = os.path.abspath(args.dest)
    os.makedirs(dest, exist_ok=True)
    copied = 0
    for r in candidates:
        src = os.path.join(mp, r["path"])
        dst = os.path.join(dest, r["path"])
        os.makedirs(os.path.dirname(dst), exist_ok=True)
        try:
            with open(src, "rb") as sf, open(dst, "wb") as df:
                shutil.copyfileobj(sf, df, length=1024 * 1024)
            copied += 1
        except OSError as e:
            print(f"跳过（读取失败，可能落在坏区）: {r['path']} - {e}")
            if os.path.exists(dst):
                os.remove(dst)
    print(f"\n已复制 {copied}/{len(candidates)} 个文件到 {dest}")
    checkfile = os.path.abspath(args.checkfile)
    repair.ACTIONS["checksum"]["handler"](
        None, Context(directory=dest, checkfile=checkfile), Executor(apply=True), None)
    repair.ACTIONS["verify"]["handler"](
        None, Context(directory=dest, checkfile=checkfile), Executor(apply=True), None)
    print(f"校验清单: {checkfile}")


def cmd_checksum(args):
    exec_repair_action("checksum", args.directory, args.outfile)


def cmd_verify(args):
    exec_repair_action("verify", args.directory, args.checkfile)


def exec_repair_action(name, directory, checkfile):
    ctx = Context(directory=directory, checkfile=checkfile)
    ACTIONS[name].handler(None, ctx, Executor(apply=True), None)


def cmd_audit(args):
    if not os.path.exists(AUDIT_LOG):
        print("暂无审计记录")
        return
    with open(AUDIT_LOG) as f:
        lines = f.readlines()
    print("".join(lines[-args.n:]))


def cmd_doctor(args):
    """换环境后的自检：工具、权限、设备、扇区大小、稳定标识。"""
    print("权限: " + ("root" if os.geteuid() == 0
                     else "普通用户（设备访问会失败，请用 sudo）"))
    print("\n依赖工具:")
    for name in ("smartctl", "badblocks", "sgdisk", "ddrescue",
                 "lsblk", "blockdev", "find", "xargs", "sha256sum"):
        print(f"  {name:12} {'OK' if shutil.which(name) else '缺失'}")
    try:
        p = subprocess.run(["lsblk", "-dno", "NAME,SIZE,MODEL"], text=True,
                           stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        print("\n可见磁盘:\n" + (p.stdout.rstrip() or "（无）"))
    except Exception as e:
        print("\n可见磁盘: 读取失败 " + str(e))
    print("\n设备标识（持久记录按 UUID 归属，/dev/sdX 只是当前插槽名）:")
    for ident in devid.all_identities():
        print(f"  {ident['device']:16} 逻辑扇区={logical_sector_size(ident['device'])}B "
              f"uuid={ident['uuid']}"
              + ("" if ident["stable"] else "  ← 无固件标识，换插槽将无法关联"))


def _w(s):
    """终端显示宽度：中日韩全角算 2 列。"""
    import unicodedata
    return sum(2 if unicodedata.east_asian_width(c) in "WF" else 1 for c in str(s))


def _pad(s, width):
    s = str(s)
    return s + " " * max(0, width - _w(s))


def _print_identity(ident):
    print(f"  当前节点   {ident['device'] or '(不存在)'}")
    print(f"  稳定标识   {ident['uuid']}")
    print(f"  依据       {ident['kind']}"
          + ("（固件无标识，仅按插槽名兜底）" if not ident["stable"] else ""))
    print(f"  型号       {ident['model']}")
    print(f"  序列号     {ident['serial'] or '(无)'}")
    print(f"  WWN        {ident['wwn'] or '(无)'}")
    print(f"  by-id      {ident['by_id'] or '(无)'}")
    print(f"  容量       {ident['capacity_bytes'] / 2**30:.1f} GiB")
    print(f"  文件名 tag {ident['tag']}")
    if len(ident["aliases"]) > 1:
        print("  等价写法   " + ", ".join(ident["aliases"]))


def _legacy_files(rescue_dirs):
    """所有按旧格式落盘、需要补 uuid 的文件。"""
    import glob
    out, seen = [], set()

    def add(paths, kind):
        for p in paths:
            ap = os.path.abspath(p)
            if ap in seen or not os.path.isfile(ap):
                continue
            seen.add(ap)
            out.append((ap, kind))

    add(glob.glob(os.path.join("assessments", "*.json")), "assess")
    add(glob.glob(os.path.join("plans", "*.json")), "plan")
    add(glob.glob("*.checkpoint.json"), "checkpoint")
    add(glob.glob("plan_*.json"), "plan")
    for d in rescue_dirs:
        if not os.path.isdir(d):
            continue
        for name in sorted(os.listdir(d)):
            add([os.path.join(d, name, "meta.json")], "meta")
    return out


def _stamp_file(path, kind, idents):
    """给一个旧记录补 uuid。只在能确认是同一块盘时才写，宁缺勿错。"""
    try:
        with open(path) as f:
            data = json.load(f)
    except (OSError, ValueError):
        return "unreadable", ""
    rec = data.get("snapshot") if kind == "assess" else data
    if not isinstance(rec, dict):
        return "unreadable", ""
    if rec.get("uuid"):
        return "done", rec["uuid"]
    hits = {}
    for ident in idents:
        level, _note = devid.match({"uuid": rec.get("uuid"),
                                    "serial": rec.get("serial"),
                                    "device": rec.get("device")}, ident)
        if level in ("uuid", "serial", "wwn"):
            hits[ident["uuid"]] = ident
    if not hits:
        return "absent", ""
    if len(hits) > 1:
        return "ambiguous", ""
    ident = list(hits.values())[0]
    devid.stamp(rec, ident)
    if kind == "assess":
        data["snapshot"] = rec
        payload = data
    else:
        payload = rec
    tmp = path + ".tmp"
    with open(tmp, "w") as f:
        json.dump(payload, f, ensure_ascii=False, indent=2)
    os.replace(tmp, path)
    return "stamped", ident["uuid"]


def cmd_identity(args):
    """查看/补齐稳定标识。写入由 identity 层统一生成，这里只做展示与迁移。"""
    if args.dev:
        ident = devid.identity(args.dev)
        print(f"设备 {args.dev}")
        _print_identity(ident)
        return

    idents = devid.all_identities()
    if not idents:
        print("（当前没有可见磁盘）")
    else:
        rows = [(i["device"], i["uuid"], i["model"],
                 f"{i['capacity_bytes'] / 2**30:.0f} GiB") for i in idents]
        widths = [max(_w(r[k]) for r in rows) for k in range(4)]
        widths = [max(widths[0], _w("当前节点")), max(widths[1], _w("稳定标识")),
                  max(widths[2], _w("型号")), max(widths[3], _w("容量"))]
        for r in [("当前节点", "稳定标识", "型号", "容量")] + rows:
            print("  ".join(_pad(r[k], widths[k]) for k in range(4)).rstrip())
        for i in idents:
            if not i["stable"]:
                print(f"  {i['device']} 没有固件标识（序列号/WWN），换插槽后无法与旧记录关联")

    if not args.migrate:
        print("\n旧记录补齐标识：diskguard identity --migrate"
              "（只给能确认是同一块盘的记录补 uuid）")
        return

    dirs = [os.path.expanduser("~/diskguard-rescue")]
    if os.environ.get("DISKGUARD_RESCUE_DIR"):
        dirs.append(os.environ["DISKGUARD_RESCUE_DIR"])
    if args.rescue_dir:
        dirs.append(args.rescue_dir)
    files = _legacy_files(dirs)
    if not files:
        print("\n没有找到旧记录")
        return
    print("\n补齐旧记录（只在能确认同一块盘时写入）:")
    tally = {"stamped": 0, "done": 0, "absent": 0, "ambiguous": 0, "unreadable": 0}
    for path, kind in files:
        status, uuid = _stamp_file(path, kind, idents)
        tally[status] = tally.get(status, 0) + 1
        label = {"stamped": "已补", "done": "已是新格式",
                 "absent": "跳过：该盘未接入或无固件标识",
                 "ambiguous": "跳过：多块盘都可能，需人工确认",
                 "unreadable": "跳过：读不了"}[status]
        print(f"  {label:26} {os.path.relpath(path)}"
              + (f"  → {uuid}" if uuid else ""))
    print(f"\n已补 {tally['stamped']} 个，原本就有 {tally['done']} 个，"
          f"跳过 {tally['absent'] + tally['ambiguous'] + tally['unreadable']} 个")


def cmd_actions(args):
    for name, act in ACTIONS.items():
        print(f"{name:16} {'写' if act.write else '读'}  {act.desc}")


def add_cluster_args(p, switch=True):
    """隔离边界参数。

    聚类算法已固定为自动模式（eps 内置、无需选择算法），这里只暴露两个
    产品级旋钮：安全边距与可用分区数上限。
    """
    p.add_argument("--margin-mib", type=int, default=None,
                   help="软屏蔽区前后安全边距 MiB，默认 8")
    p.add_argument("--max-parts", type=int, default=isolation.MAX_PARTS,
                   help=f"可用分区数上限（产品硬上限 {isolation.MAX_PARTS}），默认 {isolation.MAX_PARTS}")


def build_parser():
    ap = argparse.ArgumentParser(
        prog="diskguard",
        description="机械硬盘评估与修复套件（只读优先，写入需显式授权）",
    )
    ap.add_argument("--version", action="version", version=f"diskguard {__version__}")
    sub = ap.add_subparsers(dest="cmd")

    p = sub.add_parser("assess", help="只读评估并生成 JSON")
    p.add_argument("dev")
    p.add_argument("--data-value", choices=["rebuildable", "unique"], default="rebuildable")
    p.add_argument("--baseline", help="上次评估 JSON，用于趋势对比")
    p.add_argument("--symptom", nargs="*", choices=list(SYMPTOMS))
    p.add_argument("--out", default="assessment.json")
    p.add_argument("--device-type", default=None,
                   help="smartctl -d 参数；USB 盒常需 sat 或 sat,auto")
    p.set_defaults(func=cmd_assess)

    p = sub.add_parser("report", help="重新渲染评估报告")
    p.add_argument("json")
    p.set_defaults(func=cmd_report)

    p = sub.add_parser("plan", help="读取评估，输出动作顺序")
    p.add_argument("json")
    p.set_defaults(func=cmd_plan)

    p = sub.add_parser("repair", help="按评估执行修复动作（默认 DRY-RUN）")
    p.add_argument("json")
    p.add_argument("--apply", action="store_true", help="真正执行命令")
    p.add_argument("--yes", action="store_true", help="跳过二次确认（危险）")
    p.add_argument("--action", nargs="*", help="只执行指定动作，可多个")
    p.add_argument("--target", help="ddrescue 目标镜像路径")
    p.add_argument("--partition", help="fsck 目标分区")
    p.add_argument("--directory", help="checksum/verify 的数据目录")
    p.add_argument("--checkfile", help="SHA-256 清单路径")
    p.add_argument("--bad-file", help="复用已有 badblocks 结果")
    p.add_argument("--plan-file", default=isolation.PLAN_FILE)
    p.set_defaults(func=cmd_repair)

    p = sub.add_parser("scan", help="只读分段扫描（可续扫）+ 生成分区隔离方案")
    p.add_argument("dev")
    p.add_argument("--bad-file", default=None,
                   help="默认按设备序列号命名，多盘互不覆盖")
    p.add_argument("--plan-file", default=None,
                   help="默认按设备序列号命名，多盘互不覆盖")
    p.add_argument("--extra-bad", nargs="*", type=int, default=[])
    p.add_argument("--segment-gib", type=int, default=8, help="每段 GiB，默认 8")
    p.add_argument("--blocks", type=int, default=isolation.DEFAULT_BLOCKS_AT_ONCE,
                   help="每次读块数，坏盘建议 16")
    p.add_argument("--block", type=int, default=isolation.SECTOR,
                   choices=[512, 1024, 2048, 4096],
                   help="块大小；4096 可把读次数降到 1/8，定位精度 4 KiB")
    p.add_argument("--restart", action="store_true", help="忽略检查点，从头扫描")
    add_cluster_args(p)
    p.add_argument("--apply", action="store_true")
    p.add_argument("--yes", action="store_true")
    p.set_defaults(func=cmd_scan)

    p = sub.add_parser("quick-scan", help="快速定位：SMART 坏点附近重点扫 + 稀疏抽样")
    p.add_argument("dev")
    p.add_argument("--lba", nargs="*", type=int, default=None,
                   help="重点扫描的 LBA；留空则从 SMART 错误日志自动提取")
    p.add_argument("--radius-mib", type=int, default=16, help="每个坏点前后半径 MiB")
    p.add_argument("--sample-step-gib", type=int, default=1, help="抽样间隔 GiB")
    p.add_argument("--sample-size-mib", type=int, default=8, help="每次抽样大小 MiB")
    p.add_argument("--no-sample", action="store_true", help="只扫重点区，最快")
    p.add_argument("--block", type=int, default=isolation.QUICK_BLOCK_SIZE,
                   choices=[512, 1024, 2048, 4096])
    p.add_argument("--bad-file", default=None)
    p.add_argument("--plan-file", default=None)
    add_cluster_args(p)
    p.set_defaults(func=cmd_quick_scan)

    p = sub.add_parser("cluster", help="从已有坏块结果聚类分析边界（不重新扫描）")
    p.add_argument("bad_file", help="badblocks 结果文件")
    p.add_argument("--dev", help="可选：用于读取容量（不访问设备也能用 --total-sectors）")
    p.add_argument("--total-sectors", type=int, default=0)
    add_cluster_args(p, switch=False)
    p.add_argument("--json", help="可选：把聚类结果写入 JSON")
    p.set_defaults(func=cmd_cluster)

    p = sub.add_parser("selftest", help="SMART 盘内自检（最快定位，不逐块读）")
    p.add_argument("dev")
    p.add_argument("--type", choices=["short", "long"], default="short")
    p.add_argument("--wait", action="store_true", help="等待完成（long 可能数小时）")
    p.add_argument("--device-type", default=None, help="smartctl -d 参数，如 sat")
    p.add_argument("--status", action="store_true", help="只查看自检结果，不启动新自检")
    p.set_defaults(func=cmd_selftest)

    p = sub.add_parser("scan-status", help="查看扫描检查点与续扫进度（含密度图）")
    p.add_argument("dev")
    p.add_argument("--bad-file", default=None,
                   help="默认按设备序列号命名，与 scan 一致")
    p.set_defaults(func=cmd_scan_status)

    p = sub.add_parser("scan-reset", help="清除检查点与分段结果")
    p.add_argument("--dev", help="按设备序列号定位检查点")
    p.add_argument("--bad-file", default=None)
    p.add_argument("--yes", action="store_true")
    p.set_defaults(func=cmd_scan_reset)

    p = sub.add_parser("inspect", help="只读挂载分区并列出文件清单（绝不写入）")
    p.add_argument("partition")
    p.add_argument("--mountpoint", default="/mnt/diskguard-ro")
    p.add_argument("--out", default="inspect.json")
    p.add_argument("--head", type=int, default=40)
    p.add_argument("--max-files", type=int, default=0, help="最多列多少个文件（0=全部）")
    p.add_argument("--allow-direct", action="store_true",
                   help="绕过镜像前置门禁直接挂源分区（危险，需手输 DESTROY）")
    p.set_defaults(func=cmd_inspect)

    p = sub.add_parser("unmount", help="卸载 diskguard 只读挂载点")
    p.add_argument("--mountpoint", default="/mnt/diskguard-ro")
    p.set_defaults(func=cmd_unmount)

    p = sub.add_parser("reread", help="写 GPT 后刷新内核分区表")
    p.add_argument("dev")
    p.set_defaults(func=cmd_reread)

    p = sub.add_parser("apply-plan", help="直接按已有 JSON 方案写 GPT（危险）")
    p.add_argument("dev")
    p.add_argument("--plan-file", required=True)
    p.add_argument("--apply", action="store_true")
    p.add_argument("--yes", action="store_true")
    p.set_defaults(func=cmd_apply_plan)

    p = sub.add_parser("mkfs", help="格式化 ext4，可导入 4K 坏块列表（危险）")
    p.add_argument("partition")
    p.add_argument("--bad-file", help="坏块列表文件（块大小为 --block 对应的相对块号）")
    p.add_argument("--block", type=int, default=4096, choices=[1024, 2048, 4096])
    p.add_argument("--label", default=None)
    p.add_argument("--apply", action="store_true")
    p.add_argument("--yes", action="store_true")
    p.set_defaults(func=cmd_mkfs)

    p = sub.add_parser("fix", help="一键修复：自动聚类边界 + 按文件系统格式化（默认 DRY-RUN）")
    p.add_argument("dev")
    p.add_argument("--strategy", choices=list(repair.STRATEGIES), default="isolate",
                   help="isolate=分区级软屏蔽（默认，适配所有文件系统）；"
                        "single-ext4=单分区+ext4坏块表；single-raw=单分区不屏蔽")
    p.add_argument("--fs", choices=list(repair.FILESYSTEMS), default=repair.DEFAULT_FS,
                   help=f"目标文件系统，默认 {repair.DEFAULT_FS}；只有 ext4 支持坏块表")
    p.add_argument("--max-parts", type=int, default=isolation.MAX_PARTS,
                   help=f"可用分区数上限（产品硬上限 {isolation.MAX_PARTS}），默认 {isolation.MAX_PARTS}")
    p.add_argument("--isolate-range", nargs="*", default=None, metavar="START:END",
                   help="手工指定软屏蔽区（可多个），留空则自动聚类")
    p.add_argument("--assessment", help="可选：评估 JSON，自动提取 SMART 错误 LBA")
    p.add_argument("--bad-file", default=None, help="badblocks LBA 结果文件")
    p.add_argument("--plan-file", default=None)
    p.add_argument("--bad-blocks-file", default=None, help="生成的坏块表路径（仅 ext4 用）")
    p.add_argument("--extra-bad", nargs="*", type=int, default=[])
    p.add_argument("--segment-gib", type=int, default=8)
    p.add_argument("--blocks", type=int, default=isolation.DEFAULT_BLOCKS_AT_ONCE)
    p.add_argument("--block", type=int, default=4096, choices=[1024, 2048, 4096])
    p.add_argument("--label", default="cold")
    p.add_argument("--apply", action="store_true")
    p.add_argument("--yes", action="store_true")
    p.set_defaults(func=cmd_fix)

    p = sub.add_parser("migrate", help="按规则迁移关键数据并校验（默认 DRY-RUN）")
    p.add_argument("--manifest", required=True, help="inspect 生成的清单")
    p.add_argument("--dest", default=os.path.expanduser("~/sdb-rescue"))
    p.add_argument("--checkfile", default=os.path.expanduser("~/sdb-rescue.sha256"))
    p.add_argument("--exts", nargs="*", default=[".doc", ".docx", ".pdf", ".txt", ".md",
                                                ".xls", ".xlsx", ".ppt", ".pptx", ".csv",
                                                ".jpg", ".jpeg", ".png", ".heic", ".raw",
                                                ".zip", ".7z", ".json", ".yaml", ".yml"])
    p.add_argument("--include-large", nargs="*", default=[], help="额外纳入的大文件扩展名")
    p.add_argument("--max-size-mib", type=int, default=512, help="单文件上限 MiB")
    p.add_argument("--head", type=int, default=40)
    p.add_argument("--apply", action="store_true", help="真正复制文件")
    p.set_defaults(func=cmd_migrate)

    p = sub.add_parser("checksum")
    p.add_argument("directory")
    p.add_argument("outfile")
    p.set_defaults(func=cmd_checksum)

    p = sub.add_parser("verify")
    p.add_argument("directory")
    p.add_argument("checkfile")
    p.set_defaults(func=cmd_verify)

    p = sub.add_parser("audit", help="查看操作审计日志")
    p.add_argument("-n", type=int, default=30)
    p.set_defaults(func=cmd_audit)

    p = sub.add_parser("doctor", help="新环境自检：工具/权限/扇区/设备标识")
    p.set_defaults(func=cmd_doctor)

    p = sub.add_parser("identity", help="查看磁盘稳定标识；--migrate 给旧记录补 UUID")
    p.add_argument("--dev", help="只看一块盘，如 /dev/sdb")
    p.add_argument("--migrate", action="store_true",
                   help="给体检/方案/检查点/镜像等旧记录补 uuid（只在同一块盘可确认时写）")
    p.add_argument("--rescue-dir", help="额外的镜像目录，默认 ~/diskguard-rescue")
    p.set_defaults(func=cmd_identity)

    p = sub.add_parser("actions", help="列出所有修复动作")
    p.set_defaults(func=cmd_actions)

    # ---------------------------------------------------------------- 数据抢救
    # 链路：原盘只读一次 → 位镜像 → 镜像内只读挂载 → 提取 → 校验 → 报告。
    p = sub.add_parser("rescue", help="数据抢救：位镜像 → 只读挂载 → 提取 → 报告")
    p.set_defaults(func=lambda a: p.print_help())
    rs = p.add_subparsers(dest="rescue_cmd")

    q = rs.add_parser("image", help="位镜像：两轮 ddrescue，默认 DRY-RUN")
    q.add_argument("dev")
    q.add_argument("--to", default="rescues", help="镜像输出根目录")
    q.add_argument("--retries", type=int, default=rescue.DEFAULT_RETRIES,
                   help="第二轮坏区重试次数")
    q.add_argument("--timeout", type=int, default=rescue.DEFAULT_TIMEOUT,
                   help="ddrescue 单次读取超时秒数")
    q.add_argument("--restart", action="store_true", help="删除已有镜像重来（需 --yes）")
    q.add_argument("--bad-file", help="已知坏块表，用于交叉校验 map 是否对得上")
    q.add_argument("--allow-mounted", action="store_true",
                   help="允许对已挂载的盘做镜像（不推荐，会记 WARN）")
    q.add_argument("--allow-file-source", action="store_true",
                   help="允许源是普通文件（对镜像副本再做镜像，用于演练/复算）")
    q.add_argument("--apply", action="store_true", help="真正读取并写镜像")
    q.add_argument("--yes", action="store_true", help="免交互确认")
    q.set_defaults(func=rescue.cmd_image)

    q = rs.add_parser("mount", help="镜像内分区只读挂载")
    q.add_argument("image")
    q.add_argument("--part", type=int, help="分区号（多分区时必填）")
    q.add_argument("--mountpoint", help="挂载点，默认 /mnt/diskguard-rescue/<tag>-pN")
    q.set_defaults(func=rescue.cmd_mount)

    q = rs.add_parser("umount", help="卸载镜像挂载并释放 loop")
    q.add_argument("target", help="镜像路径、镜像目录或挂载点")
    q.set_defaults(func=rescue.cmd_umount)

    q = rs.add_parser("list", help="列出已有镜像与覆盖率")
    q.add_argument("--dir", default="rescues")
    q.set_defaults(func=rescue.cmd_list)

    q = rs.add_parser("inspect", help="镜像内清单（只读）")
    q.add_argument("image")
    q.add_argument("--part", type=int)
    q.add_argument("--out", help="清单输出路径，默认 <镜像目录>/manifest.json")
    q.add_argument("--head", type=int, default=40)
    q.add_argument("--max-files", type=int, default=0)
    q.set_defaults(func=rescue.cmd_inspect)

    q = rs.add_parser("extract", help="按清单从只读镜像提取文件（默认 DRY-RUN）")
    q.add_argument("image")
    q.add_argument("--manifest", required=True)
    q.add_argument("--to", required=True, help="提取目标目录（必须是另一块盘）")
    q.add_argument("--exts", nargs="*", default=rescue.DEFAULT_EXTS)
    q.add_argument("--include-large", nargs="*", default=[],
                   help="额外纳入的大文件扩展名")
    q.add_argument("--max-size-mib", type=int, default=512)
    q.add_argument("--head", type=int, default=40)
    q.add_argument("--apply", action="store_true")
    q.set_defaults(func=rescue.cmd_extract)

    q = rs.add_parser("report", help="抢救报告：覆盖率 + 校验 + 建议")
    q.add_argument("image")
    q.add_argument("--out", help="报告路径，默认 <镜像目录>/report.md")
    q.add_argument("--json", help="同时输出结构化 JSON")
    q.set_defaults(func=rescue.cmd_report)

    return ap


def main():
    ap = build_parser()
    args = ap.parse_args()
    if not getattr(args, "func", None):
        ap.print_help()
        return
    args.func(args)
