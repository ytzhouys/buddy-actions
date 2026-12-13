#!/usr/bin/env python3
# -*- coding: utf-8 -*-
r"""开机守护：确保 Buddy 签到计划任务存在且当天不漏签。

运行入口（三处，均幂等）：
  * 启动文件夹 VBS / HKCU Run 键：开机登录时调用 --boot
  * 手动：python scripts/ensure_tasks.py

做三件事：
  1) 调用 restore_tasks.ps1，把两个任务幂等重建到 \BuddyAuto\ 子文件夹，
     并清掉根路径历史遗留任务（根路径任务曾莫名消失，导致漏签）。
  2) 读当天 local.log，判断今天是否已经签到；已签则什么都不做（不重复推卡）。
  3) 若已过 07:00 且当天无签到记录，补跑一次 local_checkin.py（会经云端代推飞书）。
"""
from __future__ import annotations

import os
import shutil
import subprocess
import sys
import time
from datetime import datetime

HERE = os.path.dirname(os.path.abspath(__file__))
if HERE not in sys.path:
    sys.path.insert(0, HERE)

import daily  # noqa: E402

WORKDIR = os.path.dirname(HERE)
RESTORE_PS1 = os.path.join(HERE, "restore_tasks.ps1")
CHECKIN_PY = os.path.join(HERE, "local_checkin.py")
VBS_SRC = os.path.join(HERE, "buddy_guard.vbs")
VBS_NAME = "BuddyAutoGuard.vbs"

# 开机自启要铺多个入口：清理工具（12-13 实测 SysCleanProService）会把
# 启动文件夹和 Run 键一起清掉，只留一个入口等于没有。
STARTUP_USER = os.path.join(
    os.environ.get("APPDATA", ""), "Microsoft", "Windows", "Start Menu", "Programs", "Startup")
STARTUP_COMMON = os.path.join(
    os.environ.get("ProgramData", r"C:\ProgramData"),
    "Microsoft", "Windows", "Start Menu", "Programs", "Startup")
RUN_CMD = 'wscript.exe "%s"' % VBS_SRC
LOCALAPPDATA = os.environ.get("LOCALAPPDATA", os.path.expanduser("~\\AppData\\Local"))
BASE_DIR = os.path.join(LOCALAPPDATA, "BuddyCheckin")
GUARD_LOG = os.path.join(BASE_DIR, "guard.log")
CHECKIN_LOG = os.path.join(BASE_DIR, "local.log")

# 过了这个点还没签到才补跑（避免开机过早与 06:30 定时任务抢跑/重复推卡）
CHECKIN_AFTER_HOUR = 7


def log(msg: str) -> None:
    line = "[%s] %s" % (datetime.now().strftime("%Y-%m-%d %H:%M:%S"), msg)
    print(line, flush=True)
    try:
        os.makedirs(BASE_DIR, exist_ok=True)
        with open(GUARD_LOG, "a", encoding="utf-8") as f:
            f.write(line + "\n")
    except Exception:  # noqa: BLE001
        pass


def powershell_path() -> str:
    for p in (
        os.path.join(os.environ.get("WINDIR", r"C:\Windows"),
                     "System32", "WindowsPowerShell", "v1.0", "powershell.exe"),
    ):
        if os.path.isfile(p):
            return p
    return "powershell"


