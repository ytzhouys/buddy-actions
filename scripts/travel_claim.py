#!/usr/bin/env python3
# -*- coding: utf-8 -*-
r"""猫猫旅行归来自动收取积分（对应成长计划里的「领取礼物」按钮）。

为什么需要它
------------
`daily.do_travel()` 只在每日签到那一刻跑一次：先领「上次归来」的积分，再派新一趟。
但猫出门 1～4 小时，回来时往往已经是上午 10 点以后，签到脚本当天不会再运行，
于是「领取礼物」按钮会一直亮到次日签到（或用户手动点）。12-07 误把它当成连登档位
奖励处理，所以 12-08 按钮照旧亮着。

本脚本只做一件事：读 travel/status，state == arrived 才 POST travel/claim。
幂等、无动作时静默、不派猫、不改展示 Buddy、不碰任何其它奖励。

由 \BuddyAuto\BuddyTravelClaim 每天 07:00–23:00 每小时调用；开机守护与 10:30 兜底
也会顺带跑一次。领取记录写到 travel_rewards.json，供日报显示「今日已自动收取 +N」。

用法：
  python scripts/travel_claim.py            # 检查并领取
  python scripts/travel_claim.py --check     # 只看状态，不领取
  python scripts/travel_claim.py --no-notify # 失败时不推飞书
"""
from __future__ import annotations

import json
import os
import sys
from datetime import datetime

HERE = os.path.dirname(os.path.abspath(__file__))
if HERE not in sys.path:
    sys.path.insert(0, HERE)

import daily  # noqa: E402
import local_checkin  # noqa: E402

BASE = daily.TRAVEL_BASE
STATUS_PATH = daily.TRAVEL_STATUS_PATH
CLAIM_PATH = daily.TRAVEL_CLAIM_PATH

LOCALAPPDATA = os.environ.get("LOCALAPPDATA", os.path.expanduser("~\\AppData\\Local"))
BASE_DIR = os.path.join(LOCALAPPDATA, "BuddyCheckin")
STATE_FILE = os.path.join(BASE_DIR, "travel_rewards.json")
LOG_FILE = os.path.join(BASE_DIR, "travel_claim.log")


def log(msg: str) -> None:
    line = "[%s] %s" % (datetime.now().strftime("%Y-%m-%d %H:%M:%S"), msg)
    print(line, flush=True)
    try:
        os.makedirs(BASE_DIR, exist_ok=True)
        with open(LOG_FILE, "a", encoding="utf-8") as f:
            f.write(line + "\n")
    except Exception:  # noqa: BLE001
        pass


def load_state() -> dict:
    try:
        with open(STATE_FILE, "r", encoding="utf-8") as f:
            d = json.load(f)
        return d if isinstance(d, dict) else {}
    except Exception:  # noqa: BLE001
        return {}


def save_state(state: dict) -> None:
    try:
        os.makedirs(BASE_DIR, exist_ok=True)
        # 只留最近 7 天
        days = sorted(k for k in state if k.startswith("20"))
        for k in days[:-7]:
            state.pop(k, None)
        with open(STATE_FILE, "w", encoding="utf-8") as f:
            json.dump(state, f, ensure_ascii=False, indent=2)
    except Exception as exc:  # noqa: BLE001
        log("写领取记录失败（不影响领取）：%s" % type(exc).__name__)


def record_claim(credit: int, record_id) -> None:
    today = datetime.now().strftime("%Y-%m-%d")
    state = load_state()
    day = state.get(today) or {"total": 0, "claims": []}
    ids = [c.get("record_id") for c in day.get("claims", [])]
    if record_id in ids:
        return  # 同一趟不重复累加
    day["total"] = int(day.get("total") or 0) + int(credit or 0)
    day.setdefault("claims", []).append({
        "at": datetime.now().strftime("%H:%M:%S"),
        "credit": credit,
        "record_id": record_id,
    })
    state[today] = day
    save_state(state)


def today_total() -> int:
    """供日报调用：今天由本脚本自动收取的旅行积分合计。"""
    try:
        return int((load_state().get(datetime.now().strftime("%Y-%m-%d")) or {}).get("total") or 0)
    except Exception:  # noqa: BLE001
        return 0


