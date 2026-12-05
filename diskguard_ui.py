#!/usr/bin/env python3
"""diskguard Web UI 启动器：python3 diskguard_ui.py --port 8765

额外提供两个运维开关（都以 root 运行）：
  --stop              停止本机已在跑的实例
  --kill-pid PID...   终止孤儿/卡住的子命令（例如服务重启后残留的 mkfs）
"""

import argparse
import os
import signal
import sys

from diskguard import web
from diskguard.safety import audit


def main():
    ap = argparse.ArgumentParser(description="diskguard Web UI")
    ap.add_argument("--port", type=int, default=8765)
    ap.add_argument("--stop", action="store_true", help="停止已运行实例后退出")
    ap.add_argument("--kill-pid", type=int, nargs="+", metavar="PID",
                    help="终止指定进程（用于清理服务重启后残留的子命令）")
    a = ap.parse_args()

    if a.kill_pid:
        for pid in a.kill_pid:
            try:
                os.kill(pid, signal.SIGKILL)
                audit(f"KILL PID {pid}")
                print(f"killed {pid}")
            except ProcessLookupError:
                print(f"{pid} 已不存在")
            except Exception as e:
                print(f"{pid} 失败: {e}")
        return 0

    sys.argv = ["diskguard_ui.py", "--port", str(a.port)] + (
        ["--stop"] if a.stop else [])
    return web.main()


if __name__ == "__main__":
    sys.exit(main() or 0)
