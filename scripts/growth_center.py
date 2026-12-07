#!/usr/bin/env python3
# -*- coding: utf-8 -*-
r"""WorkBuddy 成长计划自动化：连登领奖 / 任务领奖 / 开盲盒 / 抽奖。

接口来自 www.workbuddy.cn/profile/growth-center 的 H5（2026-12-07 实测），
全部走 www.workbuddy.cn + 本机 access token（与签到同一份，只读登录态）。

设计要点：
  * 幂等：动作前先查状态，可领才领、够能量才开盒、有次数才抽，绝不重复消耗。
  * 失败隔离：单个动作异常不影响其它动作，也不影响主签到。
  * 不主动换 Buddy 展示（抽到的进收藏），不代填收货地址（需用户自己决定）；
    抽中实物奖会即时告警，并在每天日报里持续提醒，直到该奖项 status 变为 claimed。

用法：
  python scripts/growth_center.py              # 单独运行
  python scripts/growth_center.py --dry-run    # 只查状态，不执行动作
"""
from __future__ import annotations

import json
import os
import sys
import uuid
from datetime import datetime, timedelta, timezone

HERE = os.path.dirname(os.path.abspath(__file__))
if HERE not in sys.path:
    sys.path.insert(0, HERE)

import daily  # noqa: E402

BASE = daily.TRAVEL_BASE  # https://www.workbuddy.cn
TIERS = ("7d", "14d", "28d")
TIER_CN = {"7d": "7天", "14d": "14天", "28d": "28天"}

# 实物奖（待填收货地址）从 H5 实测：/activity/growth/lottery/rewards
# item 字段：id / prize_name / status(pending|claimed) / draw_uuid / created_at
REWARDS_PATH = "/activity/growth/lottery/rewards?page=%d&page_size=50"
# 前端填地址入口：config 里 GROWTH_CENTER_REWARDS = "/growth-center/rewards"，
# 页面基路径 "/profile"，lottery 中奖弹窗跳 "?tab=shipping&rewardId=<id>"
SHIPPING_URL = BASE + "/profile/growth-center/rewards?tab=shipping&rewardId=%s"


def log(msg: str) -> None:
    stamp = datetime.now(timezone(timedelta(hours=8))).strftime("%Y-%m-%d %H:%M:%S")
    print("[%s] %s" % (stamp, msg), flush=True)


def get(token: str, path: str) -> dict:
    st, body = daily.api_call(BASE, path, token, method="GET")
    if st != 200 or body.get("code") != 0:
        raise RuntimeError("GET %s -> HTTP %s code=%s msg=%s"
                           % (path, st, body.get("code"), body.get("msg")))
    return body.get("data") or {}


def post(token: str, path: str, payload: dict | None = None) -> dict:
    st, body = daily.api_call(BASE, path, token, method="POST", payload=payload or {})
    if st != 200 or body.get("code") != 0:
        raise RuntimeError("POST %s -> HTTP %s code=%s msg=%s"
                           % (path, st, body.get("code"), body.get("msg")))
    return body.get("data") or {}


def is_physical(data: dict) -> bool:
    """识别实物奖：抽奖返回与奖品列表的字段名不完全一致，做兼容。"""
    if str(data.get("prize_type") or "").lower() in ("physical", "goods", "merchandise"):
        return True
    if data.get("is_physical") is True or data.get("physical") is True:
        return True
    name = str(data.get("prize_name") or data.get("reward_name") or "")
    return any(k in name for k in ("实物", "冰箱贴", "胸针", "杯子", "周边"))


def pending_physical(token: str) -> list[dict]:
    """只读查询尚未填写收货地址的实物奖（status != claimed）。"""
    out: list[dict] = []
    for page in range(1, 4):  # 最多 150 条，足够覆盖活动期
        data = get(token, REWARDS_PATH % page)
        items = data.get("items") or []
        for item in items:
            status = str(item.get("status") or "").lower()
            if status == "claimed":
                continue
            rid = item.get("id") or item.get("reward_id")
            out.append({
                "reward_id": rid,
                "prize_name": item.get("prize_name") or "实物奖",
                "status": status or "pending",
                "url": SHIPPING_URL % rid if rid else "",
                "created_at": item.get("created_at"),
            })
        if len(items) < int(data.get("page_size") or 50):
            break
    return out


