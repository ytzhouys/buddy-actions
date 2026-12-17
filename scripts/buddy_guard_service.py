#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Buddy 自愈守护 —— Windows 服务（360 碰不到的那道闸）。

为什么要有它（2026-12-16 / 12-17 教训）
--------------------------------------
360安全卫士的「开机加速」会在某次扫描里**一次性删光全部五个计划任务**
（12-16 23:14:45 事件 ID 141），而且删除正在运行的任务会**终止它的所有实例**
（常驻守护进程也会被杀）。计划任务之间互相保活的前提是"至少还有一个活着"，
被全删时这个前提就没了 → 需要一个**360 完全不碰的东西**来兜底。
Windows 服务不在"开机启动项"也不在"计划任务"的范畴里，360 的扫描覆盖不到。

它做什么
--------
以 LocalSystem 身份常驻，每 5 分钟跑一次 `ensure_tasks.py --light`：
  1. 检查并重建五个 Buddy 计划任务（被 360 删了就重建）；
  2. 确认常驻守护进程 BuddyDaemon 在跑，不在就拉起；
  3. 只做存在性自愈——不签到、不推送、不打扰。

注意：服务跑在 Session 0 的 SYSTEM 上下文，但所有文件读写必须落在**用户目录**，
所以子进程环境里显式指定 LOCALAPPDATA / USERPROFILE / APPDATA；
而计划任务本身仍以 Administrator 身份运行（ps1 里 Principal 指定），DPAPI 解密不受影响。

安装 / 卸载（管理员 PowerShell 或 cmd）：
    python buddy_guard_service.py --startup auto install
    python buddy_guard_service.py --remove
    net start BuddyAutoGuard / net stop BuddyAutoGuard
