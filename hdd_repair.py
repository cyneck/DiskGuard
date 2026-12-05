#!/usr/bin/env python3
"""
机械硬盘修复/缓解工具：消费 hdd_assess.py 的评估结果，按层执行处置。

所有会改变磁盘或数据的操作默认只打印命令（DRY-RUN），必须加 --yes 才真正执行；
破坏性操作还会要求输入 YES 二次确认。

子命令:
  plan       读取 assessment.json，输出建议动作顺序（不执行）
  connection 只读检查 C7，给出线材/盒体排查建议（不写盘）
  backup     用 ddrescue 做位镜像（坏盘唯一正确的拷贝方式）
  logical    fsck -n 只读检查；--fix 才执行修复（需 --yes + 确认）
  media      调用 isolate_bad_sectors.py 扫描/隔离坏区（需 --yes 才写分区表）
  checksum   生成 SHA-256 清单
  verify     校验 SHA-256 清单

用法示例:
  python3 hdd_repair.py plan assessment.json
  python3 hdd_repair.py connection /dev/sdb
  sudo python3 hdd_repair.py backup /dev/sdb /mnt/rescue/sdb.img
  sudo python3 hdd_repair.py backup /dev/sdb /mnt/rescue/sdb.img --yes
  sudo python3 hdd_repair.py logical /dev/sdb1
  sudo python3 hdd_repair.py logical /dev/sdb1 --fix --yes
  sudo python3 hdd_repair.py media /dev/sdb --assessment assessment.json
  sudo python3 hdd_repair.py media /dev/sdb --assessment assessment.json --apply --yes
"""

import argparse
import json
import os
import re
import shlex
import shutil
import stat
import subprocess
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
ISOLATE = os.path.join(HERE, "isolate_bad_sectors.py")


def die(msg):
    sys.exit("错误: " + msg)


def sh(cmd):
    env = os.environ.copy()
    env["LC_ALL"] = "C"
    return subprocess.run(cmd, text=True, stdout=subprocess.PIPE,
                          stderr=subprocess.PIPE, env=env)


def require_root():
    if os.geteuid() != 0:
        die("该操作需要 root，请用 sudo 运行")


def check_dev(dev):
    if not os.path.exists(dev):
        die(f"{dev} 不存在")
    if not stat.S_ISBLK(os.stat(dev).st_mode):
        die(f"{dev} 不是块设备")
    mounted = []
    for line in open("/proc/mounts"):
        if line.split()[0].startswith(dev):
            mounted.append(line.split()[0])
    return mounted


def confirm(prompt):
    try:
        return input(prompt + " 输入 YES 继续: ").strip() == "YES"
    except EOFError:
        return False


def run_step(cmd, yes, desc=""):
    line = shlex.join(cmd)
    if desc:
        print(f"\n[{desc}] {line}")
    else:
        print(f"\n{line}")
    if not yes:
        print("  (DRY-RUN，加 --yes 才执行)")
        return False
    p = subprocess.run(cmd)
    if p.returncode:
        die(f"命令失败（退出码 {p.returncode}）: {line}")
    return True


# ---------------- plan ----------------

PLAN_STEPS = {
    "stop_power": [
        "停止一切上电试探，有异响的盘不要再通电",
        "sudo python3 hdd_repair.py backup /dev/sdb /mnt/rescue/sdb.img",
        "数据唯一时送专业恢复；不要自行低格或修复",
    ],
    "retire_soon": [
        "sudo python3 hdd_repair.py backup /dev/sdb /mnt/rescue/sdb.img",
        "sudo python3 hdd_repair.py media /dev/sdb --assessment assessment.json",
        "把数据迁到健康盘，旧盘停止写入并退役",
    ],
    "migrate": [
        "sudo python3 hdd_repair.py backup /dev/sdb /mnt/rescue/sdb.img",
        "把镜像或数据恢复到健康盘",
        "python3 hdd_repair.py verify /mnt/data /mnt/data.sha256",
        "旧盘退役",
    ],
    "limited_cold": [
        "sudo python3 hdd_repair.py media /dev/sdb --assessment assessment.json",
        "python3 hdd_repair.py checksum /mnt/cold /mnt/cold.sha256",
        "每 6-12 个月通电执行 verify，并保持双副本",
    ],
    "need_baseline": [
        "保留本次 assessment.json 作为 baseline",
        "2-4 周后重新评估并加 --baseline 参数",
        "对比 05/C5/C6/C7 后再定级",
    ],
}


