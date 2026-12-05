"""数据抢救：位镜像 → 镜像内只读挂载 → 清单 → 提取 → 校验 → 报告。

三条规则贯穿全部实现，对应 docs/PRD-data-rescue.md：

1. **原盘只读一次**：ddrescue 顺序读、遇坏跳过、回头回填；之后所有挂载与遍历
   都发生在镜像上。坏盘上直接只读挂载并不安全——挂载会遍历元数据、反复读同一
   批坏区，容易加速坏区扩散。
2. **覆盖率必须可见**：镜像里没救回的字节被 ddrescue 填零，文件系统读起来是
   "成功"的，文件内容其实已错。所以报告不能只写"SHA-256 通过"，必须同时给出
   覆盖率与未救回区间（见 report 的局限说明）。
3. **写目标盘默认 DRY-RUN**：镜像与提取都要 --apply；危险动作另需 --yes。
"""

import datetime
import fcntl
import json
import os
import re
import shlex
import shutil
import stat
import subprocess
from contextlib import contextmanager

from . import identity as devid
from .identity import parent_disk
from .safety import Executor, JobCancelled, audit, die, preflight, require_root

SCHEMA = "diskguard/rescue/1"

SECTOR = 512
DEFAULT_RETRIES = 3
DEFAULT_TIMEOUT = 90

# FR-04：镜像按整盘容量留 5% 余量（map 与元数据），提取按清单总大小留 15%。
SPACE_FACTOR_IMAGE = 1.05
SPACE_FACTOR_EXTRACT = 1.15

MOUNT_ROOT = "/mnt/diskguard-rescue"
SKIP_DIRS = {"$RECYCLE.BIN", "System Volume Information", ".Trash-1000"}

# 当前正在跑的 Executor。Web UI 需要它来中止 ddrescue（发 SIGINT 让它写完 map），
# 而 Executor 是在 cmd_image 内部创建的，外面拿不到引用。
CURRENT_EXEC = {"ex": None}

# 与 migrate 子命令保持同一份白名单，避免两条链路"能不能搬"判断不一致。
DEFAULT_EXTS = [".doc", ".docx", ".pdf", ".txt", ".md", ".xls", ".xlsx", ".ppt",
                ".pptx", ".csv", ".jpg", ".jpeg", ".png", ".heic", ".raw",
                ".zip", ".7z", ".json", ".yaml", ".yml"]

# ddrescue map 状态字符：rescued / bad-sector / non-trimmed / non-scraped / non-tried
STATUS_KEYS = {"+": "rescued", "-": "bad_sector", "/": "non_trimmed",
               "*": "non_scraped", "?": "nontried"}
STATUS_LABELS = {
    "rescued": "已救回",
    "bad_sector": "确认坏区",
    "non_trimmed": "坏区未裁剪",
    "non_scraped": "坏区未刮擦",
    "nontried": "未尝试",
}


class RescueError(SystemExit):
    """带错误码的退出。错误码表见 PRD 7.3，新增码必须同步文档。

    注意：基类 SystemExit 的 `.code` 会被构造参数覆盖成整段消息，所以
    错误码另存为 `err_code`。曾经 `.code` 读到的是消息文本，前端拿它当
    错误码展示，排查时会误判。
    """

    def __init__(self, code, message):
        super().__init__(f"错误 [{code}]: {message}")
        self.err_code = code
        self.message = message


def fail(code, message):
    raise RescueError(code, message)


# --------------------------------------------------------------------------- 基础工具

def now():
    return datetime.datetime.now().isoformat(timespec="seconds")


def have(tool):
    return bool(shutil.which(tool))


def fmt_bytes(n):
    n = float(n or 0)
    for unit in ("B", "KiB", "MiB", "GiB", "TiB"):
        if abs(n) < 1024 or unit == "TiB":
            return f"{n:.2f} {unit}" if unit != "B" else f"{int(n)} B"
        n /= 1024


def _run(cmd, check=False, code="E-RS-000"):
    p = subprocess.run(cmd, text=True, stdout=subprocess.PIPE,
                       stderr=subprocess.PIPE)
    if check and p.returncode:
        detail = (p.stderr or p.stdout).strip()
        fail(code, f"命令失败（{p.returncode}）: {shlex.join(cmd)}\n  {detail}")
    return p


def _same_device(a, b):
    try:
        sa, sb = os.stat(a), os.stat(b)
    except OSError:
        return False
    if stat.S_ISBLK(sa.st_mode) and stat.S_ISBLK(sb.st_mode):
        return sa.st_rdev == sb.st_rdev
    return sa.st_dev == sb.st_dev and sa.st_ino == sb.st_ino


# --------------------------------------------------------------------------- 设备身份

def physical_disks(disk, depth=0):
    """沿 sysfs slaves 递归找物理盘，处理 dm/md 上的文件系统。"""
    if depth > 3:
        return {disk}
    holders = f"/sys/block/{disk}/slaves"
    if not os.path.isdir(holders):
        return {disk}
    slaves = os.listdir(holders)
    if not slaves:
        return {disk}
    out = set()
    for s in slaves:
        out |= physical_disks(parent_disk(s), depth + 1)
    return out or {disk}


def mount_source_for(path):
    """path 所在挂载点的设备源，取最长前缀匹配。"""
    real = os.path.realpath(path)
    best, best_len = None, -1
    with open("/proc/mounts") as f:
        for line in f:
            parts = line.split()
            if len(parts) < 2:
                continue
            mp = parts[1].replace("\\040", " ")
            if real == mp or real.startswith(mp.rstrip("/") + "/"):
                if len(mp) > best_len:
                    best, best_len = parts[0], len(mp)
    return best


def same_disk(a, b):
    if not a or not b:
        return False
    return bool(physical_disks(parent_disk(a)) & physical_disks(parent_disk(b)))


def device_identity(dev):
    """委托 identity：返回 uuid / serial / model / capacity / tag。

    uuid 是镜像归属的唯一依据（换插槽后 sdX 会变，uuid 不变）；tag 只作目录名，
    沿用历史规则（序列号优先），已有 rescues/<tag>/ 不会被改名。
    """
    ident = devid.identity(dev)
    if not ident["capacity_bytes"]:
        fail("E-RS-002", f"读不到 {dev} 容量，确认设备存在且为块设备")
    return ident


# --------------------------------------------------------------------------- 目标校验

def free_bytes(path):
    st = os.statvfs(path)
    return st.f_bavail * st.f_frsize