def format_pending(win: dict) -> str:
    """日报里的一行提醒；带 rewardId 时给直达填写链接。"""
    name = win.get("prize_name") or "实物奖"
    url = win.get("url") or ""
    if url:
        return "🚨 实物奖待填收货地址：%s → %s" % (name, url)
    return "🚨 实物奖待填收货地址：%s（成长中心 → 我的奖品）" % name


def run(token: str, dry_run: bool = False) -> dict:
    """执行全部成长计划动作。返回 {ok, lines, actions, errors}。"""
    lines: list[str] = []
    actions: list[str] = []
    errors: list[str] = []
    physical_wins: list[dict] = []   # 本次新中的实物奖，用于即时告警
    pending: list[dict] = []         # 历史上所有未填地址的实物奖，用于持续提醒

    def safe(name: str, fn):
        try:
            return fn()
        except Exception as exc:  # noqa: BLE001 - 单动作失败隔离
            msg = "%s：%s" % (name, str(exc)[:160])
            errors.append(msg)
            log("⚠️ " + msg)
            return None

    # ---- 1) 连登档位领奖（7/14/28 天）
    def do_redeem():
        streak = get(token, "/activity/growth/streak")
        rs = (streak.get("redemption_status") or {})
        claimed_any = False
        for tier in TIERS:
            status = rs.get("tier_%s_status" % tier)
            if status != "available":
                continue
            if dry_run:
                actions.append("[dry-run] 可领连登%s档" % TIER_CN[tier])
                continue
            data = post(token, "/activity/growth/redeem", {
                "tier": tier,
                "client_token": "redeem-%s-%s" % (tier, uuid.uuid4()),
            })
            bits = []
            if data.get("energy_granted"):
                bits.append("能量+%s" % data["energy_granted"])
            if data.get("cards_granted"):
                bits.append("补签卡+%s" % data["cards_granted"])
            if data.get("chances_granted"):
                bits.append("抽奖+%s" % data["chances_granted"])
            if data.get("credit_granted"):
                bits.append("积分+%s" % data["credit_granted"])
            act = "连登%s档已领（%s）" % (TIER_CN[tier], "、".join(bits) or "无奖励明细")
            actions.append(act)
            log(act)
            claimed_any = True
        if not claimed_any and not dry_run:
            lines.append("连登奖励：本期无可领档位")
        return claimed_any

    safe("查询/领取连登奖励", do_redeem)

    # ---- 2) 任务奖励（accept_status 为可领取时才领）
    def do_tasks():
        data = get(token, "/v2/activity/growth/tasks")
        tasks = data.get("tasks") or []
        # accept_status=accepted 且 progress 完成 才可能是可领；后端 will validate
        candidates = [t for t in tasks
                      if t.get("accept_status") in ("accepted", "claimable")
                      and (t.get("progress") or {}).get("current", 0) >= (t.get("progress") or {}).get("target", 1)]
        if not candidates:
            lines.append("任务奖励：无已完成任务可领")
            return
        for t in candidates:
            code = t.get("task_code")
            if dry_run:
                actions.append("[dry-run] 可领任务 %s" % code)
                continue
            try:
                post(token, "/activity/growth/tasks/%s/claim" % code)
                act = "任务奖励已领：%s（能量+%s）" % (t.get("title") or code, t.get("reward_energy") or 0)
                actions.append(act)
                log(act)
            except Exception as exc:  # noqa: BLE001
                errors.append("领任务 %s：%s" % (code, str(exc)[:120]))

    safe("查询/领取任务奖励", do_tasks)

    # ---- 3) 开盲盒（能量够才开，最多 5 次，保守起见每天最多开 1 次）
    def do_open_box():
        quota = get(token, "/activity/growth/buddy/quota")
        affordable = int(quota.get("affordable") or 0)
        if affordable <= 0:
            lines.append("盲盒：能量不足（%s/%s）" % (quota.get("balance"), quota.get("cost_per_open")))
            return
        if dry_run:
            actions.append("[dry-run] 可开盲盒 %s 次" % affordable)
            return
        data = post(token, "/activity/growth/buddy/open", {"count": 1})
        results = data.get("results") or []
        names = [((r.get("template") or {}).get("name") or "?") for r in results]
        act = "开盲盒：抽到 %s" % "、".join(names)
        actions.append(act)
        log(act)

    safe("开盲盒", do_open_box)

    # ---- 4) 抽奖（有次数才抽）
    def do_draw():
        chances = get(token, "/activity/growth/lottery/chances")
        bal = int(chances.get("balance") or 0)
        if bal <= 0:
            lines.append("抽奖：无次数")
            return
        if dry_run:
            actions.append("[dry-run] 可抽奖 %s 次" % bal)
            return
        data = post(token, "/activity/growth/lottery/draw", {
            "client_token": "draw-%s" % uuid.uuid4(),
        })
        # 返回结构随活动变化，尽量提取可读信息
        prize = data.get("prize_name") or data.get("name") or data.get("reward_name")
        act = "抽奖：已抽%s" % ("，获得 %s" % prize if prize else "（结果见成长中心）")
        if is_physical(data):
            rid = data.get("reward_id") or data.get("id") or data.get("rewardId")
            win = {
                "reward_id": rid,
                "prize_name": prize or "实物奖",
                "url": SHIPPING_URL % rid if rid else "",
                "created_at": daily.now_cst(),
            }
            physical_wins.append(win)
            act += " 🎁 实物奖！需尽快填写收货地址"
            log("🚨 抽奖中实物奖：%s，请填收货地址" % win["prize_name"])
        actions.append(act)
        log(act)

    safe("抽奖", do_draw)

    # ---- 5) 待填收货地址的实物奖（含历史遗漏，填完后自动消失）
    def do_pending_prizes():
        nonlocal pending
        pending = pending_physical(token)
        for win in pending:
            line = format_pending(win)
            lines.append(line)
            log("🚨 " + line)
        return pending

    safe("查询待填收货地址实物奖", do_pending_prizes)

    # ---- 收尾：刷新最终状态写入 lines
    def final_state():
        energy = get(token, "/activity/growth/energy")
        streak = get(token, "/activity/growth/streak")
        lines.insert(0, "能量余额：%s　连登：%s天" % (
            energy.get("balance"), (streak.get("streak") or {}).get("days")))
    safe("查询最终状态", final_state)

    ok = not errors
    return {"ok": ok, "lines": lines, "actions": actions, "errors": errors,
            "physical_wins": physical_wins, "pending": pending}


def main() -> int:
    dry = "--dry-run" in sys.argv
    try:
        import local_checkin
        token, _ = local_checkin.get_token_with_source()
    except Exception as exc:  # noqa: BLE001
        log("取本机 token 失败：%s" % str(exc)[:200])
        return 1

    log("=== 成长计划自动化%s ===" % ("（dry-run）" if dry else ""))
    res = run(token, dry_run=dry)
    for line in res["lines"]:
        log("  " + line)
    for act in res["actions"]:
        log("  ✓ " + act)
    if res["physical_wins"] and not dry:
        try:
            import local_checkin
            local_checkin.notify_physical_win(res["physical_wins"])
        except Exception as exc:  # noqa: BLE001 - 提醒失败不影响主流程
            log("中奖提醒推送异常（已隔离）：%s" % type(exc).__name__)
    log("=== 完成：%s动作，%s错误 ===" % (len(res["actions"]), len(res["errors"])))
    return 0 if res["ok"] else 1


if __name__ == "__main__":
    sys.exit(main())
