#!/usr/bin/env python3
# -*- coding: utf-8 -*-
r"""常驻自愈守护进程：每 10 分钟检查并重建计划任务 + 修复开机自启入口 + 签到兜底。

为什么需要它（12-13 实测）
--------------------------
清理Pro（SysCleanProService）在 12-12 22:05:16 把 \BuddyAuto\ 三个任务、
启动文件夹 VBS、HKCU/HKLM Run 键全部删掉。当时机器还在运行，但**没有任何进程
会重建它们**——计划任务自己被删了就不存在，开机自启要等下次登录。
结果 12-13 07:17 开机后，直到 08:39 才偶然恢复，中间 2 小时 22 分钟完全没跑，
今天的签到是靠补签才没漏。

这个守护进程不依赖计划任务：它由开机自启的 VBS 拉起，在内存里一直活着，
每 10 分钟做三件事：
  1) 任务/自启入口在不在 → 不在就重建（ensure_tasks.py --light）；
  2) 今天签了没 → 到点没签就直接签（local_checkin.py），**签到不再依赖计划任务**；
  3) 猫回来了没 → 有就领（travel_claim.py）。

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
CHECKIN_PY = os.path.join(HERE, "local_checkin.py")
TRAVEL_PY = os.path.join(HERE, "travel_claim.py")
LOCALAPPDATA = os.environ.get("LOCALAPPDATA", os.path.expanduser("~\\AppData\\Local"))
BASE_DIR = os.path.join(LOCALAPPDATA, "BuddyCheckin")
DAEMON_LOCK = os.path.join(BASE_DIR, "guard_daemon.lock")
HEARTBEAT_FILE = os.path.join(BASE_DIR, "daemon_heartbeat.txt")
DAEMON_LOG = os.path.join(BASE_DIR, "guard_daemon.log")
INTERVAL_SEC = 600          # 10 分钟
FIRST_RUN_DELAY = 60        # 启动后先歇 1 分钟，别和开机那波任务抢
CHECKIN_AFTER = (6, 35)     # 06:35 之后如果还没签，就由守护进程签（06:30 任务通常已跑）
TRAVEL_MIN_INTERVAL = 3600  # 收取动作每小时最多一次
LAST_TRAVEL = {"ts": 0.0}
TASK_CHECK_INTERVAL = 3600  # 任务体检每小时一次（避免频繁拉起子进程被清理工具盯上）
LAST_CHECK = {"ts": 0.0}


def task_health_signed_today() -> bool:
    """今天是否已签到（只读本地日志，不拉起任何子进程）。"""
    import task_health
    return task_health.signed_today()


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
    """抢独占文件锁，保证只有一个守护进程。

    **不能用 pid 判断**：12-13 实测 pid 会被系统回收给别的进程，
    OpenProcess 仍成功 → 误判"守护还在跑" → 新实例直接退出 → 守护彻底断线。
    文件锁由操作系统在进程退出时自动释放，没有这种歧义。
    """
    global _lock_handle
    if os.name != "nt":
        return True
    try:
        import msvcrt
        os.makedirs(BASE_DIR, exist_ok=True)
        f = open(DAEMON_LOCK, "a+b")
        f.seek(0, os.SEEK_END)
        if f.tell() == 0:
            f.write(b"1")
            f.flush()
        f.seek(0)
        try:
            msvcrt.locking(f.fileno(), msvcrt.LK_NBLCK, 1)
        except OSError:
            f.close()
            return False
        _lock_handle = f          # 保持句柄；进程退出时 OS 自动释放锁
        try:
            f.seek(0)
            f.truncate()
            f.write(str(os.getpid()).encode("ascii"))
            f.flush()
        except OSError:
            pass
        return True
    except Exception:  # noqa: BLE001
        return True


def heartbeat() -> None:
    """写心跳文件：外部据此判断守护是否还活着（不依赖 pid）。"""
    try:
        with open(HEARTBEAT_FILE, "w", encoding="utf-8") as f:
            f.write(datetime.now().strftime("%Y-%m-%d %H:%M:%S"))
    except Exception:  # noqa: BLE001
        pass


def _decode(raw: bytes) -> str:
    """解子进程输出：Windows 下 print 走 locale 编码（GBK），优先按 GBK 试。"""
    if not raw:
        return ""
    for enc in ("gbk", "utf-8"):
        try:
            return raw.decode(enc)
        except UnicodeDecodeError:
            continue
    return raw.decode("gbk", "replace")


def run_selfheal() -> None:
    try:
        r = subprocess.run(
            [sys.executable, ENSURE_PY, "--light", "--no-lock"],
            cwd=os.path.dirname(HERE), capture_output=True, timeout=180, env=daily.child_env())
        out = _decode(r.stdout or b"").strip().splitlines()[-3:]
        for line in out:
            log("  " + line.strip())
        if r.returncode != 0:
            log("自愈返回非零(%s)" % r.returncode)
    except Exception as exc:  # noqa: BLE001
        log("自愈执行异常：%s: %s" % (type(exc).__name__, str(exc)[:120]))


def run_checkin() -> None:
    """签到兜底：任务被清理掉时，由守护进程直接把当天补上。

    注意不加 --no-lock：守护进程本身不持业务锁，签到脚本自己抢锁，
    正好和可能正在跑的任务互斥。
    """
    note = "06:30 定时任务未成功或已被清理，本卡片由常驻守护进程补签"
    try:
        r = subprocess.run(
            [sys.executable, CHECKIN_PY, "--note", note],
            cwd=os.path.dirname(HERE), capture_output=True, timeout=600, env=daily.child_env())
        out = _decode(r.stdout or b"").strip().splitlines()[-4:]
        for line in out:
            log("  " + line.strip())
        if r.returncode != 0:
            log("补签返回非零(%s)" % r.returncode)
    except Exception as exc:  # noqa: BLE001
        log("补签执行异常：%s: %s" % (type(exc).__name__, str(exc)[:120]))


def run_travel_claim() -> None:
    """收取猫猫归来积分（同样不依赖计划任务）。"""
    try:
        r = subprocess.run(
            [sys.executable, TRAVEL_PY],
            cwd=os.path.dirname(HERE), capture_output=True, timeout=300, env=daily.child_env())
        out = _decode(r.stdout or b"").strip().splitlines()[-3:]
        for line in out:
            log("  " + line.strip())
    except Exception as exc:  # noqa: BLE001
        log("收取执行异常：%s: %s" % (type(exc).__name__, str(exc)[:120]))


def quick_state() -> tuple[list, bool]:
    """快速体检：返回 (任务异常列表, 今天是否已签)。不做任何修改。

    判定口径必须和 task_health 一致，否则会误报：
      * failed（跑过且退出码非 0）→ 异常；
      * unknown（读不到，多半是任务被删）→ 异常；
      * not_run：任务重建后 LastRunTime 会变 1999-11-30，**天天如此**。
        只有「每日签到」+「今天确实没签」+「已过 08:00」才算异常；
        已签到说明补签做过了，不该反复重建。

    三个任务用**一次** PowerShell 调用查完（12-13：清理Pro 会连进程一起杀，
    短时间内大量拉起子进程容易撞上它的清理窗口）。
    """
    import task_health
    bad = []
    now = datetime.now()
    signed = task_health.signed_today()
    infos = task_health.task_info_batch([n for n, _c, _w in task_health.TASKS])
    for name, cn, watch in task_health.TASKS:
        info = infos.get(name)
        ev = task_health.evaluate(info, now)
        if ev["status"] in ("failed", "unknown"):
            bad.append("%s(%s)" % (cn, ev["status"]))
        elif ev["status"] == "not_run" and watch and not signed \
                and now.hour >= task_health.EARLIEST_ALERT_HOUR:
            bad.append("%s(%s)" % (cn, ev["status"]))
    return bad, signed


def tick() -> None:
    """一轮体检 + 必要动作。日常几乎零开销，出问题才动作。

    降低"进程特征"是刻意的：12-13 实测清理Pro 会连进程一起杀（守护进程和它
    拉起的子进程都被清掉，退出码 5 = ACCESS_DENIED）。所以：
      * 签到判定只读本地日志，**不拉起任何子进程**；
      * 任务体检（1 次外部调用）限频每小时一次；
      * 收取限频每小时一次。
    平时一轮几乎零 spawn，被清理窗口撞上的概率大幅降低。
    """
    now = datetime.now()
    try:
        signed = task_health_signed_today()
    except Exception as exc:  # noqa: BLE001
        log("签到状态读取异常：%s: %s" % (type(exc).__name__, str(exc)[:120]))
        return

    # 任务体检：每小时一次即可（异常时的重建才是关键）
    if time.time() - LAST_CHECK["ts"] >= TASK_CHECK_INTERVAL:
        LAST_CHECK["ts"] = time.time()
        try:
            bad, _ = quick_state()
        except Exception as exc:  # noqa: BLE001
            bad = []
            log("任务体检异常：%s: %s" % (type(exc).__name__, str(exc)[:120]))
        if bad:
            log("任务异常：%s → 触发重建" % "、".join(bad))
            run_selfheal()

    # 签到兜底：过了 06:35 还没签，就由守护进程签（任务被清理时靠这条）
    if (now.hour, now.minute) >= CHECKIN_AFTER and not signed:
        log("今天还没签到 → 由守护进程补签")
        run_checkin()

    # 猫归来积分：限频每小时一次（travel_claim 内部幂等，arrived 才领）
    if time.time() - LAST_TRAVEL["ts"] >= TRAVEL_MIN_INTERVAL:
        LAST_TRAVEL["ts"] = time.time()
        run_travel_claim()


def daemon_alive() -> bool:
    """探测守护进程是否真的活着——**用 OS 文件锁判定**，不靠 pid、不靠心跳。

    12-17 踩过两个坑：
      * pid 会被系统回收给别的进程 → OpenProcess 仍成功 → 误判"还活着"；
      * 心跳文件 25 分钟内更新也不代表进程还在（任务被重建时会先 Stop 再重建，
        进程已经没了，但心跳还停在上一轮）。
    锁是 OS 级对象，进程退出必然释放；拿不到锁 = 确实有人在跑。
    """
    if os.name != "nt":
        return True
    try:
        import msvcrt
        f = open(DAEMON_LOCK, "a+b")
        try:
            f.seek(0, os.SEEK_END)
            if f.tell() == 0:
                f.write(b"1")
                f.flush()
            f.seek(0)
            try:
                msvcrt.locking(f.fileno(), msvcrt.LK_NBLCK, 1)
            except OSError:
                return True          # 锁被占 → 有实例在跑
            try:
                msvcrt.locking(f.fileno(), msvcrt.LK_UNLCK, 1)
            except OSError:
                pass
            return False             # 拿到锁 → 没人持有
        finally:
            try:
                f.close()
            except Exception:  # noqa: BLE001
                pass
    except Exception:  # noqa: BLE001
        return True


def main() -> int:
    if not acquire_singleton():
        return 0
    log("=== 自愈守护进程启动（每 %d 秒检查一次）===" % INTERVAL_SEC)
    heartbeat()
    time.sleep(FIRST_RUN_DELAY)
    while True:
        try:
            tick()
            heartbeat()
        except Exception as exc:  # noqa: BLE001
            log("守护轮次异常：%s: %s" % (type(exc).__name__, str(exc)[:150]))
        time.sleep(INTERVAL_SEC)


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except KeyboardInterrupt:
        raise SystemExit(0)