"""
from __future__ import annotations

import os
import subprocess
import sys
import threading
import time
import win32event
import win32service
import win32serviceutil

try:
    import servicemanager
except ImportError:  # 非 Windows
    servicemanager = None

SERVICE_NAME = "BuddyAutoGuard"
SERVICE_DISPLAY_NAME = "Buddy 加油站自愈守护"
SERVICE_DESCRIPTION = "每 5 分钟检查并重建 Buddy 签到相关计划任务，防止被 360 等清理工具删除。"

HERE = os.path.dirname(os.path.abspath(__file__))
ENSURE_PY = os.path.join(HERE, "ensure_tasks.py")
INTERVAL_SEC = 300                     # 5 分钟


def real_python() -> str:
    """拿到**真正的** python.exe 路径。

    坑：服务进程里 sys.executable 是 pythonservice.exe（pywin32 的服务宿主），
    用它去跑普通脚本会被当成"服务模块"导入 → 打印一句 NOTE 后以退出码 2 结束，
    自愈根本不会执行（12-17 实测）。所以要用同目录下的 python.exe。
    """
    cand = os.path.join(os.path.dirname(sys.executable), "python.exe")
    if os.path.isfile(cand):
        return cand
    cand = os.path.join(sys.path[0], "..", "python.exe")
    if os.path.isfile(cand):
        return os.path.abspath(cand)
    return sys.executable


def find_user_profile() -> str:
    """定位**交互用户**（Administrator）的 profile 目录。

    服务跑在 SYSTEM 上下文，os.environ["USERPROFILE"] / ["LOCALAPPDATA"]
    指向的是 systemprofile，所有文件都会落错地方。所以从注册表 ProfileList 里
    找 Administrator 用户的 ProfileImagePath，找不到再退回常规路径。
    """
    try:
        import winreg
        key = r"SOFTWARE\Microsoft\Windows NT\CurrentVersion\ProfileList"
        with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, key) as k:
            i = 0
            while True:
                try:
                    _sid, val, _t = winreg.EnumValue(k, i)
                except OSError:
                    break
                i += 1
                if val and val.rstrip("\\").lower().endswith("\\administrator"):
                    return val
    except Exception:  # noqa: BLE001
        pass
    return r"C:\Users\Administrator"


USER_PROFILE = find_user_profile()
LOCALAPPDATA = os.path.join(USER_PROFILE, "AppData", "Local")
LOG_FILE = os.path.join(LOCALAPPDATA, "BuddyCheckin", "service.log")


def log(msg: str) -> None:
    line = "[%s] %s" % (time.strftime("%Y-%m-%d %H:%M:%S"), msg)
    try:
        os.makedirs(os.path.dirname(LOG_FILE), exist_ok=True)
        with open(LOG_FILE, "a", encoding="utf-8") as f:
            f.write(line + "\n")
    except Exception:  # noqa: BLE001
        pass
    try:
        print(line, flush=True)
    except Exception:  # noqa: BLE001
        pass


def child_env() -> dict:
    """子进程环境：**以交互用户身份**呈现。

    两个必须覆盖的坑：
      1. 服务跑在 SYSTEM 上下文，`os.environ["USERNAME"]` 是 "SYSTEM"、
         `USERDOMAIN` 是机器名 → restore_tasks.ps1 里的
         `-UserId "$env:USERDOMAIN\\$env:USERNAME"` 会把任务的运行身份注册成
         SYSTEM，那样任务就读不到用户的 DPAPI 登录态，签到必失败。必须改成
         真实用户（Administrator）。
      2. `USERPROFILE` / `LOCALAPPDATA` 指向 systemprofile，日志和锁文件都会
         落到错误目录 → 全部指回用户目录。
    """
    env = os.environ.copy()
    user = os.path.basename(USER_PROFILE.rstrip("\\")) or "Administrator"
    domain = os.environ.get("COMPUTERNAME") or "."
    env["USERNAME"] = user
    env["USERDOMAIN"] = domain
    env["USERPROFILE"] = USER_PROFILE
    env["LOCALAPPDATA"] = LOCALAPPDATA
    env["APPDATA"] = os.path.join(USER_PROFILE, "AppData", "Roaming")
    env["HOMEDRIVE"] = "C:"
    env["HOMEPATH"] = "\\Users\\" + user
    env["PYTHONIOENCODING"] = "utf-8"
    return env


class BuddyGuardService(win32serviceutil.ServiceFramework):
    _svc_name_ = SERVICE_NAME
    _svc_display_name_ = SERVICE_DISPLAY_NAME
    _svc_description_ = SERVICE_DESCRIPTION

    def __init__(self, args):
        super().__init__(args)
        self.stop_event = win32event.CreateEvent(None, 0, 0, None)

    # --- SCM 回调 ---
    def SvcDoRun(self):
        if servicemanager is not None:
            servicemanager.LogMsg(servicemanager.EVENTLOG_INFORMATION_TYPE,
                                  servicemanager.PYS_SERVICE_STARTED,
                                  (self._svc_name_, ""))
        log("=== 服务启动，每 %d 秒自愈一次 ===" % INTERVAL_SEC)
        t = threading.Thread(target=self._loop, daemon=True)
        t.start()
        while True:
            if win32event.WaitForSingleObject(self.stop_event, 1000) == win32event.WAIT_OBJECT_0:
                break
        # 给子进程一点收尾时间，别让 SCM 等太久（它 30 秒后会强杀）
        t.join(timeout=5)
        log("=== 服务停止 ===")

    def SvcStop(self):
        self.ReportServiceStatus(win32service.SERVICE_STOP_PENDING)
        win32event.SetEvent(self.stop_event)

    # --- 主循环 ---
    def _loop(self):
        while True:
            try:
                r = subprocess.run(
                    [real_python(), ENSURE_PY, "--light", "--no-lock"],
                    capture_output=True, timeout=120, env=child_env())
                out = (r.stdout or b"").decode("utf-8", "replace").strip().splitlines()[-3:]
                for line in out:
                    log("  " + line.strip())
                if r.returncode != 0:
                    log("自愈返回非零(%s)" % r.returncode)
            except Exception as exc:  # noqa: BLE001
                log("自愈执行异常：%s: %s" % (type(exc).__name__, str(exc)[:150]))
            if win32event.WaitForSingleObject(self.stop_event, INTERVAL_SEC * 1000) == win32event.WAIT_OBJECT_0:
                return


def main() -> int:
    # pythonservice.exe 启动服务时会把**安装时记录的参数**（如 "--startup auto"）
    # 一起传进来，若按"有参数=管理命令"判断就会误走 HandleCommandLine 分支，
    # 打印一句 NOTE 然后直接退出（12-17 实测）。
    # 因此只有第一个参数是明确的管理子命令时才走管理分支，其余一律当服务运行。
    cmd = sys.argv[1].lower() if len(sys.argv) > 1 else ""
    if cmd in ("install", "remove", "start", "stop", "restart", "update", "pythonclass"):
        win32serviceutil.HandleCommandLine(BuddyGuardService)
        return 0
    if servicemanager is None:
        print("只能在 Windows 上作为服务运行")
        return 1
    servicemanager.Initialize()
    servicemanager.PrepareToHostSingle(BuddyGuardService)
    servicemanager.StartServiceCtrlDispatcher()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