def notify_once(title: str, body: str) -> None:
    """同一天只推一次失败告警，避免每小时任务刷屏。"""
    today = datetime.now().strftime("%Y-%m-%d")
    state = load_state()
    if state.get("_alerted") == today:
        log("今天已推过失败告警，跳过")
        return
    try:
        local_checkin.notify_failure(title, body)
        state["_alerted"] = today
        save_state(state)
    except Exception as exc:  # noqa: BLE001
        log("失败告警推送异常：%s" % type(exc).__name__)


def run(dry_run: bool = False, notify: bool = True, lock: bool = True) -> dict:
    today = datetime.now().strftime("%Y-%m-%d")
    # 互斥：拿不到锁就让位（每小时的下一个触发点会接手），不跟签到抢同一份登录态
    if lock and not daily.acquire_lock(wait_sec=30):
        log("本机任务锁被占用，本次跳过（下一个触发点再来）")
        return {"ok": True, "claimed": 0, "state": None, "skipped": True}
    try:
        return _run(dry_run=dry_run, notify=notify)
    finally:
        if lock:
            daily.release_lock()


def _run(dry_run: bool = False, notify: bool = True) -> dict:
    today = datetime.now().strftime("%Y-%m-%d")
    # 开机补跑时先等网络就绪，否则一次 DNS 失败就白跑
    daily.wait_for_network()
    try:
        at, _ = local_checkin.get_token_with_source()
    except Exception as exc:  # noqa: BLE001
        log("读取本机登录态失败：%s" % str(exc)[:180])
        if notify and not dry_run:
            notify_once("猫猫旅行积分领取失败", "读取 WorkBuddy 登录态失败：%s" % str(exc)[:180])
        return {"ok": False, "claimed": 0, "state": None}

    try:
        st, body = daily.api_call(BASE, STATUS_PATH, at, method="GET")
        if st != 200 or body.get("code") != 0:
            raise RuntimeError("status HTTP %s code=%s" % (st, body.get("code")))
        status = body.get("data") or {}
    except Exception as exc:  # noqa: BLE001
        log("查询旅行状态失败：%s" % str(exc)[:180])
        if notify and not dry_run:
            notify_once("猫猫旅行积分领取失败", "查询旅行状态失败：%s" % str(exc)[:180])
        return {"ok": False, "claimed": 0, "state": None}

    state = status.get("state")
    credit = status.get("reward_credit") or 0
    log("旅行状态：%s（本趟奖励 +%s，地点 %s）" % (
        state, credit, (status.get("location") or {}).get("name") or "-"))

    if state != "arrived":
        return {"ok": True, "claimed": 0, "state": state}

    if dry_run:
        log("[dry-run] 可领取 +%s 积分（record %s），未执行" % (credit, status.get("record_id")))
        return {"ok": True, "claimed": 0, "state": "arrived"}

    try:
        st, body = daily.api_call(BASE, CLAIM_PATH, at, method="POST", payload={})
        if st != 200 or body.get("code") != 0:
            raise RuntimeError("claim HTTP %s code=%s msg=%s"
                               % (st, body.get("code"), body.get("msg")))
        data = body.get("data") or {}
        got = data.get("reward_credit") or credit
        log("[OK] 已领取归来积分 +%s（record %s）" % (got, status.get("record_id")))
        record_claim(got, status.get("record_id"))
        return {"ok": True, "claimed": int(got or 0), "state": data.get("state") or "idle"}
    except Exception as exc:  # noqa: BLE001
        log("领取失败：%s" % str(exc)[:180])
        if notify:
            notify_once("猫猫旅行积分领取失败",
                        "猫已归来但自动领取失败：%s\n可到成长计划手动点「领取礼物」。"
                        % str(exc)[:180])
        return {"ok": False, "claimed": 0, "state": "arrived"}


def main() -> int:
    args = set(sys.argv[1:])
    res = run(dry_run="--check" in args, notify="--no-notify" not in args)
    return 0 if res["ok"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
