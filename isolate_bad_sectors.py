#!/usr/bin/env python3
"""
sdb 坏扇区分区隔离工具。

scan (默认) : 只读扫描，输出坏扇区区间和建议的 GPT 分区方案，不写盘
apply       : 按 scan 生成的方案写入 GPT 分区表（需 --yes 且二次确认）

用法:
  sudo python3 isolate_bad_sectors.py scan  /dev/sdb
  sudo python3 isolate_bad_sectors.py apply /dev/sdb --yes

可复用已有 badblocks 结果，避免重复扫 1TB:
  sudo python3 isolate_bad_sectors.py scan /dev/sdb --badblocks-file badblocks-sdb.txt

扫描进度由 badblocks 直接输出到终端，脚本每 60 秒额外打印一次心跳；
坏块实时写入 badblocks-sdb.txt，Ctrl+C 中断后仍可复用该文件。

可把 SMART 错误日志里的 LBA 强制纳入隔离区:
  --extra-bad 82898664,114374720,128586856,128731952

注意: apply 会重建分区表，原分区内数据在文件系统层面将不可直接访问。
      操作前请先备份（坏盘请用 ddrescue 做镜像，不要直接 cp）。
"""

import argparse
import datetime
import json
import os
import shutil
import stat
import subprocess
import sys
import threading
import time

SECTOR = 512
ALIGN = 2048        # 1 MiB 对齐（512B 扇区）
MARGIN = 16384      # 坏区前后各留 8 MiB
MERGE_GAP = 8192    # 间隔 < 4 MiB 的坏区合并成一段
MIN_SPAN = 32768    # 小于 16 MiB 的连续好区不建分区
REPORT = "bad_sectors_plan.json"


def die(msg):
    sys.exit("错误: " + msg)


