"""坏扇区只读扫描与 GPT 分区隔离（独立实现，不依赖任何外部脚本）。"""

import glob
import json
import os
import re
import shutil
import subprocess
import threading
import time
from typing import List, Tuple

from . import identity as devid
from .safety import Executor, die, logical_sector_size, preflight

SECTOR = 512
ALIGN = 2048          # 1 MiB
MARGIN = 16384        # 坏区前后各 8 MiB
MIN_SPAN = 32768      # 小于 16 MiB 的好区不建分区
MAX_PARTS = 2         # 可用分区数上限（产品约束：最多 2 个）
PLAN_FILE = "bad_sectors_plan.json"


def total_sectors(dev):
    p = subprocess.run(["blockdev", "--getsize64", dev], text=True,
                       stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    if p.returncode:
        die("无法读取设备大小: " + p.stderr.strip())
    return int(p.stdout.strip()) // SECTOR


def read_bad_file(path):
    out = []
    with open(path) as f:
        for line in f:
            for tok in line.split():
                if tok.isdigit():
                    out.append(int(tok))
    return out


def scan(dev, out_file="badblocks-sdb.txt", extra_bad=None):
    """只读全盘扫描。stderr 继承终端显示进度，stdout 直写文件，无管道死锁。"""
    preflight(dev, need_root=True)
    if logical_sector_size(dev) != SECTOR:
        die(f"{dev} 逻辑扇区不是 512B；本套件按 512B 定址，拒绝扫描以免算错 LBA")
    if not shutil.which("badblocks"):
        die("缺少 badblocks")
    print("只读全盘扫描中，1TB 通常需要 1-3 小时，请勿断电 ...", flush=True)
    print(f"坏块实时写入: {out_file}（中断后可复用）", flush=True)
    t0 = time.time()
    stop = threading.Event()

    def heartbeat():
        while not stop.wait(60):
            print(f"[scan] 已运行 {int(time.time() - t0)} 秒 ...", flush=True)

    th = threading.Thread(target=heartbeat, daemon=True)
    th.start()
    with open(out_file, "w") as f:
        p = subprocess.Popen(["badblocks", "-sv", "-b", str(SECTOR), dev], stdout=f)
        try:
            rc = p.wait()
        except KeyboardInterrupt:
            p.kill()
            p.wait()
            stop.set()
            die(f"已中断。已扫到的坏块在 {out_file}，可用 --bad-file 复用。")
    stop.set()
    if rc not in (0, 1):
        die(f"badblocks 异常退出: {rc}")
    blocks = read_bad_file(out_file)
    for x in extra_bad or []:
        blocks.append(int(x))
    return sorted(set(blocks))


class ScanCancelled(Exception):
    """扫描被用户中止；检查点已保存，下次启动自动续扫。"""


SEGMENT_SECTORS = 16 * 1024 * 1024   # 8 GiB / 512B
DEFAULT_BLOCKS_AT_ONCE = 16          # 坏盘上减小批量，缩短单次读超时范围


def _iso_now():
    import datetime
    return datetime.datetime.now().isoformat(timespec="seconds")


def device_tag(dev):
    """文件名用的稳定标识：序列号优先，换 USB 口改名后仍能找到检查点。

    具体规则在 identity.tag 里；这里只保留一个入口，避免各处各写一遍正则。
    """
    return devid.identity(dev)["tag"]


def scan_paths(bad_file):
    """返回坏块汇总、检查点、进度文件路径。"""
    return bad_file, bad_file + ".checkpoint.json", bad_file + ".progress"


def device_identity(dev):
    """用 UUID + 型号 + 序列号 + 容量绑定检查点，防止换盘后续错。

    换插槽只会改 sdX，uuid 不变，因此检查点仍能续上；换成另一块盘时
    uuid 与容量都会变，检查点会被判定为不属于当前设备并从头扫描。
    """
    ident = devid.identity(dev)
    return "|".join([ident["uuid"], ident["model"], ident["serial"] or "-",
                     str(total_sectors(dev))])


def load_checkpoint(path):
    if not os.path.exists(path):
        return None
    try:
        with open(path) as f:
            d = json.load(f)
        if d.get("schema") != "diskguard/scan-checkpoint/1":
            return None
        return d
    except (OSError, ValueError):
        return None


def save_checkpoint(path, cp):
    """原子写入，避免中断时检查点损坏。"""
    tmp = path + ".tmp"
    with open(tmp, "w") as f:
        json.dump(cp, f, ensure_ascii=False, indent=2)
    os.replace(tmp, path)


def segment_list(total, segment=SEGMENT_SECTORS):
    return [(s, min(s + segment, total) - 1) for s in range(0, total, segment)]


def segment_bad_file(bad_file, i):
    return f"{bad_file}.seg{i:04d}.txt"


def scan_resumable(dev, bad_file="badblocks-sdb.txt", extra_bad=None,
                   segment=SEGMENT_SECTORS, blocks_at_once=DEFAULT_BLOCKS_AT_ONCE,
                   cancel=None, out=None, restart=False, block_size=SECTOR):
    """
    分段只读扫描。每段成功后写独立坏块文件 + 检查点；中断只丢弃当前段，
    再次调用时跳过已完成段。badblocks 的参数顺序是 设备 [末块 [首块]]。
    """
    def emit(s):
        if out:
            out(str(s))
        else:
            print(s, flush=True)

    emit(f"开始设备预检: {dev}")
    preflight(dev, need_root=True)
    emit("预检通过，检查扇区大小与扫描工具")
    if logical_sector_size(dev) != SECTOR:
        die(f"{dev} 逻辑扇区不是 512B；本套件按 512B 定址，拒绝扫描以免算错 LBA")
    if not shutil.which("badblocks"):
        die("缺少 badblocks")
    emit("读取设备容量与身份标识")
    total = total_sectors(dev)
    ident = device_identity(dev)
    ratio = max(1, block_size // SECTOR)
    _, cp_path, prog_file = scan_paths(bad_file)
    cp = None if restart else load_checkpoint(cp_path)
    if cp and (cp.get("identity") != ident or cp.get("total") != total
               or cp.get("segment") != segment or cp.get("block_size") != block_size):
        emit("检查点不属于当前设备/参数，从头扫描")
        cp = None
    if cp is None:
        cp = {"schema": "diskguard/scan-checkpoint/1", "device": dev,
              "uuid": devid.identity(dev)["uuid"],
              "identity": ident, "total": total, "segment": segment,
              "block_size": block_size, "blocks_at_once": blocks_at_once,
              "done": [], "bad_files": {},
              "created": _iso_now(), "updated": _iso_now(), "interrupted": False}
        save_checkpoint(cp_path, cp)
    done = set(cp["done"])
    segs = segment_list(total, segment)
    emit(f"只读分段扫描 {dev}：{len(segs)} 段 × {gib(segment):.1f} GiB；已完成 {len(done)} 段")
    if done:
        emit(f"从检查点继续，跳过 {len(done)} 段（约 {len(done) * 100 // max(1, len(segs))}%）")
    emit("提示：进程进入 D 状态是坏道读超时，只能等待或重启，不要反复上电试探")
    t0 = time.time()

    def finish_cancel():
        cp["interrupted"] = True
        cp["updated"] = _iso_now()
        save_checkpoint(cp_path, cp)

    try:
        for i, (s, e) in enumerate(segs):
            if i in done:
                continue
            sf = segment_bad_file(bad_file, i)
            emit(f"[{i + 1}/{len(segs)}] LBA {s}-{e}（{gib(e - s + 1):.1f} GiB）")
            with open(sf, "w") as bf, open(prog_file, "w") as pf:
                cmd = ["badblocks", "-sv", "-b", str(block_size),
                       "-c", str(blocks_at_once), dev,
                       str(e // ratio), str(s // ratio)]
                p = subprocess.Popen(cmd, stdout=bf, stderr=pf)
                while p.poll() is None:
                    if cancel is not None and cancel.is_set():
                        p.terminate()
                        try:
                            p.wait(timeout=10)
                        except subprocess.TimeoutExpired:
                            p.kill()
                            p.wait()
                        finish_cancel()
                        raise ScanCancelled(
                            f"已停止：完成 {len(done)}/{len(segs)} 段，下次启动自动继续")
                    time.sleep(1)
                rc = p.wait()
            if rc not in (0, 1):
                finish_cancel()
                raise RuntimeError(f"第 {i + 1} 段异常退出（{rc}），未标记完成，可重试")
            done.add(i)
            cp["done"] = sorted(done)
            cp["bad_files"][str(i)] = sf
            cp["updated"] = _iso_now()
            cp["interrupted"] = False
            save_checkpoint(cp_path, cp)
    except KeyboardInterrupt:
        finish_cancel()
        raise ScanCancelled(f"已中断：完成 {len(done)}/{len(segs)} 段，下次启动自动继续")

    blocks = []
    for i in sorted(done):
        sf = cp["bad_files"].get(str(i)) or segment_bad_file(bad_file, i)
        if os.path.exists(sf):
            blocks.extend(b * ratio for b in read_bad_file(sf))
    for x in extra_bad or []:
        blocks.append(int(x))
    blocks = sorted(set(blocks))
    with open(bad_file, "w") as f:
        for b in blocks:
            f.write(str(b) + "\n")
    emit(f"扫描完成：共 {len(blocks)} 个坏块，耗时 {int(time.time() - t0)} 秒；结果 {bad_file}")
    return blocks


def scan_status(dev, bad_file="badblocks-sdb.txt", segment=SEGMENT_SECTORS):
    """读取检查点状态，供 UI 显示续扫进度。"""
    _, cp_path, _ = scan_paths(bad_file)
    cp = load_checkpoint(cp_path)
    try:
        total = total_sectors(dev)
        ident = device_identity(dev)
        accessible = True
    except SystemExit:
        # 非 root 或设备不可访问时仅展示检查点，不让接口静默断开
        total = int(cp.get("total") or 0) if cp else 0
        ident = None
        accessible = False
    segs = segment_list(total, segment) if total else []
    if not cp:
        return {"exists": False, "device": dev, "segments": len(segs), "done": 0,
                "percent": 0, "bad_count": 0, "interrupted": False,
                "identity_ok": False, "updated": None, "accessible": accessible}
    done = set(cp["done"])
    ratio = max(1, int(cp.get("block_size", SECTOR)) // SECTOR)
    bad = 0
    for i in done:
        sf = cp["bad_files"].get(str(i)) or segment_bad_file(bad_file, i)
        if os.path.exists(sf):
            bad += len(set(b * ratio for b in read_bad_file(sf)))
    return {"exists": True, "device": dev, "segments": len(segs), "done": len(done),
            "percent": round(len(done) * 100 / max(1, len(segs)), 1), "bad_count": bad,
            "interrupted": bool(cp.get("interrupted")),
            "identity_ok": ident is not None and cp.get("identity") == ident,
            "updated": cp.get("updated"), "accessible": accessible}


def reset_scan(bad_file="badblocks-sdb.txt"):
    """清除检查点与全部分段结果，下次从头扫描。"""
    _, cp_path, prog_file = scan_paths(bad_file)
    files = [cp_path, prog_file, bad_file] + glob.glob(bad_file + ".seg*.txt")
    removed = []
    for p in files:
        if os.path.exists(p):
            os.remove(p)
            removed.append(os.path.basename(p))
    return removed


def collect_scan_blocks(dev, bad_file):
    """汇总已完成分段的坏块，供状态/可视化/聚类复用（只读）。"""
    cp = load_checkpoint(scan_paths(bad_file)[1])
    try:
        total = total_sectors(dev)
        accessible = True
    except SystemExit:
        total = int(cp.get("total") or 0) if cp else 0
        accessible = False
    if not total:
        return {"total": 0, "blocks": [], "segments": [], "cp": cp,
                "accessible": accessible, "segment": SEGMENT_SECTORS}
    segment = int(cp.get("segment") or SEGMENT_SECTORS) if cp else SEGMENT_SECTORS
    ratio = max(1, int(cp.get("block_size", SECTOR)) // SECTOR) if cp else 1
    done = set(cp["done"]) if cp else set()
    blocks = []
    segs = []
    for i, (s, e) in enumerate(segment_list(total, segment)):
        sf = (cp["bad_files"].get(str(i)) if cp else None) or segment_bad_file(bad_file, i)
        vals = []
        if i in done and os.path.exists(sf):
            vals = sorted(set(b * ratio for b in read_bad_file(sf)))
            blocks.extend(vals)
        segs.append({"i": i, "s": s, "e": e, "bad": len(vals), "done": i in done})
    return {"total": total, "blocks": sorted(set(blocks)), "segments": segs,
            "cp": cp, "accessible": accessible, "segment": segment}


QUICK_BLOCK_SIZE = 4096                 # 4K 块：读次数降为 512B 的 1/8
QUICK_RADIUS_SECTORS = 16 * 1024 * 2    # 坏点前后各 16 MiB（2048 扇区/MiB）
QUICK_SAMPLE_STEP = 1024 * 1024 * 2     # 每 1 GiB 抽样一次（2097152 扇区）
QUICK_SAMPLE_SIZE = 8 * 1024 * 2        # 每次抽 8 MiB（原先误写为 8 GiB，导致全盘扫描）


def merge_ranges(ranges, total=None):
    out = []
    for s, e in sorted(ranges):
        s = max(0, s)
        if total is not None:
            e = min(total - 1, e)
        if e < s:
            continue
        if out and s <= out[-1][1] + 1:
            out[-1][1] = max(out[-1][1], e)
        else:
            out.append([s, e])
    return [tuple(x) for x in out]


def focus_ranges(lbas, total, radius=QUICK_RADIUS_SECTORS):
    return merge_ranges([(l - radius, l + radius) for l in lbas
                         if 0 <= l < total], total)


def sample_ranges(total, focus, step=QUICK_SAMPLE_STEP, size=QUICK_SAMPLE_SIZE):
    out = []
    cur = 0
    while cur < total:
        s, e = cur, min(cur + size, total) - 1
        if not any(e >= fs and s <= fe for fs, fe in focus):
            out.append((s, e))
        cur += step
    return out


def scan_ranges(dev, ranges, out_file, block_size=QUICK_BLOCK_SIZE,
                blocks_at_once=DEFAULT_BLOCKS_AT_ONCE, cancel=None, out=None):
    """按指定 LBA 区间只读扫描；返回 512B LBA 单位的坏块列表。"""
    def emit(s):
        if out:
            out(str(s))
        else:
            print(s, flush=True)

    preflight(dev, need_root=True)
    if logical_sector_size(dev) != SECTOR:
        die(f"{dev} 逻辑扇区不是 512B；本套件按 512B 定址，拒绝扫描以免算错 LBA")
    if not shutil.which("badblocks"):
        die("缺少 badblocks")
    total = total_sectors(dev)
    ratio = max(1, block_size // SECTOR)
    _, _, prog_file = scan_paths(out_file)
    covered = sum(e - s + 1 for s, e in ranges)
    emit(f"快速扫描 {len(ranges)} 个区间，共 {gib(covered):.2f} GiB（块大小 {block_size}B）")
    with open(out_file, "w") as bf, open(prog_file, "w") as pf:
        for i, (s, e) in enumerate(ranges, 1):
            bb_s, bb_e = s // ratio, e // ratio
            emit(f"[{i}/{len(ranges)}] LBA {s}-{e}")
            cmd = ["badblocks", "-sv", "-b", str(block_size), "-c", str(blocks_at_once),
                   dev, str(bb_e), str(bb_s)]
            p = subprocess.Popen(cmd, stdout=bf, stderr=pf)
            while p.poll() is None:
                if cancel is not None and cancel.is_set():
                    p.terminate()
                    try:
                        p.wait(timeout=10)
                    except subprocess.TimeoutExpired:
                        p.kill()
                        p.wait()
                    raise ScanCancelled(f"快速扫描已停止，完成 {i - 1}/{len(ranges)} 个区间")
                time.sleep(0.5)
            rc = p.wait()
            if rc not in (0, 1):
                die(f"区间 {i} badblocks 异常退出（{rc}）")
    return sorted(set(b * ratio for b in read_bad_file(out_file)))


def quick_scan(dev, lbas=None, bad_file="badblocks-quick.txt",
               radius=QUICK_RADIUS_SECTORS, sample_step=QUICK_SAMPLE_STEP,
               sample_size=QUICK_SAMPLE_SIZE, no_sample=False,
               block_size=QUICK_BLOCK_SIZE, cancel=None, out=None):
    """快速定位：SMART 错误 LBA 附近重点扫 + 全盘稀疏抽样。

    结果不是全盘确认，只用于快速判断坏区分布、生成临时隔离方案。
    """
    def emit(s):
        if out:
            out(str(s))
        else:
            print(s, flush=True)

    total = total_sectors(dev)
    if not lbas:
        try:
            import datetime
            from .smart import capture
            snap = capture(dev, datetime.datetime.now().isoformat(timespec="seconds"))
            lbas = [e.lba for e in snap.errors]
        except SystemExit:
            lbas = []
    lbas = sorted(set(int(x) for x in (lbas or []) if 0 <= int(x) < total))
    if not lbas:
        die("没有可用 LBA：请用 --lba 指定，或先做 SMART 自检")
    focus = focus_ranges(lbas, total, radius)
    sample = [] if no_sample else sample_ranges(total, focus, sample_step, sample_size)
    ranges = focus + sample
    emit(f"SMART 坏点 {len(lbas)} 个，重点区 {len(focus)} 段；抽样 {len(sample)} 段")
    blocks = scan_ranges(dev, ranges, bad_file, block_size=block_size,
                         cancel=cancel, out=out)
    isolated = isolate_ranges(blocks, total)
    spans = good_spans(isolated, total)
    covered = sum(e - s + 1 for s, e in ranges)
    emit(f"快速扫描发现 {len(blocks)} 个坏块，覆盖 {gib(covered):.2f} GiB"
         f"（全盘 {covered * 100 / total:.2f}%）")
    emit("注意：重点+抽样不等于全盘确认；写分区表前建议再跑一次全盘分段扫描。")
    return {"blocks": blocks, "focus": focus, "sample": sample,
            "isolated": isolated, "spans": spans, "total": total,
            "coverage": covered}


def isolation_with_info(blocks, total, method=None, eps_mib=None,
                        min_samples=None, margin_mib=None, max_parts=None):
    """自动聚类生成隔离区间与决策元数据。

    固定间隔法已移除：用户不再需要选择算法，也不需要填写 eps / min_samples。
    `method`、`eps_mib`、`min_samples` 形参仅为兼容旧调用点保留，会被忽略；
    真正可调的只有 margin（安全边距）与 max_parts（可用分区数上限）。
    """
    from . import cluster
    margin = int(margin_mib * 1024 * 2) if margin_mib else MARGIN
    eps = int(eps_mib * 1024 * 2) if eps_mib else cluster.DEFAULT_EPS_SECTORS
    # 产品硬约束：可用分区最多 MAX_PARTS 个。调用方传更大也只按上限执行。
    parts = max(1, min(int(max_parts or MAX_PARTS), MAX_PARTS))
    info = cluster.auto_isolation(blocks, total, max_parts=parts,
                                  margin=margin, align=ALIGN,
                                  min_span=MIN_SPAN, eps=eps)
    info["method"] = "auto-cluster"
    info["bad_count"] = len(set(int(b) for b in (blocks or [])))
    # 兼容旧字段：places 与 clusters 同一份数据，自动聚类不再产生“噪声点”
    info["clusters"] = info["places"]
    info["noise"] = []
    info["noise_count"] = 0
    info["quality"]["cluster_ranges"] = len(info["ranges"])
    if method and method not in ("auto", "auto-cluster"):
        info["params"]["ignored_method"] = method
    return info


def isolate_ranges(blocks, total, method=None, eps_mib=None,
                   min_samples=None, margin_mib=None, max_parts=None):
    """兼容旧调用：返回隔离区间列表。内部统一走自动聚类。

    参数说明见 isolation_with_info；method/eps_mib/min_samples 传了也不生效。
    """
    return isolation_with_info(blocks, total, method, eps_mib, min_samples,
                               margin_mib, max_parts)["ranges"]


def good_spans(isolated, total, min_span=None):
    """可用分区（1 MiB 对齐；小于 min_span 的好区不建分区，避免碎片）。"""
    from . import cluster
    return cluster.spans_for(isolated, total, ALIGN, min_span or MIN_SPAN)


def gib(sectors):
    return sectors * SECTOR / 1024 ** 3


def show_plan(dev, total, bad_count, isolated, spans):
    print(f"\n设备 {dev}　容量 {gib(total):.1f} GiB　坏扇区 {bad_count} 个")
    print(f"隔离区 {len(isolated)} 段　可用区 {len(spans)} 段\n")
    for i, (s, e) in enumerate(isolated, 1):
        print(f"  隔离 {i}: LBA {s}-{e}　{gib(e - s + 1):.3f} GiB（不建分区）")
    print("\n建议分区（1 MiB 对齐）:")
    for i, (s, e) in enumerate(spans, 1):
        print(f"  sgdisk -n {i}:{s}:{e} -c {i}:cold-{i:02d} {dev}")
    print()


def save_plan(dev, total, bad_count, isolated, spans, path=PLAN_FILE, extra=None):
    import datetime
    import json
    ident = devid.identity(dev)
    data = {
        "schema": "diskguard/partition-plan/1",
        "created_at": datetime.datetime.now().isoformat(timespec="seconds"),
        "device": dev, "uuid": ident["uuid"], "serial": ident["serial"],
        "total_sectors": total, "bad_count": bad_count,
        "isolated": isolated, "spans": spans,
    }
    if extra:
        data.update(extra)
    with open(path, "w") as f:
        json.dump(data, f, ensure_ascii=False, indent=2)
    print(f"方案已保存: {path}（未写盘）")


def load_plan(path=PLAN_FILE):
    import json
    if not os.path.exists(path):
        die(f"找不到 {path}，请先执行 scan")
    with open(path) as f:
        return json.load(f)


def plan_binds_to(plan, dev):
    """方案是不是这块盘的。有 uuid 就按 uuid 判，旧方案退回「名字 + 容量」。

    这是换插槽最容易踩的坑：方案按 /dev/sdb 生成，盘插到另一个口变成 sdc 后
    名字对不上被拒；更糟的是另一块盘此时占了 sdb，名字对得上但盘已换。
    """
    ident = devid.identity(dev)
    if plan.get("uuid"):
        level, _note = devid.match({"uuid": plan["uuid"],
                                    "serial": plan.get("serial"),
                                    "device": plan.get("device")}, ident)
        return level in ("uuid", "serial", "wwn")
    return (plan.get("device") == dev
            and int(plan.get("total_sectors") or 0) == total_sectors(dev))


def apply(dev, plan, ex: Executor, note_format=False):
    if not shutil.which("sgdisk"):
        die("缺少 sgdisk（gdisk 包）")
    if not plan_binds_to(plan, dev):
        if plan.get("uuid"):
            die(f"方案属于另一块盘（{plan['uuid']}，当前 {dev} 是 "
                f"{devid.identity(dev)['uuid']}），拒绝写盘；请重新扫描生成方案")
        die(f"旧方案没有稳定标识，且 {plan.get('device')} 与 {dev} 对不上；"
            "换过插槽的话请重新 scan 生成方案")
    total = total_sectors(dev)
    if total != plan["total_sectors"]:
        die("设备大小与方案不一致，请重新扫描")
    # DRY-RUN 只输出命令、不写盘，允许在分区已挂载时预览；
    # 真正写盘（ex.apply=True）仍强制要求先卸载，避免毁掉正在使用的数据。
    preflight(dev, need_root=True, allow_mounted=not ex.apply)
    show_plan(dev, total, plan["bad_count"],
              [tuple(x) for x in plan["isolated"]],
              [tuple(x) for x in plan["spans"]])
    ex.run(["sgdisk", "--zap-all", dev], "清空分区表", write=True,
           danger=True, phrase="DESTROY")
    for i, (s, e) in enumerate(plan["spans"], 1):
        ex.run(["sgdisk", "-n", f"{i}:{s}:{e}", "-c", f"{i}:cold-{i:02d}", dev],
               f"创建分区 {i}", write=True)
    ex.run(["sgdisk", "-p", dev], "复核分区表")
    if not note_format:
        ex.note("格式化请自行决定，例如 mkfs.ext4 -F -b 4096 <分区>；随后用 repair checksum/verify 验收。")
