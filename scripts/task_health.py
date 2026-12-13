#!/usr/bin/env python3
# -*- coding: utf-8 -*-
r"""本机计划任务健康检查：任务退出码非 0 / 当天没跑 → 推飞书告警，必要时自动补签。

解决的具体盲区
--------------
12-07 那次故障里，计划任务参数多了一个反引号，Python 收到 ``"C:\...py"``（带反引号）
根本找不到脚本，直接 exit 2。这时候 local_checkin.py 压根没启动，它内部的
notify_failure() 一句都执行不到；日报又是补签后发出的，一切都"看上去正常"。
所以必须有一个**独立于签到脚本**的检查者，去读 Windows 任务计划自己的执行结果。

判定口径（Get-ScheduledTaskInfo.LastTaskResult）
  * 0                      → 正常
  * 267011 (0x41303)       → 从未运行
  * 267009/267010 (0x41301)→ 正在运行，跳过
  * 其他                   → 异常，带退出码告警
  另外：LastRunTime 不是今天，也算「今天没跑」。

两层接入（都不改任务参数，避免再踩参数坑）
  1) 开机守护 ensure_tasks.py 收尾时调用 check(compensate=False)：
     补签已经由它自己做过，这里只负责把任务层的失败说出来。
  2) 10:30 兜底任务 watchdog.py --ensure-watchdog 开头调用 check(compensate=True)：
     机器整天不重启、06:30 失败又没人补的情况下，这里补签并把结果推飞书。

幂等：同一天同一种异常只推一次（状态存 %LOCALAPPDATA%\BuddyCheckin\task_health.json）。

单独运行：
  python scripts/task_health.py           # 检查 + 异常时告警/补签
  python scripts/task_health.py --check    # 只看状态，不推送不改动
  python scripts/task_health.py --no-compensate
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
from datetime import datetime

HERE = os.path.dirname(os.path.abspath(__file__))
if HERE not in sys.path:
    sys.path.insert(0, HERE)

import daily  # noqa: E402

WORKDIR = os.path.dirname(HERE)
CHECKIN_PY = os.path.join(HERE, "local_checkin.py")

LOCALAPPDATA = os.environ.get("LOCALAPPDATA", os.path.expanduser("~\\AppData\\Local"))
BASE_DIR = os.path.join(LOCALAPPDATA, "BuddyCheckin")
STATE_FILE = os.path.join(BASE_DIR, "task_health.json")
CHECKIN_LOG = os.path.join(BASE_DIR, "local.log")
HEALTH_LOG = os.path.join(BASE_DIR, "task_health.log")

TASK_NAME = "BuddyDailyCheckin"
TASK_PATH = "\\BuddyAuto\\"

# 要盯住的三个本机任务：名字、中文名、是否按「今天没跑」判定异常
# DailyCheckin 是核心，not_run 要当真；另两个主要看退出码（failed 即异常），
# 否则「重建后从未运行」这种假象会天天误报。
TASKS = [
    ("BuddyDailyCheckin", "每日签到", True),
    ("BuddyWatchdogLocalFallback", "10:30 兜底", False),
    ("BuddyTravelClaim", "每小时收取", False),
]

NEVER_RUN = 267011
RUNNING_CODES = (267009, 267010)

# 这一小时之前不把「今天没跑」当异常（06:30 的任务可能还没到/刚在跑）
EARLIEST_ALERT_HOUR = 8

# 退出码 → 人话（只列常见的，其余原样显示）
CODE_TEXT = {
    1: "脚本自身返回失败（签到没成功，详见 local.log）",
    2: "找不到文件/路径参数有误（历史上是任务参数里多了反引号）",
    267011: "任务从未运行过",
    2147942402: "系统找不到指定的文件（python.exe 或脚本被移动/删除）",
    2147942403: "系统找不到指定的路径",
    2147943712: "任务被终止（超过执行时限）",
}


def log(msg: str) -> None:
    line = "[%s] %s" % (datetime.now().strftime("%Y-%m-%d %H:%M:%S"), msg)
    print(line, flush=True)
    try:
        os.makedirs(BASE_DIR, exist_ok=True)
        with open(HEALTH_LOG, "a", encoding="utf-8") as f:
            f.write(line + "\n")
    except Exception:  # noqa: BLE001
        pass


def powershell_path() -> str:
    p = os.path.join(os.environ.get("WINDIR", r"C:\Windows"),
                     "System32", "WindowsPowerShell", "v1.0", "powershell.exe")
    return p if os.path.isfile(p) else "powershell"


def _decode(raw: bytes) -> str:
    if not raw:
        return ""
    try:
        return raw.decode("utf-8")
    except UnicodeDecodeError:
        return raw.decode("gbk", "replace")


def task_info_batch(names) -> dict:
    """一次 PowerShell 调用查多个任务的状态。

    12-13 实测：清理Pro 会连进程一起杀（守护进程和它的子进程都被清掉，退出码 5
    = ACCESS_DENIED）。短时间内大量拉起 PowerShell / Python 子进程容易撞上它的
    清理窗口，所以这里把三个任务合并成一次调用，降低进程拉起频率。
    返回 {任务名: info dict}；查不到的键不在返回里。
    """
    if os.name != "nt":
        return {}
    parts = []
    for n in names:
        parts.append(
            "$i=Get-ScheduledTaskInfo -TaskName '%s' -TaskPath '%s';"
            "Write-Output ('%s|' + $i.LastRunTime.ToString('yyyy-MM-dd HH:mm:ss') + "
            "'|' + $i.LastTaskResult + '|' + $i.NextRunTime.ToString('yyyy-MM-dd HH:mm:ss'));"
            % (n, TASK_PATH, n))
    script = "$ErrorActionPreference='SilentlyContinue';" + "".join(parts)
    try:
        r = subprocess.run(
            [powershell_path(), "-NoProfile", "-ExecutionPolicy", "Bypass",
             "-WindowStyle", "Hidden", "-Command", script],
            capture_output=True, timeout=90)
        out = _decode(r.stdout)
    except Exception as exc:  # noqa: BLE001
        log("批量读取任务状态失败：%s: %s" % (type(exc).__name__, str(exc)[:120]))
        return {}
    res = {}
    for line in out.splitlines():
        seg = line.strip().split("|")
        if len(seg) == 4:
            try:
                res[seg[0]] = {"last_run": seg[1], "result": int(seg[2] or 0),
                               "next_run": seg[3], "missed": 0}
            except ValueError:
                continue
    return res


def task_info(name: str = TASK_NAME) -> dict | None:
    """读任务计划自己的执行结果；读不到返回 None（不抛异常）。"""
    script = (
        "$ErrorActionPreference='Stop';"
        "$i=Get-ScheduledTaskInfo -TaskName '" + name + "' -TaskPath '" + TASK_PATH + "';"
        "Write-Output (('{0}|{1}|{2}|{3}') -f "
        "$i.LastRunTime.ToString('yyyy-MM-dd HH:mm:ss'),"
        "$i.LastTaskResult,"
        "$i.NextRunTime.ToString('yyyy-MM-dd HH:mm:ss'),"
        "$i.NumberOfMissedRuns)"
    )
    try:
        r = subprocess.run(
            [powershell_path(), "-NoProfile", "-ExecutionPolicy", "Bypass",
             "-WindowStyle", "Hidden", "-Command", script],
            capture_output=True, timeout=60,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        out = _decode(r.stdout).strip()
        if r.returncode != 0 and not out:
            log("读取任务状态失败(%s)：%s" % (r.returncode, _decode(r.stderr)[:200]))
            return None
        for line in out.splitlines():
            parts = line.strip().split("|")
            if len(parts) == 4:
                return {
                    "last_run": parts[0].strip(),
                    "result": int(parts[1].strip() or 0),
                    "next_run": parts[2].strip(),
                    "missed": int(parts[3].strip() or 0),
                }
        log("任务状态输出无法解析：%s" % out[:200])
        return None
    except Exception as exc:  # noqa: BLE001
        log("读取任务状态异常：%s: %s" % (type(exc).__name__, str(exc)[:150]))
        return None


def signed_today() -> bool:
    """今天 local.log 里有没有签到结论（与 ensure_tasks.signed_today 同口径）。"""
    today = datetime.now().strftime("%Y-%m-%d")
    try:
        if not os.path.isfile(CHECKIN_LOG):
            return False
        with open(CHECKIN_LOG, "r", encoding="utf-8", errors="replace") as f:
            for line in f:
                if not line.startswith("[%s " % today):
                    continue
                if "签到：" in line and ("checked_in" in line or "skipped" in line):
                    return True
        return False
    except Exception as exc:  # noqa: BLE001
        log("读取签到日志失败：%s" % type(exc).__name__)
        return False


def evaluate(info: dict | None, now: datetime) -> dict:
    """返回 {status, code, detail}；status ∈ ok/running/not_run/failed/unknown。"""
    if not info:
        return {"status": "unknown", "code": None, "detail": "读不到任务执行结果"}
    code = info["result"]
    if code in RUNNING_CODES:
        return {"status": "running", "code": code, "detail": "任务正在运行"}
    last_day = (info.get("last_run") or "")[:10]
    today = now.strftime("%Y-%m-%d")
    if code == NEVER_RUN or not last_day.startswith("20"):
        return {"status": "not_run", "code": code, "detail": "任务从未运行过"}
    if last_day != today:
        return {"status": "not_run", "code": code,
                "detail": "今天没有运行记录（上次运行：%s）" % info.get("last_run")}
    if code == 0:
        return {"status": "ok", "code": 0, "detail": "退出码 0（%s）" % info.get("last_run")}
    return {"status": "failed", "code": code,
            "detail": "退出码 %s：%s" % (code, CODE_TEXT.get(code, "未收录的退出码"))}


def _load_state() -> dict:
    try:
        with open(STATE_FILE, "r", encoding="utf-8") as f:
            data = json.load(f)
        return data if isinstance(data, dict) else {}
    except Exception:  # noqa: BLE001
        return {}


def _save_state(state: dict) -> None:
    try:
        os.makedirs(BASE_DIR, exist_ok=True)
        # 只留最近 7 天，避免文件无限增长
        keys = sorted(state)[-7:]
        with open(STATE_FILE, "w", encoding="utf-8") as f:
            json.dump({k: state[k] for k in keys}, f, ensure_ascii=False, indent=2)
    except Exception as exc:  # noqa: BLE001
        log("写健康状态失败（忽略）：%s" % type(exc).__name__)


def _compensate() -> tuple[bool, str]:
    """补跑签到（带备注让日报显示出来）。返回 (是否成功, 说明)。

    子进程固定加 --no-lock：调用方（开机守护 / 10:30 兜底 / 本脚本自己）已经持有
    本机互斥锁，子进程再抢会互等成死锁。
    """
    note = "今日 06:30 定时任务异常，本卡片由兜底任务补签（见 task_health.log）"
    try:
        r = subprocess.run([sys.executable, CHECKIN_PY, "--note", note, "--no-lock"],
                           cwd=WORKDIR, capture_output=True, timeout=600, env=daily.child_env(),
                           creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        out = _decode(r.stdout or b"").strip().splitlines()[-6:]
        for line in out:
            log("  " + line.strip())
        if r.returncode == 0:
            return True, "已自动补签成功"
        return False, "自动补签未成功（退出码 %s）" % r.returncode
    except Exception as exc:  # noqa: BLE001
        return False, "自动补签异常：%s" % type(exc).__name__


def check(notify: bool = True, compensate: bool = True, dry_run: bool = False,
          info: dict | None = None) -> dict:
    """检查三个本机任务的执行结果；异常时告警，签到没跑起来时顺手补签。

    info 可由调用方传入「重建任务之前」的快照：重建会把 LastTaskResult 清零，
    只有先读到原值，才拿得到当天真实的退出码。

    判定原则（避免误报是第一位）：
      * failed（今天跑过且退出码非 0）= 真异常，一律告警，不管签到是否已补上；
      * not_run（从未运行/今天没跑）只有「每日签到」才当真，且要求今天确实没签到、
        且已过 08:00；任务刚被重建时 LastTaskResult 会被清零，那种假象不告警；
      * running / unknown 不作为异常。
    """
    now = datetime.now()
    infos = {}
    for name, _cn, _w in TASKS:
        infos[name] = task_info(name)
    if info is not None:
        infos[TASK_NAME] = info  # 调用方给的「重建前」快照优先

    signed = signed_today()
    main_ev = evaluate(infos.get(TASK_NAME), now)
    problems: list[str] = []
    task_lines: list[str] = []

    for name, cn, watch_not_run in TASKS:
        ev = evaluate(infos.get(name), now)
        log("%s：%s（%s）" % (cn, ev["status"], ev["detail"]))
        task_lines.append("- %s：%s" % (cn, ev["detail"]))
        if ev["status"] == "failed":
            problems.append("%s %s" % (cn, ev["detail"]))
        elif ev["status"] == "not_run" and watch_not_run and not signed \
                and now.hour >= EARLIEST_ALERT_HOUR:
            problems.append("%s 今天没有运行记录" % cn)
        elif ev["status"] == "unknown":
            task_lines.append("  （读不到该任务的执行结果）")

    # 每日签到今天没成功（脚本没跑起来）→ 补跑一次
    comp_msg = ""
    if main_ev["status"] in ("failed", "not_run"):
        if signed:
            comp_msg = "今日签到已有记录（应已由开机守护补签）"
        elif now.hour < EARLIEST_ALERT_HOUR:
            comp_msg = "尚未到判定时间"
        elif dry_run or not compensate:
            comp_msg = "今日尚无签到记录，未自动补签"
        else:
            ok, msg = _compensate()
            comp_msg = msg
            signed = signed_today() if ok else False
            log("补签：%s" % msg)
    else:
        comp_msg = "今日签到正常"

    result = {**main_ev, "alerted": False, "compensated": signed,
              "comp_msg": comp_msg, "problems": problems, "task_lines": task_lines}
    if not problems:
        result["ok"] = True
        if dry_run or not notify:
            return result
        return result

    result["ok"] = False
    if dry_run or not notify:
        return result

    # 同一天同一组异常只推一次
    today = now.strftime("%Y-%m-%d")
    sig = "%s|%s" % (";".join(sorted(problems)), "signed" if signed else "unsigned")
    state = _load_state()
    if state.get(today) == sig:
        log("今日已就同一状态告警过，跳过重复推送")
        return result

    lines = [
        "### ⚠️ 本机计划任务异常",
        "**时间**：%s" % now.strftime("%Y-%m-%d %H:%M"),
        "**任务目录**：`%s`" % TASK_PATH,
        "",
        "**各任务执行结果**：",
    ] + task_lines + [
        "",
        "**今日签到**：%s" % comp_msg,
    ]
    if not signed:
        lines.append("**注意**：今天还没有签到记录，请打开 WorkBuddy 客户端后手动运行 "
                     "`python scripts/ensure_tasks.py`，或直接跑 `python scripts/local_checkin.py`。")
    lines.append("")
    lines.append("日志：`%LOCALAPPDATA%\\BuddyCheckin\\` 下的 "
                 "`task_health.log`、`watchdog.log`、`travel_claim.log`、`guard.log`、`local.log`")
    if any("退出码 2" in p for p in problems):
        lines.append("退出码 2 通常意味着任务参数里混进了多余字符，跑一次 `scripts/ensure_tasks.py` 可自动重建。")

    body = "\n".join(lines)
    title = "⚠️ 本机计划任务异常（%s）" % ("已补签" if signed else "未签到")
    try:
        import local_checkin as lc
        lc.notify_failure(title, body)
        log("异常告警已发出：%s" % title)
        result["alerted"] = True
        state[today] = sig
        _save_state(state)
    except Exception as exc:  # noqa: BLE001
        log("告警发送失败：%s: %s" % (type(exc).__name__, str(exc)[:150]))
    return result


def main() -> int:
    args = set(sys.argv[1:])
    # 顶层入口持锁：避免与签到/收取任务并发读写同一份登录态缓存
    if "--no-lock" not in args:
        if not daily.acquire_lock(wait_sec=120):
            log("本机任务锁被占用，本次跳过")
            return 0
    try:
        return _main(args)
    finally:
        if "--no-lock" not in args:
            daily.release_lock()


def _main(args: set) -> int:
    if "--check" in args:
        check(notify=False, compensate=False, dry_run=True)
        return 0
    res = check(notify="--no-notify" not in args,
                compensate="--no-compensate" not in args)
    # 退出码供任务计划记录：异常且没补上 → 非 0，便于任务历史里也能看出
    if not res.get("problems"):
        return 0
    return 0 if res.get("compensated") else 1


if __name__ == "__main__":
    raise SystemExit(main())