def restore_tasks() -> bool:
    """调用 ps1 幂等重建任务；返回是否成功。"""
    if not os.path.isfile(RESTORE_PS1):
        log("找不到 restore_tasks.ps1，跳过任务重建")
        return False
    ps = powershell_path()
    cmd = [ps, "-NoProfile", "-ExecutionPolicy", "Bypass",
           "-WindowStyle", "Hidden", "-File", RESTORE_PS1]
    try:
        # PowerShell 5.1 中文输出多为 GBK：先按 utf-8 严格解，失败退回 gbk
        r = subprocess.run(cmd, capture_output=True, timeout=180,
                           creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        def dec(raw: bytes) -> str:
            if not raw:
                return ""
            try:
                return raw.decode("utf-8")
            except UnicodeDecodeError:
                return raw.decode("gbk", "replace")
        out = dec(r.stdout).strip()
        err = dec(r.stderr).strip()
        for line in out.splitlines():
            log("  " + line.strip())
        if r.returncode != 0:
            log("任务重建脚本返回非零(%s)：%s" % (r.returncode, err[:300]))
            return False
        if err:
            log("任务重建脚本 stderr：%s" % err[:300])
        return True
    except Exception as exc:  # noqa: BLE001
        log("调用任务重建脚本失败：%s: %s" % (type(exc).__name__, str(exc)[:200]))
        return False


def signed_today() -> bool:
    """读当天 local.log：有『签到：』记录即视为今天已处理（含 skipped）。"""
    today = datetime.now().strftime("%Y-%m-%d")
    try:
        if not os.path.isfile(CHECKIN_LOG):
            return False
        with open(CHECKIN_LOG, "r", encoding="utf-8", errors="replace") as f:
            lines = f.readlines()
        for line in lines:
            if not line.startswith("[%s " % today):
                continue
            if "签到：" in line and ("checked_in" in line or "skipped" in line):
                return True
        return False
    except Exception as exc:  # noqa: BLE001
        log("读取签到日志失败：%s" % type(exc).__name__)
        return False


def run_checkin() -> bool:
    py = sys.executable
    note = "今日 06:30 定时任务未成功，本卡片由开机守护补签（详见 guard.log）"
    try:
        # --no-lock：调用方已持有本机互斥锁，子进程再抢会互等
        r = subprocess.run([py, CHECKIN_PY, "--note", note, "--no-lock"], cwd=WORKDIR,
                           capture_output=True, timeout=600,
                           creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        raw = r.stdout or b""
        try:
            out = raw.decode("utf-8")
        except UnicodeDecodeError:
            out = raw.decode("gbk", "replace")
        for line in out.strip().splitlines()[-12:]:
            log("  " + line.strip())
        if r.returncode != 0:
            eraw = r.stderr or b""
            try:
                etxt = eraw.decode("utf-8")
            except UnicodeDecodeError:
                etxt = eraw.decode("gbk", "replace")
            log("补跑签到返回非零(%s)：%s" % (r.returncode, etxt[:300]))
            return False
        return True
    except Exception as exc:  # noqa: BLE001
        log("补跑签到失败：%s: %s" % (type(exc).__name__, str(exc)[:200]))
        return False


def ensure_autostart() -> bool:
    """确保开机自启入口齐全：启动文件夹两份 + HKCU/HKLM Run 两个键。

    12-13 实测：清理Pro（SysCleanProService）在 12-12 22:05 把三个任务、
    启动文件夹 VBS、HKCU Run 键一起删了。此前没有任何代码负责重新部署自启项
    （12-07 是手动做的），于是 07:17 开机后什么都没重建，任务再也没回来。
    所以这里必须**每次运行都检查并补齐**，而不是"已存在就跳过"。
    """
    if os.name != "nt":
        return True
    ok = True
    try:
        import winreg
    except ImportError:  # pragma: no cover
        return True

    # 1) 两个启动文件夹各放一份 VBS 副本（用户级 + 公共级）
    for folder in (STARTUP_USER, STARTUP_COMMON):
        try:
            os.makedirs(folder, exist_ok=True)
            dst = os.path.join(folder, VBS_NAME)
            same = False
            if os.path.isfile(dst):
                try:
                    with open(VBS_SRC, "rb") as a, open(dst, "rb") as b:
                        same = a.read() == b.read()
                except OSError:
                    same = False
            if not same:
                shutil.copy2(VBS_SRC, dst)
                log("已部署开机自启启动器：%s" % dst)
        except Exception as exc:  # noqa: BLE001
            log("部署启动文件夹自启失败（%s）：%s" % (folder, type(exc).__name__))
            ok = False

    # 2) HKCU Run + HKLM Run 都指向项目目录里的 VBS（不依赖启动文件夹副本）
    for hive, path, label in (
            (winreg.HKEY_CURRENT_USER, r"Software\Microsoft\Windows\CurrentVersion\Run", "HKCU Run"),
            (winreg.HKEY_LOCAL_MACHINE, r"Software\Microsoft\Windows\CurrentVersion\Run", "HKLM Run")):
        try:
            with winreg.OpenKey(hive, path, 0, winreg.KEY_READ | winreg.KEY_SET_VALUE) as k:
                try:
                    cur, _ = winreg.QueryValueEx(k, "BuddyAutoGuard")
                except FileNotFoundError:
                    cur = None
                if cur != RUN_CMD:
                    winreg.SetValueEx(k, "BuddyAutoGuard", 0, winreg.REG_SZ, RUN_CMD)
                    log("已修复开机自启项：%s" % label)
        except FileNotFoundError:
            try:
                with winreg.CreateKey(hive, path, 0, winreg.KEY_SET_VALUE) as k:
                    winreg.SetValueEx(k, "BuddyAutoGuard", 0, winreg.REG_SZ, RUN_CMD)
                log("已写入开机自启项：%s" % label)
            except PermissionError:
                log("写 %s 无权限，跳过" % label)
            except Exception as exc:  # noqa: BLE001
                log("写 %s 失败：%s" % (label, type(exc).__name__))
                ok = False
        except PermissionError:
            log("写 %s 无权限，跳过" % label)
        except Exception as exc:  # noqa: BLE001
            log("写 %s 异常：%s" % (label, type(exc).__name__))
            ok = False
    return ok


def ensure_daemon() -> bool:
    """确保常驻自愈守护进程活着；不在就拉起来。

    12-13 实测：清理Pro 除了删任务和自启项，**还会杀进程**——守护进程和它拉起的
    子进程都被清掉（退出码 5 = ACCESS_DENIED）。所以守护进程不能只靠 VBS 拉起
    （VBS 只在登录时跑），要由每小时的自愈任务兜底拉起，形成互相保活：
        守护进程 → 保证任务和自启入口存在
        自愈任务 → 保证守护进程存在
    """
    if os.name != "nt":
        return True
    daemon_py = os.path.join(HERE, "guard_daemon.py")
    lock_file = os.path.join(BASE_DIR, "guard_daemon.lock")
    if not os.path.isfile(daemon_py):
        return False
    # 已经在跑？
    try:
        with open(lock_file, "r", encoding="utf-8") as f:
            pid = int((f.read() or "0").strip() or 0)
        if pid and daily._pid_alive(pid):
            return True
    except Exception:  # noqa: BLE001
        pass
    # 找 pythonw 启动（GUI 版，无控制台）
    pyw = ""
    try:
        import glob
        cands = sorted(glob.glob(os.path.join(
            os.path.expanduser("~"), ".workbuddy", "binaries", "python",
            "versions", "*", "pythonw.exe")), reverse=True)
        if cands:
            pyw = cands[0]
    except Exception:  # noqa: BLE001
        pass
    if not pyw:
        log("找不到 pythonw.exe，无法拉起守护进程")
        return False
    try:
        DETACHED = 0x00000008 | 0x00000200
        p = subprocess.Popen([pyw, daemon_py], creationflags=DETACHED, close_fds=True)
        log("已拉起常驻自愈守护进程（pid=%s）" % p.pid)
        return True
    except Exception as exc:  # noqa: BLE001
        log("拉起守护进程失败：%s: %s" % (type(exc).__name__, str(exc)[:120]))
        return False


def main() -> int:
    log("=== 开机守护启动 ===")

    # 本机互斥：开机时多个任务常被同时补跑（12-11 08:07 就是），串行化避免互相踩
    # --no-lock：被常驻守护进程调用时用（守护进程自己已在跑，不该和业务任务抢锁）
    if "--no-lock" not in sys.argv and not daily.acquire_lock(wait_sec=180):
        log("本机任务锁被占用，本次守护跳过")
        return 0
    try:
        return _main()
    finally:
        if "--no-lock" not in sys.argv:
            daily.release_lock()


def _main() -> int:
    # --light：只做"任务 + 自启入口"的自愈，不补签、不收取、不巡检。
    # 给每小时跑一次的守护任务用，开销小。
    light = "--light" in sys.argv
    log("=== 开机守护启动%s ===" % ("（轻量自愈）" if light else ""))

    # 0.1) 先确保开机自启入口齐全——被清理工具删掉时，任务重建了也白搭
    if ensure_autostart():
        log("开机自启入口齐全")
    else:
        log("开机自启入口有缺失，已尽量补齐")

    # 0) 先读重建前的任务快照：重建会把 LastTaskResult 清零，退出码证据只在重建前存在
    pre_info = None
    try:
        import task_health
        pre_info = task_health.task_info()
        if pre_info and not (pre_info.get("last_run") or "").startswith(
                datetime.now().strftime("%Y-%m-%d")):
            pre_info = None  # 不是今天的记录，说明今天还没跑过，没有退出码可看
    except Exception as exc:  # noqa: BLE001
        log("读取任务快照失败（忽略）：%s" % type(exc).__name__)

    # 1) 幂等重建任务（这是防『任务消失导致漏签』的核心）
    ok = restore_tasks()

    if light:
        # 轻量模式到此为止：只管"任务存在 + 自启入口齐全 + 守护进程活着"，不补签不收取不巡检
        ensure_daemon()
        log("=== 轻量自愈结束（任务重建 %s）===" % ("成功" if ok else "失败"))
        return 0 if ok else 1

    # 2) 判断当天是否已签，决定是否补跑
    if signed_today():
        log("今天已有签到记录，跳过补跑（不重复推卡）")
    elif datetime.now().hour < CHECKIN_AFTER_HOUR:
        log("当前早于 %d:00，交给 06:30 定时任务，不补跑" % CHECKIN_AFTER_HOUR)
    else:
        log("今天尚无签到记录且已过 %d:00，补跑一次签到" % CHECKIN_AFTER_HOUR)
        if run_checkin():
            log("补跑签到完成")
        else:
            log("补跑签到未成功，等待看门狗告警")

    # 3.5) 开机顺手收一趟猫：若猫已归来，立即领积分，不用等整点任务
    if "--no-travel-claim" not in sys.argv:
        try:
            import travel_claim
            r = travel_claim.run(notify=False, lock=False)   # 已持锁，避免嵌套抢锁
            if r.get("claimed"):
                log("开机顺带领取旅行积分 +%s" % r["claimed"])
        except Exception as exc:  # noqa: BLE001
            log("顺带领取旅行积分失败（忽略）：%s" % type(exc).__name__)

    # 3) 核对任务层执行结果：退出码非 0 直接告警（补签上面已做，这里不再重复补）
    if "--no-health" not in sys.argv:
        try:
            import task_health
            res = task_health.check(notify=True, compensate=False, info=pre_info)
            log("任务层检查：%s / %s" % (res.get("status"),
                                     res.get("comp_msg") or res.get("detail")))
        except Exception as exc:  # noqa: BLE001
            log("任务层检查异常（不影响补签）：%s" % type(exc).__name__)

    log("=== 开机守护结束（任务重建 %s）===" % ("成功" if ok else "失败"))
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