def cmd_plan(args):
    with open(args.json) as f:
        a = json.load(f)
    print(f"设备: {a.get('device')}   定级: {a['verdict']} — {a['verdict_text']}")
    print(f"趋势: {a['trend']}   数据价值: {a['data_value']}")
    print("\n建议动作顺序:")
    for i, step in enumerate(PLAN_STEPS.get(a["verdict"], []), 1):
        print(f"  {i}. {step}")
    print("\n证据摘要:")
    for f in a.get("flags", []):
        print(f"  [{f['severity']}] {f['layer_name']}: {f['evidence']}")


# ---------------- connection ----------------

def cmd_connection(args):
    mounted = check_dev(args.dev)
    if mounted:
        print(f"注意: 已挂载 {mounted}")
    r = sh(["smartctl", "-A", args.dev])
    print(r.stdout)
    c7 = re.search(r"^\s*199\s+\S+\s+0x[0-9A-Fa-f]+\s+\d+\s+\d+\s+\d+\s+\S+\s+\S+\s+\S+\s+(\S+)",
                   r.stdout, re.M)
    val = c7.group(1) if c7 else "unknown"
    print(f"C7 UDMA CRC = {val}")
    print("排查顺序: 换 SATA 线 → 换 USB 盒 → 直连主板 SATA 口 → 换电源。")
    print("C7 增长只说明传输链路错误，不代表盘片损坏；不要因此低格或修复。")
    if val not in ("0", "unknown") and args.after_swap:
        print("换线后请重新评估并用 --baseline 对比，确认 C7 是否停止增长。")


# ---------------- backup ----------------

def cmd_backup(args):
    require_root()
    check_dev(args.dev)
    if not shutil.which("ddrescue"):
        die("缺少 ddrescue，请安装 gddrescue")
    target = os.path.abspath(args.target)
    parent = os.path.dirname(target)
    if not os.path.isdir(parent):
        die(f"目标目录不存在: {parent}")
    mapfile = target + ".map"
    if os.path.exists(target) and not args.resume:
        die("目标镜像已存在；如要续传请加 --resume")
    if not args.yes:
        print(f"目标: {target}\n映射文件: {mapfile}")
    flag = "-R" if args.resume else "-f"
    run_step(["ddrescue", flag, "-n", args.dev, target, mapfile],
             args.yes, "第一轮：只读快速拷贝，跳过坏区")
    if args.yes and not confirm("第一轮完成后是否继续第二轮深度重试？"):
        return
    run_step(["ddrescue", "-d", "-r3", args.dev, target, mapfile],
             args.yes, "第二轮：对坏区做有限重试（可能很慢）")
    print("\n完成后对镜像做校验: python3 hdd_repair.py checksum <挂载点> <清单文件>")


# ---------------- logical ----------------

def cmd_logical(args):
    require_root()
    mounted = check_dev(args.partition)
    if mounted:
        die(f"{args.partition} 仍挂载中，禁止修复；请先卸载")
    if not args.fix:
        run_step(["fsck", "-n", args.partition], args.yes,
                 "只读检查（不会修改任何数据）")
        print("\n如需修复: 先确认已有 ddrescue 镜像，再加 --fix --yes")
        return
    if not args.yes:
        die("--fix 必须同时加 --yes")
    if not confirm("fsck 写入修复可能造成数据丢失，且本盘有坏扇区记录。确认已有镜像？"):
        die("已取消")
    run_step(["fsck", "-y", args.partition], True, "写入修复")
    run_step(["fsck", "-n", args.partition], False, "复检")