def check_target(dev, target, need_bytes, what="镜像"):
    """FR-05 + FR-04：拒绝写回源盘、写系统盘、空间不足。

    target 可以是已存在的目录，也可以是待创建的目录（校验其父目录）。
    dev 为 None 表示不知道源盘（手工拷贝来的镜像），只做空间校验。
    """
    real = os.path.abspath(target)
    probe = real if os.path.isdir(real) else os.path.dirname(real)
    if not os.path.isdir(probe):
        fail("E-RS-001", f"目标目录不存在: {probe}")

    if dev:
        src = mount_source_for(probe)
        if src and same_disk(src, dev):
            fail("E-RS-002",
                 f"{what}目标 {real} 位于源盘 {dev} 上（挂载源 {src}）。"
                 f"\n  抢救必须写到另一块盘：写到源盘会把坏盘上仅存的空间继续消耗掉。")

        if os.path.exists(real) and stat.S_ISBLK(os.stat(real).st_mode):
            if _same_device(real, dev):
                fail("E-RS-002", f"{what}目标就是源盘 {dev}，请换一块盘")
            root_src = mount_source_for("/")
            if root_src and same_disk(real, root_src):
                fail("E-RS-003", f"{what}目标是承载根文件系统的盘 {real}，拒绝写入")

    free = free_bytes(probe)
    if need_bytes > free:
        gap = need_bytes - free
        fail("E-RS-001",
             f"{what}空间不足：需要 {fmt_bytes(need_bytes)}，可用 {fmt_bytes(free)}，"
             f"缺口 {fmt_bytes(gap)}"
             f"\n  提示：换一块更大的盘，或先清理 {probe} 上的其他数据。")
    return {"free_bytes": free, "need_bytes": need_bytes}


# --------------------------------------------------------------------------- 镜像元数据

def sidecar(image, name):
    return os.path.join(os.path.dirname(image), name)


def load_meta(image):
    try:
        with open(sidecar(image, "meta.json")) as f:
            return json.load(f)
    except (OSError, ValueError):
        return None


def save_meta(image, meta):
    meta["updated"] = now()
    path = sidecar(image, "meta.json")
    tmp = path + ".tmp"
    with open(tmp, "w") as f:
        json.dump(meta, f, ensure_ascii=False, indent=2)
    os.replace(tmp, path)


def _set_stage(meta, name, data):
    """续传时同一阶段会重跑，按 name 覆盖而不是堆叠。"""
    stages = [s for s in meta.get("stages", []) if s.get("name") != name]
    meta["stages"] = stages + [data]


@contextmanager
def image_lock(image):
    """同一镜像只允许一个写任务，避免两个 ddrescue 抢同一个 map。"""
    path = sidecar(image, ".lock")
    fd = os.open(path, os.O_CREAT | os.O_RDWR, 0o600)
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            fail("E-RS-010", f"该镜像已有任务在运行（锁 {path}）。"
                             f"\n  确认没有 ddrescue 在跑后，删除锁文件再试。")
        yield
    finally:
        try:
            fcntl.flock(fd, fcntl.LOCK_UN)
        finally:
            os.close(fd)


def resolve_image(path):
    """接受 image.img 路径或 <tag> 目录。"""
    p = os.path.abspath(path)
    if os.path.isdir(p):
        img = os.path.join(p, "image.img")
        if os.path.exists(img):
            return img
        fail("E-RS-004", f"{p} 目录下没有 image.img，先执行 rescue image")
    if not os.path.exists(p):
        fail("E-RS-004", f"镜像不存在: {p}\n  先执行：diskguard rescue image <dev> --to <dir> --apply --yes")
    return p


def read_partition_table(image):
    """解析镜像内 GPT。返回 [] 表示无有效分区表。"""
    if not have("sgdisk"):
        fail("E-RS-000", "缺少 sgdisk（gdisk 包），无法解析镜像分区表")
    p = _run(["sgdisk", "-p", image])
    if p.returncode:
        return []
    rows = []
    for line in p.stdout.splitlines():
        m = re.match(r"^\s*(\d+)\s+(\d+)\s+(\d+)\s+([\d.]+)\s+([A-Za-z]+)\s+"
                     r"([0-9A-Fa-f]{4})\s*(.*)$", line)
        if not m:
            continue
        index, start, end = int(m.group(1)), int(m.group(2)), int(m.group(3))
        rows.append({
            "index": index,
            "start_lba": start,
            "end_lba": end,
            "start_bytes": start * SECTOR,
            "size_bytes": (end - start + 1) * SECTOR,
            "code": m.group(6),
            "label": m.group(7).strip(),
        })
    return rows


# --------------------------------------------------------------------------- map 解析

def parse_map(mapfile):
    """把 ddrescue map 解析成覆盖率与未救回区间。

    map 是十六进制：首行 `pos status pass`，其后每行 `start size status`。
    单位是字节。返回 None 表示还没有 map。
    """
    if not os.path.exists(mapfile):
        return None
    segs = []
    with open(mapfile) as f:
        for line in f:
            line = line.strip()
            if not line or line.startswith("#"):
                continue
            parts = line.split()
            if len(parts) < 3:
                continue  # current_pos 行
            try:
                start, size = int(parts[0], 16), int(parts[1], 16)
            except ValueError:
                continue
            segs.append((start, size, parts[2][:1]))

    agg = {k: 0 for k in STATUS_KEYS.values()}
    for _, size, st in segs:
        agg[STATUS_KEYS.get(st, "nontried")] += size

    total = sum(size for _, size, _ in segs)
    bad = agg["bad_sector"] + agg["non_trimmed"] + agg["non_scraped"]
    unrescued = merge_ranges([(s, s + sz) for s, sz, st in segs if st != "+"])
    unrescued_tried = merge_ranges(
        [(s, s + sz) for s, sz, st in segs if st in "-/*"])
    return {
        "total": total,
        "rescued": agg["rescued"],
        "bad": bad,
        "nontried": agg["nontried"],
        "detail": agg,
        "segments": len(segs),
        "unrescued": unrescued,
        "unrescued_tried": unrescued_tried,
        "coverage": {
            "rescued": round(agg["rescued"] / total, 6) if total else 0.0,
            "bad": round(bad / total, 6) if total else 0.0,
            "nontried": round(agg["nontried"] / total, 6) if total else 0.0,
        },
    }


def merge_ranges(ranges):
    """合并相邻/重叠区间，返回 [[start, end], ...]（end 不含）。"""
    out = []
    for start, end in sorted(ranges):
        if out and start <= out[-1][1]:
            out[-1][1] = max(out[-1][1], end)
        else:
            out.append([start, end])
    return out


def read_badblocks(path):
    """读已知坏块表，每行一个 512B LBA，忽略注释与非数字行。"""
    out = []
    with open(path) as f:
        for line in f:
            line = line.split("#")[0].strip()
            if not line:
                continue
            for tok in line.split():
                if tok.isdigit():
                    out.append(int(tok))
    return sorted(set(out))


