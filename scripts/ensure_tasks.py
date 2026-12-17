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
                           capture_output=True, timeout=600, env=daily.child_env(),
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
    """确保**版本无关**的开机自启入口：公共启动文件夹副本 + HKLM Run。

    为什么是"版本无关"：这两个入口指向项目目录里的 `buddy_guard.vbs`，
    而 VBS 内部是**通配查找** `~/.workbuddy/binaries/python/versions/*/pythonw.exe`，
    所以 WorkBuddy 换 Python 版本目录也不会失效。

    为什么只写这两处、**不写 HKCU Run**：
    360安全卫士会扫描并"禁止自启动"用户级 Run 键（12-13 实测它删过 HKCU 那条）。
    写回去只会和它无限拉锯（它禁 → 我写 → 它再禁）。
    公共启动文件夹是管理员级的、HKLM Run 是机器级的，都不在它的用户级扫描范围。

    12-17 起这个函数**恢复写回**（12-13 曾经改成只看不写），因为它是
    "Windows 服务失效时"的第二道兜底：即使服务因 Python 换版本而起不来，
    登录时这两个入口仍会用**最新**的 pythonw 重建任务并补签。
    """
    if os.name != "nt":
        return True
    ok = True
    try:
        import winreg
    except ImportError:  # pragma: no cover
        return True

    # 1) 公共启动文件夹放一份 VBS 副本（机器级，360 用户级扫描一般不碰）
    try:
        os.makedirs(STARTUP_COMMON, exist_ok=True)
        dst = os.path.join(STARTUP_COMMON, VBS_NAME)
        same = False
        if os.path.isfile(dst):
            try:
                with open(VBS_SRC, "rb") as a, open(dst, "rb") as b:
                    same = a.read() == b.read()
            except OSError:
                same = False
        if not same:
            shutil.copy2(VBS_SRC, dst)
            log("已部署公共启动文件夹自启：%s" % dst)
    except Exception as exc:  # noqa: BLE001
        log("部署公共启动文件夹自启失败：%s" % type(exc).__name__)
        ok = False

    # 2) HKLM Run 指向项目目录里的 VBS（版本无关）
    try:
        with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE,
                            r"Software\Microsoft\Windows\CurrentVersion\Run",
                            0, winreg.KEY_READ | winreg.KEY_SET_VALUE) as k:
            try:
                cur, _ = winreg.QueryValueEx(k, "BuddyAutoGuard")
            except FileNotFoundError:
                cur = None
            if cur != RUN_CMD:
                winreg.SetValueEx(k, "BuddyAutoGuard", 0, winreg.REG_SZ, RUN_CMD)
                log("已写入开机自启项：HKLM Run")
    except PermissionError:
        log("写 HKLM Run 无权限，跳过")
    except Exception as exc:  # noqa: BLE001
        log("写 HKLM Run 失败：%s" % type(exc).__name__)
        ok = False

    # 3) HKCU Run：只报告，不写回（360 会禁它，写回去只会拉锯）
    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER,
                            r"Software\Microsoft\Windows\CurrentVersion\Run", 0, winreg.KEY_READ) as k:
            try:
                winreg.QueryValueEx(k, "BuddyAutoGuard")
                log("开机自启项 HKCU Run：存在（360 可能会禁它，不影响主链路）")
            except FileNotFoundError:
                log("开机自启项 HKCU Run：缺失（正常，不影响，自愈由服务+公共启动文件夹承担）")
    except Exception:  # noqa: BLE001
        pass
    return ok


def ensure_daemon() -> bool:
    """确保常驻自愈守护进程活着；不在就拉起来。

    启动方式必须是**任务计划**（Start-ScheduledTask），不能用 DETACHED 手动拉起：
    12-13 实测两次——DETACHED 的 pythonw 一 spawn 子进程就被拒（退出码 5 =
    ACCESS_DENIED），连带自己被清掉；而任务计划启动的 pythonw 全部正常完成。

    平时不做任何动作（只做一次只读探测），避免频繁拉起子进程。
    """
    if os.name != "nt":
        return True
    # 判断守护是否活着：**用锁文件探测**（OS 级锁，进程退出自动释放）。
    # 不看 pid（会被系统回收给别的进程误判），也不只看心跳——任务被重建时会先
    # Stop 掉实例，进程已死但心跳还停在上一轮（12-17 踩过）。
    try:
        import guard_daemon
        if guard_daemon.daemon_alive():
            return True
        log("守护进程不在（锁无人持有），准备重新拉起")
    except Exception as exc:  # noqa: BLE001
        log("探测守护进程失败（按未运行处理）：%s" % type(exc).__name__)
    # 兜底：锁探测异常时再看一眼心跳，60 秒内更新过就当它在跑
    hb = os.path.join(BASE_DIR, "daemon_heartbeat.txt")
    try:
        age = time.time() - os.path.getmtime(hb)
        if age < 60:
            log("心跳刚更新（%.0f 秒前），判定为在运行" % age)
            return True
    except OSError:
        pass
    # 不在 → 通过任务计划启动守护任务（\BuddyGuard\BuddyDaemon，开机/登录自启常驻）
    try:
        ps = powershell_path()
        cmd = [ps, "-NoProfile", "-ExecutionPolicy", "Bypass", "-WindowStyle", "Hidden",
               "-Command", "Start-ScheduledTask -TaskName 'BuddyDaemon' -TaskPath '\\BuddyGuard\\'"]
        r = subprocess.run(cmd, capture_output=True, timeout=90)
        if r.returncode == 0:
            log("已通过任务计划拉起常驻自愈守护（\\BuddyGuard\\BuddyDaemon）")
            return True
        log("启动守护任务返回非零(%s)" % r.returncode)
        return False
    except Exception as exc:  # noqa: BLE001
        log("拉起守护任务失败：%s: %s" % (type(exc).__name__, str(exc)[:120]))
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

    # 常驻守护进程必须无条件保活。
    # 12-17 复盘：原来只在 light 分支调用 ensure_daemon()，而 BuddySelfHeal 任务
    # 因 ps1 里 Ensure-HourlyTask 缺 Arguments 参数（实际跑成完整模式），
    # 导致 ensure_daemon 一次都没被调用 → 守护进程 12-13 23:04 死后没人拉起
    # → 12-16 23:14 五个任务被 360 删光后，整条链彻底断掉，今天没执行。
    ensure_daemon()

    if light:
        # 轻量模式到此为止：只管"任务存在 + 自启入口齐全 + 守护进程活着"，不补签不收取不巡检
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
