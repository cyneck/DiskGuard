"""安全执行层：DRY-RUN 默认、二次确认、审计日志、红线拦截、设备预检。"""

import datetime
import os
import re
import shlex
import signal
import stat
import subprocess
import sys

AUDIT_DIR = os.path.expanduser("~/.diskguard")
AUDIT_LOG = os.path.join(AUDIT_DIR, "audit.log")

# 这些命令永远不允许由套件发出：坏盘上做写入式"修复"是高风险的
FORBIDDEN = [
    (r"badblocks\s+.*-(w|n)\b", "badblocks 的 -w/-n 是破坏性写入测试"),
    (r"\bdd\s+.*\bof=/dev/", "dd 直接写块设备本套件禁止，请用 ddrescue"),
    (r"\bfsck\s+.*-y\b", "写入式 fsck 必须走 repair fsck-fix 动作"),
    (r"\bshred\b", "本套件不执行擦除，退役请手动处理"),
]

RED_LINE_ADVICE = [
    "不在坏盘上跑 CHKDSK /f、可写 fsck、低格或坏道修复工具",
    "不对有异响的盘反复上电",
    "不用 dd/cp 硬拷坏盘，只用 ddrescue",
    "不把坏盘当唯一副本",
    "任何修复后必须：只读全盘无新增坏块 + 指标 2-4 周稳定 + hash 校验通过",
]


class JobCancelled(Exception):
    """用户主动中止任务。与错误区分开，日志不当作失败处理。"""


def die(msg):
    raise SystemExit("错误: " + msg)


def audit(message):
    os.makedirs(AUDIT_DIR, exist_ok=True)
    ts = datetime.datetime.now().isoformat(timespec="seconds")
    with open(AUDIT_LOG, "a") as f:
        f.write(f"{ts}\t{message}\n")


def confirm(phrase="YES"):
    try:
        return input(f"确认请输入 {phrase} 继续: ").strip() == phrase
    except EOFError:
        return False


def require_root():
    if os.geteuid() != 0:
        die("该操作需要 root，请用 sudo 运行")


def mounted_devices(dev):
    """只匹配本盘及其分区，避免 /dev/sda 误命中 /dev/sdaa1。"""
    out = []
    for line in open("/proc/mounts"):
        src = line.split()[0]
        if (src == dev or re.match(r"^" + re.escape(dev) + r"\d+$", src)
                or re.match(r"^" + re.escape(dev) + r"p\d+$", src)):
            out.append(src)
    return out


def preflight(dev, need_root=False, allow_mounted=False):
    if need_root:
        require_root()
    if not os.path.exists(dev):
        die(f"{dev} 不存在（请在宿主机真实终端运行）")
    if not stat.S_ISBLK(os.stat(dev).st_mode):
        die(f"{dev} 不是块设备")
    mounted = mounted_devices(dev)
    if mounted and not allow_mounted:
        die(f"{dev} 已挂载: {mounted}，请先卸载")
    name = os.path.basename(dev)
    holders = []
    if os.path.isdir(f"/sys/block/{name}/holders"):
        holders = os.listdir(f"/sys/block/{name}/holders")
    if holders:
        die(f"{dev} 被占用: {holders}")
    return {"mounted": mounted, "holders": holders}


def logical_sector_size(dev):
    """读取逻辑扇区大小；本套件按 512B 设计，4Kn 盘需明确拒绝。"""
    name = os.path.basename(dev)
    path = f"/sys/block/{name}/queue/logical_block_size"
    try:
        with open(path) as f:
            return int(f.read().strip())
    except (OSError, ValueError):
        return 512


class Executor:
    """统一命令执行器。apply=False 时只打印不执行。

    记录的 self.proc 让外部可以在任务卡住时中止正在跑的子进程
    （例如全量格式化大分区要几十分钟，用户不该只能干等）。
    """

    def __init__(self, apply=False, assume_yes=False, out=None, capture=False,
                 stream=False):
        self.apply = apply
        self.assume_yes = assume_yes
        self.out = out or print
        self.capture = capture
        # stream：边跑边把子进程输出转成日志行。ddrescue 这类长任务的进度
        # 是靠 \r 原地刷新输出的，必须实时读，否则界面几小时都是空白。
        self.stream = stream
        self.proc = None
        self.cancelled = False
        self.last = ""
        # 由调用方置位：ddrescue 这类"需要优雅收尾"的任务在终止时先发 SIGINT。
        self.graceful_cancel = False

    def say(self, text=""):
        self.out(text)

    def terminate(self, graceful=False):
        """中止当前子命令，并在下一次返回时抛 JobCancelled。

        graceful=True 先发 SIGINT 再兜底 kill：ddrescue 收到 SIGINT 才会把
        当前进度写进 map，直接 SIGKILL 会丢掉最后一段的进度记录。
        """
        self.cancelled = True
        p = self.proc
        if p is not None and p.poll() is None:
            try:
                if graceful or self.graceful_cancel:
                    p.send_signal(signal.SIGINT)
                    try:
                        p.wait(timeout=20)
                        return True
                    except subprocess.TimeoutExpired:
                        pass
                p.kill()
            except Exception:
                pass
            return True
        return False

    def check_command(self, cmd):
        line = shlex.join(cmd)
        for pat, reason in FORBIDDEN:
            if re.search(pat, line):
                die(f"红线拦截: {reason}\n  命令: {line}")

    def run(self, cmd, desc="", write=False, danger=False, phrase=None):
        self.check_command(cmd)
        line = shlex.join(cmd)
        header = f"[{desc}] " if desc else ""
        self.say(f"\n{header}{line}")
        if not self.apply:
            self.say("  (DRY-RUN，加 --apply 才执行)")
            audit(f"DRY-RUN {line}")
            return False
        if danger or phrase:
            p = phrase or "DESTROY"
            if not self.assume_yes and not confirm(p):
                die("已取消，未执行")
        audit(f"EXEC {line}")
        popen_kw = {}
        if self.capture or self.stream:
            popen_kw = {"stdout": subprocess.PIPE, "stderr": subprocess.STDOUT,
                        "text": True}
        self.proc = subprocess.Popen(cmd, **popen_kw)
        if self.stream:
            out = self._pump()
        else:
            out, _ = self.proc.communicate()
        code = self.proc.returncode
        if out:
            self.last = out.strip()
            if not self.stream:
                self.say(out.rstrip())
        self.proc = None
        if self.cancelled:
            audit(f"CANCELLED {line}")
            raise JobCancelled(f"已中止: {line}")
        if code:
            die(f"命令失败（退出码 {code}）: {line}")
        return True

    def _pump(self):
        """流式读取子进程输出。

        按 \\r 或 \\n 切行：ddrescue 的进度是原地刷新（\\r），若等到结束时
        才 communicate()，界面在整个镜像期间都是空白。同一行重复刷新时
        只记一次，避免日志被进度淹没。
        """
        lines, buf, tail = [], "", ""
        while True:
            ch = self.proc.stdout.read(1)
            if not ch:
                break
            if ch in "\r\n":
                line = buf.strip()
                buf = ""
                if not line or line == tail:
                    continue
                tail = line
                lines.append(line)
                self.say("  " + line)
            else:
                buf += ch
        if buf.strip():
            lines.append(buf.strip())
            self.say("  " + buf.strip())
        self.proc.wait()
        try:
            self.proc.stdout.close()
        except Exception:
            pass
        return "\n".join(lines)

    def note(self, text):
        self.say(f"\n说明: {text}")

    def red_lines(self):
        self.say("\n红线清单:")
        for item in RED_LINE_ADVICE:
            self.say(f"  - {item}")