def align_coverage(cov, capacity):
    """map 只覆盖前一段时（中断、超时、ddrescue 提前退出），把缺失部分算未尝试。

    分母必须用整盘容量。用 map 段总和当分母会高估覆盖率——这是最危险的
    失真方向：用户会以为「99% 可救」，实际只读了 60%。
    """
    if not cov or capacity <= cov["total"]:
        return cov
    out = dict(cov)
    out["detail"] = dict(cov["detail"])
    gap = capacity - cov["total"]
    out["detail"]["nontried"] = out["detail"].get("nontried", 0) + gap
    out["nontried"] = cov["nontried"] + gap
    out["total"] = capacity
    out["unrescued"] = merge_ranges(list(cov["unrescued"]) + [[cov["total"], capacity]])
    out["coverage"] = {
        "rescued": round(out["rescued"] / capacity, 6),
        "bad": round(out["bad"] / capacity, 6),
        "nontried": round(out["nontried"] / capacity, 6),
    }
    return out


def crosscheck_badblocks(coverage, capacity, bad_file):
    """FR-09：已知坏块必须落在未救回区间内，否则说明 map 与这块盘对不上。"""
    lbas = read_badblocks(bad_file)
    if not lbas:
        return None
    ranges = coverage["unrescued"]
    uncovered = []
    for lba in lbas:
        byte = lba * SECTOR
        if byte >= capacity:
            uncovered.append(lba)
            continue
        if not any(a <= byte < b for a, b in ranges):
            uncovered.append(lba)
    return {"file": bad_file, "checked": len(lbas),
            "covered": len(lbas) - len(uncovered),
            "uncovered": uncovered[:50], "matches": not uncovered}


def auto_bad_file(dev, image):
    """优先用扫描结果做交叉校验；找不到就返回 None，不阻塞镜像。"""
    name = os.path.basename(dev)
    ident = device_identity(dev)
    candidates = [
        sidecar(image, "badblocks.txt"),
        os.path.join("plans", f"badblocks_{name}.txt"),
        os.path.join("plans", f"badblocks_{ident['tag']}.txt"),
        os.path.join("plans", f"badblocks_{devid.uuid_tag(ident['uuid'])}.txt"),
        f"badblocks_{name}.txt",
        f"badblocks_{ident['tag']}.txt",
    ]
    for c in candidates:
        if os.path.exists(c) and os.path.getsize(c) > 0:
            return c
    return None


# --------------------------------------------------------------------------- image

def cmd_image(args):
    """位镜像。两轮 ddrescue：先跳过坏区抢数据，再有限重试坏区。

    源默认必须是块设备。`--allow-file-source` 允许对镜像文件再做一次镜像：
    用于演练、CI 验证，或在别处生成的副本上复算覆盖率，会记 WARN。
    """
    dev = args.dev
    if not os.path.exists(dev):
        fail("E-RS-002", f"{dev} 不存在（请在宿主机真实终端运行）")

    is_file = stat.S_ISREG(os.stat(dev).st_mode)
    if is_file and not args.allow_file_source:
        fail("E-RS-002",
             f"{dev} 是普通文件，不是块设备。\n"
             "  对镜像副本再做镜像（演练 / 复算覆盖率）请显式加 --allow-file-source。")

    ident = device_identity(dev)
    outdir = os.path.abspath(args.to)
    rdir = os.path.join(outdir, ident["tag"])
    image = os.path.join(rdir, "image.img")
    mapf = image + ".map"
    cap = ident["capacity_bytes"]

    existing = os.path.getsize(image) if os.path.exists(image) else 0
    need = max(0, int(cap * SPACE_FACTOR_IMAGE) - existing)
    check_target(dev, outdir, need)

    resume = os.path.exists(mapf) and os.path.exists(image) and not args.restart
    print(f"源盘: {ident['device']}  {ident['model']}  序列 {ident['serial'] or '(无)'}")
    if ident.get("file"):
        print("标识: 普通文件源（演练 / 复算），镜像按文件路径归属")
    else:
        print(f"标识: {ident['uuid']}（换插槽后 sdX 会变，镜像按此标识归属）")
    print(f"容量: {fmt_bytes(cap)}　镜像目录: {rdir}")
    if existing:
        print(f"已有镜像: {fmt_bytes(existing)}（map {'存在' if os.path.exists(mapf) else '缺失'}）"
              f"{'，将续传' if resume else ''}")
    print(f"目标可用: {fmt_bytes(free_bytes(outdir if os.path.isdir(outdir) else os.path.dirname(outdir)))}"
          f"　预计需要: {fmt_bytes(int(cap * SPACE_FACTOR_IMAGE))}")

    if not args.apply:
        flags = [] if resume else ["-f"]
        print("\nDRY-RUN 将要执行：")
        print(f"  ddrescue {' '.join(flags + ['-n'])} {dev} {image} {mapf}")
        print(f"  ddrescue -d -r{args.retries} -T {args.timeout} {dev} {image} {mapf}")
        print("加 --apply 才执行；第二轮坏区重试可能很慢，加 --yes 可免交互确认。")
        return

    require_root()
    if is_file:
        audit(f"WARN FILE SOURCE {dev}")
    else:
        preflight(dev, allow_mounted=args.allow_mounted)
    if args.allow_mounted:
        audit(f"WARN MOUNTED {dev}")

    if not have("ddrescue"):
        fail("E-RS-000", "缺少 ddrescue（gddrescue 包）：sudo apt install gddrescue")

    os.makedirs(rdir, mode=0o700, exist_ok=True)
    os.chmod(rdir, 0o700)

    with image_lock(image):
        if args.restart:
            if not args.yes:
                fail("E-RS-002", "--restart 会删除已有镜像与 map，需同时加 --yes")
            for p in (image, mapf):
                if os.path.exists(p):
                    os.chmod(p, 0o600)
                    os.remove(p)
            resume = False

        meta = load_meta(image) or {
            "schema": SCHEMA, "device": dev, "tag": ident["tag"],
            "uuid": ident["uuid"], "by_id": ident["by_id"], "wwn": ident["wwn"],
            "aliases": ident["aliases"],
            "model": ident["model"], "serial": ident["serial"],
            "capacity_bytes": cap, "state": "new",
            "started": now(), "stages": [], "coverage": None,
            "unrescued": [], "map_matches_badblocks": None,
        }
        meta.update({"device": dev, "capacity_bytes": cap, "state": "imaging"})
        # 换过插槽再续传时 uuid 不变；不一致说明这个目录里的镜像是另一块盘的，
        # 续传会把两块盘的数据混进同一个 image.img。
        old_uuid = meta.get("uuid")
        if old_uuid:
            level, _note = devid.match({"uuid": old_uuid, "serial": meta.get("serial"),
                                        "wwn": meta.get("wwn")}, ident)
            if level is None:
                fail("E-RS-014",
                     f"{rdir} 里的镜像属于另一块盘（{old_uuid}），当前源盘是 {ident['uuid']}。\n"
                     "  同一块盘换插槽不会改变标识；确认是否选错源盘，或换一个 --to 目录。")
        devid.stamp(meta, ident)
        save_meta(image, meta)

        ex = Executor(apply=True, assume_yes=args.yes,
                      stream=getattr(args, "stream", False))
        ex.graceful_cancel = True   # ddrescue 需要 SIGINT 才会把进度写进 map
        CURRENT_EXEC["ex"] = ex
        audit(f"RESCUE IMAGE START {dev} -> {rdir}")
        interrupted = False
        try:
            pass1 = ["ddrescue"] + ([] if resume else ["-f"]) + [
                "-n", "-T", str(args.timeout), dev, image, mapf]
            t0 = datetime.datetime.now()
            ex.run(pass1, "第一轮：快速读取，遇坏区跳过")
            _set_stage(meta, "pass1", {
                "name": "pass1", "done": True,
                "seconds": int((datetime.datetime.now() - t0).total_seconds()),
                "retries": 0,
            })
            save_meta(image, meta)

            pass2 = ["ddrescue", "-d", f"-r{args.retries}",
                     "-T", str(args.timeout), dev, image, mapf]
            t0 = datetime.datetime.now()
            ex.run(pass2, f"第二轮：坏区有限重试（-r{args.retries}）",
                   danger=True, phrase="YES")
            _set_stage(meta, "pass2", {
                "name": "pass2", "done": True,
                "seconds": int((datetime.datetime.now() - t0).total_seconds()),
                "retries": args.retries,
            })
        except (KeyboardInterrupt, JobCancelled):
            interrupted = True
            # ddrescue 收到 SIGINT 会写完 map 再退出；先等它落盘，否则会读到旧 map。
            if ex.proc is not None and ex.proc.poll() is None:
                try:
                    ex.proc.wait(timeout=60)
                except Exception:
                    ex.proc.kill()
            print("\n已中止。ddrescue 已保存 map，再次执行同一命令会从断点续传。")
        except SystemExit:
            meta["state"] = "interrupted"
            save_meta(image, meta)
            audit(f"RESCUE IMAGE CANCEL {ident['tag']} {meta['state']}")
            raise

        cov = parse_map(mapf)
        if cov:
            cov = align_coverage(cov, cap)
            meta["coverage"] = cov["coverage"]
            meta["unrescued"] = cov["unrescued"]
        meta["state"] = "interrupted" if interrupted else "complete"

        bad_file = args.bad_file or auto_bad_file(dev, image)
        if cov and bad_file:
            cc = crosscheck_badblocks(cov, cap, bad_file)
            if cc:
                meta["map_matches_badblocks"] = cc["matches"]
                meta["badblocks_crosscheck"] = cc
        save_meta(image, meta)

        if os.path.exists(image):
            os.chmod(image, 0o444)  # FR-15：镜像只读
        if os.path.exists(mapf):
            os.chmod(mapf, 0o444)

        if cov:
            c = cov["coverage"]
            audit(f"RESCUE IMAGE END {ident['tag']} "
                  f"rescued={c['rescued']*100:.1f}% bad={c['bad']*100:.1f}%")
            print(f"\n覆盖率 {c['rescued']*100:.2f}%　确认坏区 {c['bad']*100:.2f}%"
                  f"　未尝试 {c['nontried']*100:.2f}%")
            print(f"未救回区间 {len(cov['unrescued'])} 段（明细见 meta.json 或 "
                  f"rescue report）")
            if meta.get("badblocks_crosscheck", {}) and not meta["badblocks_crosscheck"]["matches"]:
                print(f"警告 [E-RS-009]: 扫描坏块表 {bad_file} 中有 "
                      f"{len(meta['badblocks_crosscheck']['uncovered'])} 个坏块不在未救回区间内，"
                      f"map 可能来自另一块盘")

        if interrupted:
            audit(f"RESCUE IMAGE CANCEL {ident['tag']} {meta['state']}")
            if getattr(args, "stream", False):
                # 网页点「中止」不是失败：map 已落盘，续跑就接着读。
                raise JobCancelled("镜像已中止，进度已写入 map，重新执行会续传")
            raise SystemExit(130)
        print(f"\n镜像已就绪: {image}（只读 0444）")
        print(f"下一步: diskguard rescue mount {image} --part 1")