def sh(cmd, capture=True):
    if capture:
        return subprocess.run(cmd, text=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    return subprocess.run(cmd)


def check_dev(dev):
    if not os.path.exists(dev):
        die(f"{dev} 不存在。请在宿主机真实终端运行，而非受限容器。")
    if not stat.S_ISBLK(os.stat(dev).st_mode):
        die(f"{dev} 不是块设备")
    for line in open("/proc/mounts"):
        if line.split()[0] in (dev, dev + "1"):
            die(f"{dev} 已挂载，请先卸载")
    name = os.path.basename(dev)
    holders = os.listdir(f"/sys/block/{name}/holders")
    if holders:
        die(f"{dev} 被占用: {holders}")
    r = sh(["blockdev", "--getsize64", dev])
    if r.returncode:
        die("无法读取设备大小: " + r.stderr.strip())
    return int(r.stdout.strip()) // SECTOR


def scan_bad(dev, out_file):
    print("只读全盘扫描中，1TB 通常需要 1-3 小时，请勿断电 ...", file=sys.stderr, flush=True)
    print(f"坏块列表实时写入: {out_file}（中途中断也可复用）", file=sys.stderr, flush=True)
    t0 = time.time()
    stop = threading.Event()

    def heartbeat():
        while not stop.wait(60):
            print(f"[scan] 已运行 {int(time.time() - t0)} 秒 ...", file=sys.stderr, flush=True)

    th = threading.Thread(target=heartbeat, daemon=True)
    th.start()
    with open(out_file, "w") as f:
        # stderr 继承终端，badblocks -s 的 \r 进度可实时显示；
        # stdout 直接写文件，不用 PIPE，避免缓冲区满导致扫描死锁。
        p = subprocess.Popen(["badblocks", "-sv", "-b", str(SECTOR), dev], stdout=f)
        try:
            rc = p.wait()
        except KeyboardInterrupt:
            p.kill()
            p.wait()
            stop.set()
            die(f"已中断。已扫到的坏块在 {out_file}，可用 --badblocks-file 复用。")
    stop.set()
    if rc not in (0, 1):
        die("badblocks 异常退出: " + str(rc))
    return read_bad_file(out_file)


def read_bad_file(path):
    blocks = []
    for line in open(path):
        for tok in line.split():
            if tok.isdigit():
                blocks.append(int(tok))
    return blocks


def make_isolated(blocks, total):
    if not blocks:
        return []
    blocks = sorted(set(blocks))
    raw = []
    s = prev = blocks[0]
    for b in blocks[1:]:
        if b - prev <= MERGE_GAP:
            prev = b
        else:
            raw.append([s, prev])
            s = prev = b
    raw.append([s, prev])
    out = []
    for s, e in raw:
        s = max(ALIGN, s - MARGIN)
        e = min(total - ALIGN - 1, e + MARGIN)
        s = s // ALIGN * ALIGN
        e = (e // ALIGN + 1) * ALIGN - 1
        if out and s <= out[-1][1] + 1:
            out[-1][1] = max(out[-1][1], e)
        else:
            out.append([s, e])
    return out


def good_spans(isolated, total):
    spans = []
    cur, end = ALIGN, total - ALIGN - 1
    for s, e in isolated:
        if s > cur:
            spans.append((cur, s - 1))
        cur = max(cur, e + 1)
    if cur <= end:
        spans.append((cur, end))
    return [(s, e) for s, e in spans if e - s + 1 >= MIN_SPAN]


def gib(sectors):
    return sectors * SECTOR / 1024 ** 3


def print_plan(dev, total, bad_count, isolated, spans):
    print(f"\n设备: {dev}   容量: {gib(total):.1f} GiB   坏扇区: {bad_count}")
    print(f"隔离区 {len(isolated)} 段，可用区 {len(spans)} 段\n")
    for i, (s, e) in enumerate(isolated, 1):
        print(f"  隔离 {i}: LBA {s} - {e}   ({gib(e - s + 1):.3f} GiB，不建分区)")
    print("\n建议分区方案 (sgdisk, 1 MiB 对齐):")
    for i, (s, e) in enumerate(spans, 1):
        print(f"  sgdisk -n {i}:{s}:{e} -c {i}:cold-{i:02d} {dev}")
    print()


def cmd_scan(args):
    total = check_dev(args.dev)
    smart = sh(["smartctl", "-a", args.dev]).stdout
    if args.badblocks_file:
        blocks = read_bad_file(args.badblocks_file)
    else:
        if not shutil.which("badblocks"):
            die("缺少 badblocks")
        blocks = scan_bad(args.dev, args.bad_output)
    extra = []
    if args.extra_bad:
        for tok in args.extra_bad.replace(",", " ").split():
            if tok.isdigit():
                extra.append(int(tok))
        print(f"额外强制隔离 {len(extra)} 个 SMART 错误日志 LBA", file=sys.stderr)
    blocks = sorted(set(blocks + extra))
    isolated = make_isolated(blocks, total)
    spans = good_spans(isolated, total)
    if not spans:
        die("没有足够大的连续好区可建分区，建议退役该盘")
    print_plan(args.dev, total, len(blocks), isolated, spans)
    report = {
        "time": datetime.datetime.now().isoformat(timespec="seconds"),
        "device": args.dev,
        "total_sectors": total,
        "bad_count": len(blocks),
        "smart": smart,
        "isolated": isolated,
        "spans": spans,
    }
    with open(REPORT, "w") as f:
        json.dump(report, f, ensure_ascii=False, indent=2)
    print(f"方案已保存: {REPORT}（未写盘）。确认无误后再运行 apply。")


def cmd_apply(args):
    if not args.yes:
        die("apply 必须显式加 --yes")
    if not shutil.which("sgdisk"):
        die("缺少 sgdisk (gdisk 包)")
    if not os.path.exists(REPORT):
        die(f"找不到 {REPORT}，请先运行 scan")
    report = json.load(open(REPORT))
    if report["device"] != args.dev:
        die(f"报告设备是 {report['device']}，与 {args.dev} 不一致")
    total = check_dev(args.dev)
    if total != report["total_sectors"]:
        die("设备大小与报告不一致，请重新 scan")
    spans = [tuple(x) for x in report["spans"]]
    print_plan(args.dev, total, report["bad_count"],
               [tuple(x) for x in report["isolated"]], spans)
    confirm = input("将重建分区表，原数据将不可直接访问。确认输入 YES: ")
    if confirm.strip() != "YES":
        die("已取消，未写盘")
    r = sh(["sgdisk", "--zap-all", args.dev])
    if r.returncode:
        die("清空分区表失败: " + r.stderr.strip())
    for i, (s, e) in enumerate(spans, 1):
        r = sh(["sgdisk", "-n", f"{i}:{s}:{e}", "-c", f"{i}:cold-{i:02d}", args.dev])
        if r.returncode:
            die(f"创建分区 {i} 失败: " + r.stderr.strip())
    print("\n写入完成，当前分区表:")
    sh(["sgdisk", "-p", args.dev], capture=False)
    print("\n下一步（自行决定）: 对好区执行 mkfs，例如")
    print(f"  sudo mkfs.ext4 -F -b 4096 {args.dev}1")
    print("并用 sha256sum 校验清单定期验证冷存数据。")


def main():
    ap = argparse.ArgumentParser(description="坏扇区分区隔离（scan 只读，apply 写盘）")
    sub = ap.add_subparsers(dest="cmd")
    p1 = sub.add_parser("scan")
    p1.add_argument("dev")
    p1.add_argument("--bad-output", default="badblocks-sdb.txt")
    p1.add_argument("--badblocks-file")
    p1.add_argument("--extra-bad", help="SMART 错误日志中的 LBA，逗号分隔，强制隔离")
    p1.set_defaults(func=cmd_scan)
    p2 = sub.add_parser("apply")
    p2.add_argument("dev")
    p2.add_argument("--yes", action="store_true")
    p2.set_defaults(func=cmd_apply)
    args = ap.parse_args()
    if not getattr(args, "func", None):
        ap.print_help()
        return
    if os.geteuid() != 0:
        die("请用 sudo 以 root 运行")
    args.func(args)


if __name__ == "__main__":
    main()
