#!/usr/bin/env python3
# -*- coding: utf-8 -*-
r"""常驻自愈守护进程：每 10 分钟检查并重建计划任务 + 修复开机自启入口。

为什么需要它（12-13 实测）
--------------------------
清理Pro（SysCleanProService）在 12-12 22:05:16 把 \BuddyAuto\ 三个任务、
启动文件夹 VBS、HKCU/HKLM Run 键全部删掉。当时机器还在运行，但**没有任何进程
会重建它们**——计划任务自己被删了就不存在，开机自启要等下次登录。
结果 12-13 07:17 开机后，直到 08:39 才偶然恢复，中间 2 小时 22 分钟完全没跑，
今天的签到是靠补签才没漏。

这个守护进程不依赖计划任务：它由开机自启的 VBS 拉起，在内存里一直活着，
每 10 分钟跑一次 `ensure_tasks.py --light`。即使任务被清理工具删光，
只要机器开着且这个进程还在，十几分钟内就能把任务和自启入口全部恢复。

单例：同一时刻只允许一个守护进程（pid 锁文件），重复启动会直接退出。
"""
from __future__ import annotations

import os
import subprocess
import sys
import time
from datetime import datetime

HERE = os.path.dirname(os.path.abspath(__file__))
if HERE not in sys.path:
    sys.path.insert(0, HERE)

import daily  # noqa: E402

ENSURE_PY = os.path.join(HERE, "ensure_tasks.py")
LOCALAPPDATA = os.environ.get("LOCALAPPDATA", os.path.expanduser("~\\AppData\\Local"))
BASE_DIR = os.path.join(LOCALAPPDATA, "BuddyCheckin")
DAEMON_LOCK = os.path.join(BASE_DIR, "guard_daemon.lock")
DAEMON_LOG = os.path.join(BASE_DIR, "guard_daemon.log")
INTERVAL_SEC = 600          # 10 分钟
FIRST_RUN_DELAY = 60        # 启动后先歇 1 分钟，别和开机那波任务抢


def log(msg: str) -> None:
    line = "[%s] %s" % (datetime.now().strftime("%Y-%m-%d %H:%M:%S"), msg)
    print(line, flush=True)
    try:
        os.makedirs(BASE_DIR, exist_ok=True)
        with open(DAEMON_LOG, "a", encoding="utf-8") as f:
            f.write(line + "\n")
    except Exception:  # noqa: BLE001
        pass


def acquire_singleton() -> bool:
    """抢 pid 锁，保证只有一个守护进程。抢不到就直接退出（说明已有）。"""
    if os.name != "nt":
        return True
    try:
        os.makedirs(BASE_DIR, exist_ok=True)
        fd = os.open(DAEMON_LOCK, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
    except FileExistsError:
        # 已有实例？读 pid 判断是活是死
        try:
            with open(DAEMON_LOCK, "r", encoding="utf-8") as f:
                pid = int((f.read() or "0").strip() or 0)
        except Exception:  # noqa: BLE001
            pid = 0
        if pid and daily._pid_alive(pid):
            return False
        try:
            os.remove(DAEMON_LOCK)
        except OSError:
            return False
        return acquire_singleton()
    except Exception:  # noqa: BLE001
        return True
    try:
        os.write(fd, str(os.getpid()).encode("ascii"))
    finally:
        os.close(fd)
    return True


def run_selfheal() -> None:
    try:
        r = subprocess.run(
            [sys.executable, ENSURE_PY, "--light", "--no-lock"],
            cwd=os.path.dirname(HERE), capture_output=True, timeout=180)
        out = (r.stdout or b"").decode("utf-8", "replace").strip().splitlines()[-3:]
        for line in out:
            log("  " + line.strip())
        if r.returncode != 0:
            log("自愈返回非零(%s)" % r.returncode)
    except Exception as exc:  # noqa: BLE001
        log("自愈执行异常：%s: %s" % (type(exc).__name__, str(exc)[:120]))


def main() -> int:
    if not acquire_singleton():
        return 0
    log("=== 自愈守护进程启动（每 %d 秒检查一次）===" % INTERVAL_SEC)
    time.sleep(FIRST_RUN_DELAY)
    while True:
        run_selfheal()
        time.sleep(INTERVAL_SEC)


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except KeyboardInterrupt:
        raise SystemExit(0)