# --------------------------------------------------------------------------- mount

def _part_or_fail(parts, index):
    if not parts:
        fail("E-RS-005",
             "镜像内没有有效分区表。\n"
             "  可能原因：原盘无 GPT/MBR、只有裸文件系统，或分区表落在未救回区。\n"
             "  本期不提供签名雕刻（M6.4），可手动用 photorec 对 image.img 处理。")
    if index is None:
        if len(parts) == 1:
            return parts[0]
        listing = "，".join(f"{p['index']}: {fmt_bytes(p['size_bytes'])}" for p in parts)
        fail("E-RS-012", f"镜像有 {len(parts)} 个分区，请用 --part 指定：{listing}")
    for p in parts:
        if p["index"] == index:
            return p
    fail("E-RS-012", f"分区 {index} 不存在，可用: "
                     f"{', '.join(str(p['index']) for p in parts)}")


def _detect_fstype(loopdev):
    p = _run(["blkid", "-o", "value", "-s", "TYPE", loopdev])
    return p.stdout.strip() or None


def do_mount(image, part_index=None, mountpoint=None, quiet=False):
    """镜像分区只读挂载。返回挂载记录，供 inspect/extract/umount 复用。"""
    require_root()
    meta = load_meta(image)
    if not meta:
        fail("E-RS-004", f"{image} 没有 meta.json，不是完整镜像")
    if meta.get("state") == "imaging":
        fail("E-RS-004",
             "该镜像仍在写入中（state=imaging），不要挂载半成品。\n"
             "  等镜像完成，或先中止确认 map 已落盘。")

    parts = read_partition_table(image)
    part = _part_or_fail(parts, part_index)
    mp = os.path.abspath(mountpoint or
                         os.path.join(MOUNT_ROOT, f"{meta['tag']}-p{part['index']}"))
    os.makedirs(mp, exist_ok=True)

    p = _run(["losetup", "-r", "--find", "--show",
              "--offset", str(part["start_bytes"]),
              "--sizelimit", str(part["size_bytes"]), image], check=True,
             code="E-RS-000")
    loopdev = p.stdout.strip()
    if not loopdev:
        fail("E-RS-000", "losetup 未返回 loop 设备，检查 /dev/loop-control 与内核 loop 模块")

    def cleanup():
        _run(["losetup", "-d", loopdev])

    fstype = _detect_fstype(loopdev)
    if fstype in ("crypto_LUKS",):
        cleanup()
        fail("E-RS-006", "该分区是 LUKS 加密卷。本工具不代做解密：\n"
                         f"  cryptsetup luksOpen {loopdev} <name> 后自行挂载，"
                         "或联系持有密钥的人。")
    if fstype in ("LVM2_member",) or (fstype is None and _is_lvm(loopdev)):
        cleanup()
        fail("E-RS-006", "该分区是 LVM 物理卷。本工具不代做激活：\n"
                         "  vgchange -ay <vg> 后自行挂载；镜像内操作需先 losetup 保留 loop 设备。")
    if fstype is None:
        # blkid 认不出类型有两种完全不同的处置：
        #   1) 分区本来就没有文件系统（裸数据/加密容器）→ 只能雕刻；
        #   2) 文件系统超级块损坏 → 在镜像副本上 fsck 修复还有救。
        # 这一步必须分开说，否则用户会把「还有救」的盘当「没救」处理。
        fsc = _run(["fsck", "-n", loopdev])
        probe = ((fsc.stdout or "") + (fsc.stderr or "")).strip()
        cleanup()
        if re.search(r"bad magic|super-?block|损坏|not a valid|invalid", probe, re.I):
            fail("E-RS-011",
                 "分区内文件系统超级块已损坏（blkid 认不出类型）：\n"
                 f"{_indent(probe or '(fsck 无输出)', 4)}\n"
                 "  结论：结构损坏，直接挂载会反复读坏区。\n"
                 "  下一步：把 image.img 复制一份，在副本上跑 fsck -y 修复后只读挂载；\n"
                 "  原始 image.img 不要动，它是唯一证据。")
        fail("E-RS-005",
             "该分区没有可识别的文件系统（blkid 无 TYPE，fsck 也未找到超级块）。\n"
             f"{_indent(probe or '(fsck 无输出)', 4)}\n"
             "  可能原因：分区本身是裸数据、加密容器，或文件系统元数据整体落在未救回区。\n"
             "  本期不提供签名雕刻（M6.4），可手动对 image.img 用 photorec。")

    _run(["blockdev", "--setro", loopdev])  # FR-15：双重只读
    p = _run(["mount", "-t", fstype, "-o", "ro,nosuid,nodev,noexec", loopdev, mp])
    if p.returncode:
        fsc = _run(["fsck", "-n", loopdev])
        cleanup()
        detail = (p.stderr or p.stdout).strip()
        fail("E-RS-011",
             f"只读挂载失败（{fstype}）：{detail}\n"
             f"  fsck -n 判定：\n{_indent(fsc.stdout.strip() or '(无输出)', 4)}\n"
             "  结论：文件系统结构已损坏，直接挂载会反复读坏区。\n"
             "  下一步：在镜像副本上跑 fsck 修复后重试，或送专业机构做文件系统级恢复。")

    rec = {"image": image, "loop": loopdev, "mountpoint": mp,
           "part": part["index"], "offset": part["start_bytes"],
           "size": part["size_bytes"], "fstype": fstype,
           "mounted_at": now()}
    save_mounts(image, rec)
    audit(f"RESCUE MOUNT {image} part={part['index']} -> {mp}")
    if not quiet:
        print(f"已只读挂载 分区{part['index']}（{fstype}，{fmt_bytes(part['size_bytes'])}）"
              f" -> {mp}")
        print(f"  loop: {loopdev}（read-only）")
        print(f"  卸载: diskguard rescue umount {image}")
    return rec