# ---------------- media ----------------

def cmd_media(args):
    require_root()
    check_dev(args.dev)
    if not os.path.exists(ISOLATE):
        die(f"找不到 {ISOLATE}")
    extra = []
    if args.assessment:
        with open(args.assessment) as f:
            a = json.load(f)
        extra = sorted({e["lba"] for e in a.get("error_lbas", [])})
    cmd = ["python3", ISOLATE, "scan", args.dev]
    if extra:
        cmd += ["--extra-bad", ",".join(str(x) for x in extra)]
    run_step(cmd, args.yes, "只读扫描 + 生成避开坏区的分区方案")
    if not args.apply:
        print("\n方案生成后先核对 bad_sectors_plan.json，确认后再加 --apply --yes 写分区表")
        return
    if not args.yes:
        die("--apply 必须同时加 --yes")
    if not confirm("将重建分区表，原数据不可直接访问。确认已备份？"):
        die("已取消")
    run_step(["python3", ISOLATE, "apply", args.dev, "--yes"], True, "写入 GPT 分区表")


# ---------------- checksum / verify ----------------

def cmd_checksum(args):
    d = os.path.abspath(args.directory)
    if not os.path.isdir(d):
        die(f"目录不存在: {d}")
    out = os.path.abspath(args.outfile)
    with open(out, "w") as f:
        subprocess.run(["find", ".", "-type", "f", "-print0"], cwd=d,
                       stdout=subprocess.PIPE, check=True)
        p = subprocess.run(["xargs", "-0", "sha256sum"], cwd=d,
                           stdout=f, stderr=subprocess.PIPE)
        if p.returncode:
            die("生成校验和失败: " + p.stderr.decode(errors="replace"))
    print(f"清单已生成: {out}（请存放在另一块盘上）")


def cmd_verify(args):
    d = os.path.abspath(args.directory)
    p = subprocess.run(["sha256sum", "-c", os.path.abspath(args.checkfile)],
                       cwd=d, text=True, stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
    print(p.stdout)
    if p.returncode:
        die("校验失败：存在损坏或缺失文件")
    print("校验通过")


def main():
    ap = argparse.ArgumentParser(description="机械硬盘修复/缓解工具")
    sub = ap.add_subparsers(dest="cmd")

    p = sub.add_parser("plan")
    p.add_argument("json")
    p.set_defaults(func=cmd_plan)

    p = sub.add_parser("connection")
    p.add_argument("dev")
    p.add_argument("--after-swap", action="store_true")
    p.set_defaults(func=cmd_connection)

    p = sub.add_parser("backup")
    p.add_argument("dev")
    p.add_argument("target")
    p.add_argument("--yes", action="store_true")
    p.add_argument("--resume", action="store_true")
    p.set_defaults(func=cmd_backup)

    p = sub.add_parser("logical")
    p.add_argument("partition")
    p.add_argument("--fix", action="store_true")
    p.add_argument("--yes", action="store_true")
    p.set_defaults(func=cmd_logical)

    p = sub.add_parser("media")
    p.add_argument("dev")
    p.add_argument("--assessment")
    p.add_argument("--apply", action="store_true")
    p.add_argument("--yes", action="store_true")
    p.set_defaults(func=cmd_media)

    p = sub.add_parser("checksum")
    p.add_argument("directory")
    p.add_argument("outfile")
    p.set_defaults(func=cmd_checksum)

    p = sub.add_parser("verify")
    p.add_argument("directory")
    p.add_argument("checkfile")
    p.set_defaults(func=cmd_verify)

    args = ap.parse_args()
    if not getattr(args, "func", None):
        ap.print_help()
        return
    args.func(args)


if __name__ == "__main__":
    main()