def _is_lvm(loopdev):
    p = _run(["blkid", "-p", loopdev])
    return "LVM2_member" in (p.stdout or "")


def _indent(text, n):
    pad = " " * n
    return "\n".join(pad + line for line in text.splitlines())


def load_mounts(image):
    try:
        with open(sidecar(image, "mounts.json")) as f:
            return json.load(f)
    except (OSError, ValueError):
        return None


def save_mounts(image, rec):
    path = sidecar(image, "mounts.json")
    with open(path, "w") as f:
        json.dump(rec, f, ensure_ascii=False, indent=2)


def cmd_mount(args):
    image = resolve_image(args.image)
    do_mount(image, args.part, args.mountpoint)


def cmd_umount(args):
    target = os.path.abspath(args.target)
    image = None
    if os.path.isdir(target):
        cand = os.path.join(target, "image.img")
        if os.path.exists(cand):
            image = cand
    elif os.path.exists(sidecar(target, "mounts.json")):
        image = target
    rec = load_mounts(image) if image else None

    if rec:
        mp = rec["mountpoint"]
        if mount_source_for(mp) == rec["loop"]:
            _run(["umount", mp], check=True)
        _run(["losetup", "-d", rec["loop"]])
        os.remove(sidecar(image, "mounts.json"))
        print(f"已卸载 {mp}（loop {rec['loop']} 已释放）")
        return

    # 兼容直接给挂载点
    src = mount_source_for(target)
    if src and src.startswith("/dev/loop"):
        _run(["umount", target], check=True)
        _run(["losetup", "-d", src])
        print(f"已卸载 {target}（loop {src} 已释放）")
        return
    print(f"{target} 没有 diskguard 的挂载记录，也未挂载")


def list_images(base):
    """结构化镜像清单。CLI 与 Web UI 共用一份，避免两处口径不一致。"""
    base = os.path.abspath(base)
    if not os.path.isdir(base):
        return []
    out = []
    for name in sorted(os.listdir(base)):
        image = os.path.join(base, name, "image.img")
        if not os.path.exists(image):
            continue
        meta = load_meta(image) or {}
        cov = (meta.get("coverage") or {}).get("rescued")
        if cov is None:
            # 中断时 meta 可能落后于 map，直接解析 map 才对得上真实进度。
            m = parse_map(image + ".map")
            if m:
                cap = meta.get("capacity_bytes") or os.path.getsize(image)
                cov = align_coverage(m, cap)["coverage"]["rescued"]
        out.append({
            "tag": name,
            "image": image,
            "uuid": meta.get("uuid") or "",
            "aliases": meta.get("aliases") or [],
            "by_id": meta.get("by_id"),
            "device": meta.get("device"),
            "device_now": devid.resolve(meta.get("uuid")) if meta.get("uuid") else "",
            "model": meta.get("model"),
            "serial": meta.get("serial"),
            "state": meta.get("state", "unknown"),
            "capacity_bytes": meta.get("capacity_bytes") or 0,
            "image_bytes": os.path.getsize(image),
            "coverage": cov,
            "unrescued": meta.get("unrescued") or [],
            "updated": meta.get("updated"),
            "has_manifest": os.path.exists(sidecar(image, "manifest.json")),
            "has_verify": os.path.exists(sidecar(image, "verify.json")),
            "mountpoint": (load_mounts(image) or {}).get("mountpoint"),
        })
    return out


def image_state(image):
    """单镜像的完整状态：meta / 覆盖率 / 分区 / 挂载 / 清单 / 校验 / 建议。

    只读，不写盘，供 Web UI 的一次请求渲染整张卡片。
    """
    image = resolve_image(image)
    meta = load_meta(image) or {}
    cap = meta.get("capacity_bytes") or os.path.getsize(image)

    cov = parse_map(image + ".map")
    if cov:
        cov = align_coverage(cov, cap)

    parts = []
    try:
        parts = [{"index": p["index"], "start_lba": p["start_lba"],
                  "size_bytes": p["size_bytes"], "label": p["label"]}
                 for p in read_partition_table(image)]
    except SystemExit:
        parts = []

    mounts = load_mounts(image) or {}
    mp = mounts.get("mountpoint")
    if mp and not os.path.ismount(mp):
        mp = None            # 记录还在但已卸载，别让界面显示一个假挂载点

    manifest = None
    try:
        with open(sidecar(image, "manifest.json")) as f:
            m = json.load(f)
        manifest = {"total_files": m.get("total_files", 0),
                    "total_bytes": sum(r["size"] for r in m.get("files", [])),
                    "files": len(m.get("files", [])),
                    "mountpoint": m.get("mountpoint"),
                    "at": m.get("at")}
    except (OSError, ValueError):
        pass

    verify = None
    try:
        with open(sidecar(image, "verify.json")) as f:
            verify = json.load(f)
    except (OSError, ValueError):
        pass

    key, head, reasons = recommend(cov, verify, manifest)
    return {
        "image": image, "tag": os.path.basename(os.path.dirname(image)),
        "state": meta.get("state", "unknown"),
        "uuid": meta.get("uuid") or "", "aliases": meta.get("aliases") or [],
        "by_id": meta.get("by_id"),
        "device": meta.get("device"),
        "device_now": devid.resolve(meta.get("uuid")) if meta.get("uuid") else "",
        "model": meta.get("model"),
        "serial": meta.get("serial"), "capacity_bytes": cap,
        "image_bytes": os.path.getsize(image),
        "started": meta.get("started"), "updated": meta.get("updated"),
        "stages": meta.get("stages") or [],
        "coverage": cov,
        "partition_table": parts,
        "mount": {"mountpoint": mp, "part": mounts.get("part"),
                  "fstype": mounts.get("fstype"), "loop": mounts.get("loop")}
                 if mp else None,
        "manifest": manifest, "verify": verify,
        "recommend": {"key": key, "head": head, "reasons": reasons},
        "report": sidecar(image, "report.md")
                  if os.path.exists(sidecar(image, "report.md")) else None,
    }


def cmd_list(args):
    base = os.path.abspath(args.dir)
    if not os.path.isdir(base):
        fail("E-RS-004", f"目录不存在: {base}")
    rows = list_images(base)
    if not rows:
        print(f"{base} 下没有镜像")
        return
    print(f"{'tag':32} {'状态':10} {'覆盖率':>8} {'镜像大小':>10}  稳定标识 / 当前设备")
    for r in rows:
        cov = r["coverage"]
        pct = f"{cov*100:.1f}%" if cov is not None else "-"
        where = r["device_now"] or "未接入"
        print(f"{r['tag']:32} {r['state']:10} {pct:>8} "
              f"{fmt_bytes(r['image_bytes']):>10}  {r['uuid'] or '(旧镜像)'} → {where}")


# --------------------------------------------------------------------------- inspect

def collect_manifest(mp, max_files=0, part_label=None):
    """与 cli.inspect 同结构的清单；额外记录读失败的文件（坏区常落在元数据上）。"""
    rows = []
    unreadable = []
    for root, dirs, files in os.walk(mp):
        dirs[:] = [d for d in dirs if d not in SKIP_DIRS]
        rel = os.path.relpath(root, mp)
        for name in files:
            fp = os.path.join(root, name)
            relpath = os.path.join(rel, name) if rel != "." else name
            try:
                st = os.lstat(fp)
            except OSError as e:
                unreadable.append({"path": relpath, "error": str(e)})
                continue
            rows.append({"path": relpath, "size": st.st_size,
                         "ext": os.path.splitext(name)[1].lower()})
            if max_files and len(rows) >= max_files:
                break
        if max_files and len(rows) >= max_files:
            break
    rows.sort(key=lambda r: r["size"])

    by_type = {}
    for r in rows:
        k = r["ext"] or "(无扩展名)"
        d = by_type.setdefault(k, [0, 0])
        d[0] += 1
        d[1] += r["size"]
    return {"partition": part_label or mp, "mountpoint": mp,
            "total_files": len(rows), "files": rows, "by_type": by_type,
            "unreadable": unreadable}


def cmd_inspect(args):
    image = resolve_image(args.image)
    rec = load_mounts(image)
    if rec and mount_source_for(rec["mountpoint"]) == rec["loop"]:
        print(f"复用已有只读挂载 {rec['mountpoint']}")
    else:
        rec = do_mount(image, args.part, quiet=True)
        print(f"已只读挂载分区{rec['part']} -> {rec['mountpoint']}")

    data = collect_manifest(rec["mountpoint"], args.max_files,
                            part_label=f"{os.path.basename(image)}:p{rec['part']}")
    data.update({"image": image, "loop": rec["loop"], "part": rec["part"],
                 "fstype": rec["fstype"]})
    out = os.path.abspath(args.out or sidecar(image, "manifest.json"))
    with open(out, "w") as f:
        json.dump(data, f, ensure_ascii=False, indent=2)

    print(f"\n列出 {data['total_files']} 个文件（按大小升序，前 {args.head} 条）:")
    for r in data["files"][:args.head]:
        print(f"  {r['size']/1024/1024:9.2f} MiB  {r['path']}")
    if data["unreadable"]:
        print(f"\n读取失败 {len(data['unreadable'])} 个（元数据落在坏区，"
              f"抢救时必然跳过）:")
        for u in data["unreadable"][:10]:
            print(f"  {u['path']} - {u['error']}")
    print(f"\n按类型统计（数量 / 总大小）:")
    for k, (n, sz) in sorted(data["by_type"].items(), key=lambda x: -x[1][1])[:15]:
        print(f"  {k:14} {n:7d} 个  {sz/1024/1024/1024:8.3f} GiB")
    print(f"\n清单: {out}")
    print(f"下一步: diskguard rescue extract {image} --manifest {out} --to <目标目录> --apply")


# --------------------------------------------------------------------------- extract

def sha256_file(path, chunk=1024 * 1024):
    import hashlib
    h = hashlib.sha256()
    with open(path, "rb") as f:
        while True:
            b = f.read(chunk)
            if not b:
                break
            h.update(b)
    return h.hexdigest()


def cmd_extract(args):
    image = resolve_image(args.image)
    manifest_path = os.path.abspath(args.manifest)
    if not os.path.exists(manifest_path):
        fail("E-RS-004", f"清单不存在: {manifest_path}，先执行 rescue inspect")
    with open(manifest_path) as f:
        manifest = json.load(f)
    mp = manifest.get("mountpoint")
    if not mp or not os.path.isdir(mp):
        fail("E-RS-004", f"清单里的挂载点 {mp} 不存在，重新执行 rescue inspect")

    if not is_readonly_mount(mp):
        fail("E-RS-013",
             f"源挂载点 {mp} 不是只读。拒绝从可写挂载上复制——\n"
             "  抢救过程中任何对源侧的写都可能让坏区扩散。")

    exts = [e.lower() for e in (args.exts or DEFAULT_EXTS)]
    large = [e.lower() for e in (args.include_large or [])]
    max_bytes = args.max_size_mib * 1024 * 1024
    cand = []
    for r in manifest["files"]:
        if r["size"] == 0 or r["size"] > max_bytes:
            continue
        if r["ext"] in large or r["ext"] in exts:
            cand.append(r)
    total = sum(r["size"] for r in cand)
    cand_ids = {id(r) for r in cand}
    all_bytes = sum(r["size"] for r in manifest["files"])
    skipped_size = all_bytes - sum(r["size"] for r in manifest["files"]
                                   if id(r) in cand_ids)
    print(f"清单 {manifest['total_files']} 个文件，按规则命中 {len(cand)} 个"
          f"（{fmt_bytes(total)}），规则外 {fmt_bytes(max(0, skipped_size))}")
    for r in cand[:args.head]:
        print(f"  {r['size']/1024:9.1f} KiB  {r['path']}")

    dest = os.path.abspath(args.to)
    need = int(total * SPACE_FACTOR_EXTRACT)
    if args.apply:
        os.makedirs(dest, exist_ok=True)
        # 提取目标不能落在原盘上：那块盘还在抢救中，往上写等于毁掉仅存的副本。
        check_target((load_meta(image) or {}).get("device"), dest, need, what="提取")

    if not args.apply:
        print(f"\nDRY-RUN：目标 {dest} 需 {fmt_bytes(need)}（含 15% 余量）。"
              f"加 --apply 才复制。")
        return

    copied, skipped, sha_lines = 0, [], []
    for r in cand:
        src = os.path.join(mp, r["path"])
        dst = os.path.join(dest, r["path"])
        os.makedirs(os.path.dirname(dst) or dest, exist_ok=True)
        try:
            h = _copy_with_hash(src, dst)
            sha_lines.append(f"{h}  {r['path']}")
            copied += 1
        except OSError as e:
            skipped.append({"path": r["path"], "error": str(e)})
            if os.path.exists(dst):
                os.remove(dst)  # 残片会让人误以为抢救成功

    sha_path = sidecar(image, "sha256.txt")
    with open(sha_path, "w") as f:
        f.write("\n".join(sha_lines) + ("\n" if sha_lines else ""))

    mism = []
    for line in sha_lines:
        digest, relpath = line.split("  ", 1)
        fp = os.path.join(dest, relpath)
        if not os.path.exists(fp):
            mism.append({"path": relpath, "reason": "missing"})
            continue
        # 尺寸不同必然 sha 不同，所以只比 sha 就够；尺寸单独记是为了给排查线索。
        if sha256_file(fp) != digest:
            mism.append({"path": relpath, "reason": "sha256"})

    verify = {"checked": len(sha_lines), "mismatch": len(mism),
              "skipped": len(skipped), "copied": copied,
              "bytes": total, "at": now(),
              "details": mism[:50], "skipped_details": skipped[:50]}
    with open(sidecar(image, "verify.json"), "w") as f:
        json.dump(verify, f, ensure_ascii=False, indent=2)

    audit(f"RESCUE EXTRACT {image} n={copied} skipped={len(skipped)} -> {dest}")
    print(f"\n已复制 {copied}/{len(cand)} 个文件到 {dest}")
    if skipped:
        print(f"跳过 {len(skipped)} 个（读取失败，通常落在未救回区）:")
        for s in skipped[:10]:
            print(f"  {s['path']} - {s['error']}")
    print(f"校验: 逐文件 SHA-256 比对，mismatch={len(mism)}")
    print(f"校验清单: {sha_path}")
    print(f"\n注意：SHA-256 只证明「镜像到目标」搬运无损，不证明源数据本身完好。"
          f"覆盖率见 rescue report。")


def is_readonly_mount(mp):
    with open("/proc/mounts") as f:
        for line in f:
            parts = line.split()
            if len(parts) > 3 and os.path.abspath(parts[1]) == os.path.abspath(mp):
                return "ro" in parts[3].split(",")
    return False


def _copy_with_hash(src, dst, chunk=1024 * 1024):
    import hashlib
    h = hashlib.sha256()
    with open(src, "rb") as sf, open(dst, "wb") as df:
        while True:
            b = sf.read(chunk)
            if not b:
                break
            h.update(b)
            df.write(b)
    return h.hexdigest()


# --------------------------------------------------------------------------- report

def recommend(coverage, verify, manifest):
    """三选一建议 + 依据。决策点是覆盖率，不是文件数。"""
    if not coverage:
        return ("unknown", "镜像未完成，无法给出结论",
                ["map 不存在或为空，先完成 rescue image"])
    r = coverage["coverage"]["rescued"]
    bad = coverage["coverage"]["bad"]
    mismatch = (verify or {}).get("mismatch")
    reasons = []

    if r >= 0.999:
        head, key = "镜像完整，可提取后退役原盘", "retire"
        reasons.append(f"覆盖率 {r*100:.3f}%，无未救回区间")
        if mismatch is not None:
            reasons.append(f"搬运校验 mismatch={mismatch}")
    elif r >= 0.99:
        head, key = "数据可用性高，但需抽样验证未救回区是否落在重要文件内", "high"
        reasons.append(f"覆盖率 {r*100:.2f}%，未救回 {bad*100:.2f}%")
        reasons.append("未救回字节被填零，文件系统读取仍会「成功」，内容其实已错")
        reasons.append("建议先按类型打开几个最大的文件确认可读，再决定原盘去向")
    elif r >= 0.95:
        head, key = "多数数据可读，建议逐项验证后再决定是否送修", "medium"
        reasons.append(f"覆盖率 {r*100:.2f}%，确认坏区 {bad*100:.2f}%")
        reasons.append("坏区比例足以让某几个目录整体不可读，务必检查目录树完整性")
    else:
        head, key = "覆盖率偏低，建议停止自行操作，送专业数据恢复机构", "low"
        reasons.append(f"覆盖率 {r*100:.2f}%")
        reasons.append("继续通电重试会扩大坏区；专业机构有固件级与洁净室手段")
    if mismatch:
        reasons.append(f"搬运校验发现 {mismatch} 处不一致，先排查目标盘")
    return key, head, reasons


def cmd_report(args):
    image = resolve_image(args.image)
    meta = load_meta(image) or {}
    mapf = image + ".map"
    cov = parse_map(mapf)
    parts = read_partition_table(image)
    manifest = None
    try:
        with open(sidecar(image, "manifest.json")) as f:
            manifest = json.load(f)
    except (OSError, ValueError):
        pass
    verify = None
    try:
        with open(sidecar(image, "verify.json")) as f:
            verify = json.load(f)
    except (OSError, ValueError):
        pass

    cap = meta.get("capacity_bytes") or (os.path.getsize(image) if os.path.exists(image) else 0)
    if cov:
        cov = align_coverage(cov, cap)
    key, head, reasons = recommend(cov, verify, manifest)
    lines = render_report(image, meta, cov, parts, manifest, verify,
                          cap, head, reasons)

    out = os.path.abspath(args.out or sidecar(image, "report.md"))
    with open(out, "w") as f:
        f.write(lines)
    if args.json:
        payload = {
            "schema": "diskguard/rescue/report/1",
            "image": image, "generated": now(),
            "device": meta.get("device"), "tag": meta.get("tag"),
            "capacity_bytes": cap, "state": meta.get("state"),
            "coverage": cov["coverage"] if cov else None,
            "unrescued": cov["unrescued"] if cov else [],
            "partitions": parts,
            "manifest_files": manifest["total_files"] if manifest else None,
            "verify": verify, "recommendation": {"key": key, "title": head,
                                                 "reasons": reasons},
        }
        with open(os.path.abspath(args.json), "w") as f:
            json.dump(payload, f, ensure_ascii=False, indent=2)

    audit(f"RESCUE REPORT {image} verdict={key}")
    print(f"报告: {out}")
    print(f"建议: {head}")
    for r in reasons:
        print(f"  - {r}")


def render_report(image, meta, cov, parts, manifest, verify, cap, head, reasons):
    L = []
    L.append(f"# 数据抢救报告：{meta.get('tag') or os.path.basename(os.path.dirname(image))}")
    L.append("")
    L.append(f"- 生成时间：{now()}")
    L.append(f"- 镜像文件：`{image}`")
    L.append(f"- 镜像状态：`{meta.get('state', 'unknown')}`")
    L.append("")

    L.append("## 一、源盘身份")
    L.append("")
    L.append("| 项 | 值 |")
    L.append("|---|---|")
    L.append(f"| 设备（最后一次见到） | `{meta.get('device', '-')}` |")
    L.append(f"| 型号 | {meta.get('model', '-')} |")
    L.append(f"| 序列号 | {meta.get('serial') or '(无)'} |")
    L.append(f"| 稳定标识 UUID | `{meta.get('uuid') or '(未记录，旧镜像)'}` |")
    L.append(f"| 容量 | {fmt_bytes(cap)} |")
    L.append(f"| 镜像目录 tag | `{meta.get('tag', '-')}` |")
    L.append("")

    L.append("## 二、镜像覆盖率")
    L.append("")
    if cov:
        c = cov["coverage"]
        L.append("| 分类 | 字节 | 占比 |")
        L.append("|---|---|---|")
        L.append(f"| 已救回 | {fmt_bytes(cov['rescued'])} | {c['rescued']*100:.3f}% |")
        L.append(f"| 确认坏区 | {fmt_bytes(cov['detail']['bad_sector'])} | "
                 f"{cov['detail']['bad_sector']/max(cov['total'],1)*100:.3f}% |")
        L.append(f"| 坏区未裁剪 | {fmt_bytes(cov['detail']['non_trimmed'])} | "
                 f"{cov['detail']['non_trimmed']/max(cov['total'],1)*100:.3f}% |")
        L.append(f"| 坏区未刮擦 | {fmt_bytes(cov['detail']['non_scraped'])} | "
                 f"{cov['detail']['non_scraped']/max(cov['total'],1)*100:.3f}% |")
        L.append(f"| 未尝试 | {fmt_bytes(cov['nontried'])} | {c['nontried']*100:.3f}% |")
        L.append("")
        L.append("两轮耗时：" + ("；".join(
            f"{s['name']} {s.get('seconds', 0)}s" for s in meta.get("stages", [])) or "未记录"))
    else:
        L.append("未找到 map 文件，镜像可能未开始或已中断。")
    L.append("")

    L.append("## 三、未救回区间（512B LBA）")
    L.append("")
    if cov and cov["unrescued"]:
        L.append(f"共 {len(cov['unrescued'])} 段，前 50 段：")
        L.append("")
        L.append("| # | 起始 LBA | 结束 LBA | 容量 |")
        L.append("|---|---|---|---|")
        for i, (a, b) in enumerate(cov["unrescued"][:50], 1):
            L.append(f"| {i} | {a//SECTOR} | {b//SECTOR - 1} | {fmt_bytes(b-a)} |")
        L.append("")
        L.append("这些区间在镜像中被填零。**落在其中的文件即使能打开，内容也可能已损坏。**")
    else:
        L.append("无未救回区间。")
    L.append("")

    L.append("## 四、镜像内分区表")
    L.append("")
    if parts:
        L.append("| 分区 | 起始 LBA | 结束 LBA | 容量 | 类型码 | 名称 |")
        L.append("|---|---|---|---|---|---|")
        for p in parts:
            L.append(f"| {p['index']} | {p['start_lba']} | {p['end_lba']} | "
                     f"{fmt_bytes(p['size_bytes'])} | {p['code']} | {p['label'] or '-'} |")
    else:
        L.append("未解析到有效分区表。")
    L.append("")

    L.append("## 五、文件与校验")
    L.append("")
    if manifest:
        L.append(f"- 清单文件数：{manifest['total_files']}")
        L.append(f"- 清单总大小：{fmt_bytes(sum(r['size'] for r in manifest['files']))}")
        if manifest.get("unreadable"):
            L.append(f"- 清单阶段读取失败：{len(manifest['unreadable'])} 个（元数据落在坏区）")
        top = sorted(manifest["by_type"].items(), key=lambda x: -x[1][1])[:8]
        L.append("")
        L.append("| 类型 | 数量 | 总大小 |")
        L.append("|---|---|---|")
        for k, (n, sz) in top:
            L.append(f"| {k} | {n} | {fmt_bytes(sz)} |")
    else:
        L.append("尚未生成清单（`rescue inspect`）。")
    L.append("")
    if verify:
        L.append(f"- 提取复制：{verify.get('copied', 0)} 个，跳过 {verify.get('skipped', 0)} 个")
        L.append(f"- 搬运校验：mismatch = {verify.get('mismatch', 0)}")
    else:
        L.append("- 尚未提取或未做搬运校验（`rescue extract`）。")
    L.append("")

    L.append("## 六、建议与依据")
    L.append("")
    L.append(f"**{head}**")
    L.append("")
    for r in reasons:
        L.append(f"- {r}")
    L.append("")

    L.append("## 七、局限（必读）")
    L.append("")
    L.append("1. SHA-256 校验只说明「镜像 → 目标文件」的搬运过程无损，**不说明源数据正确**。"
             "镜像中未救回的字节被填零，文件系统层读取会成功返回，文件内容可能已错。")
    L.append("2. 本工具不做文件级定位，无法告出「哪个文件落在未救回区」。"
             "确认真实可用性只能打开文件人工验证。")
    L.append("3. 不做已删文件找回、不修复文件系统结构、不做物理层换头或固件修复。")
    L.append("4. 报告含文件路径，分享前请按组织要求脱敏。")
    L.append("")
    return "\n".join(L) + "\n"
