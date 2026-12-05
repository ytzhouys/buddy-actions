#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""验证一个关键问题：客户端把 access token 换新之后，旧的 access token 还能不能用。

为什么重要：本机签到在客户端没启动时靠"令牌缓存"兜底。如果服务端在换新时立刻作废旧令牌，
缓存的实际寿命就只到"客户端下次启动"，兜底等于没有；如果旧令牌仍有效到 exp，缓存能撑满 28 天。

做法（无副作用）：留一份当前令牌快照；等客户端换过新令牌后，拿旧快照只调一次
「查询签到状态」这个只读接口，看返回 200 还是 401。签到动作一次都不会触发。

用法：
  python scripts/token_probe.py --snapshot   # 留快照（覆盖旧快照）
  python scripts/token_probe.py --test       # 用快照测一次，打印结论
  python scripts/token_probe.py --status     # 只看快照与当前令牌的差异，不调接口
"""
from __future__ import annotations

import base64
import json
import os
import sys
import time
from datetime import datetime

HERE = os.path.dirname(os.path.abspath(__file__))
if HERE not in sys.path:
    sys.path.insert(0, HERE)

import daily  # noqa: E402
import local_checkin as lc  # noqa: E402

PROBE_FILE = os.path.join(lc.BASE_DIR, "probe_token.dpapi")
RESULT_FILE = os.path.join(lc.BASE_DIR, "probe_result.json")


def take_snapshot(token: str) -> dict:
    os.makedirs(lc.BASE_DIR, exist_ok=True)
    obj = {"at": lc.dpapi_protect(token.encode("utf-8")), "saved_at": int(time.time())}
    with open(PROBE_FILE, "w", encoding="utf-8") as f:
        json.dump(obj, f)
    days = daily.token_days_left(token)
    return {"saved_at": obj["saved_at"], "days_left": days}


def load_snapshot():
    try:
        with open(PROBE_FILE, "r", encoding="utf-8") as f:
            obj = json.load(f)
        return lc.dpapi_unprotect(obj["at"]).decode("utf-8"), obj.get("saved_at")
    except Exception:  # noqa: BLE001
        return None, None


def probe(current_token: str | None = None) -> dict:
    """用快照令牌调只读的签到状态接口，返回结论。不触发签到。"""
    token, saved_at = load_snapshot()
    if not token:
        return {"ok": False, "msg": "没有快照，先运行 --snapshot"}
    st, body = daily.api_call(daily.BILLING_BASE, daily.CHECKIN_STATUS_PATH, token)
    works = st == 200 and body.get("code") == 0
    days = daily.token_days_left(token)
    rotated = bool(current_token) and current_token != token
    result = {
        "tested_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        "snapshot_saved_at": datetime.fromtimestamp(saved_at).strftime("%Y-%m-%d %H:%M:%S") if saved_at else None,
        "http_status": st,
        "api_code": body.get("code"),
        "snapshot_days_left": days,
        "client_token_changed": rotated,
        "old_token_still_valid": works,
        "conclusion": ("旧令牌在客户端换新后仍有效 → 缓存可按 exp 撑满 %s 天" % ("%.0f" % days if days else "若干")
                       if works else
                       "旧令牌已失效（HTTP %s）→ 缓存只到客户端下次启动，兜底需改用其他方式" % st),
    }
    try:
        with open(RESULT_FILE, "w", encoding="utf-8") as f:
            json.dump(result, f, ensure_ascii=False, indent=2)
    except Exception:  # noqa: BLE001
        pass
    return result


def auto_check(current_token: str) -> dict | None:
    """每日运行时自动比对：客户端换过令牌就顺手验一次（只读），结论写日志。

    验完立刻用当前令牌重建快照，这样每轮客户端换新都会自动复验一次，结论可持续观察。
    """
    token, _saved = load_snapshot()
    if not token or not current_token or token == current_token:
        return None
    res = probe(current_token)
    lc.log("令牌快照比对：%s" % res["conclusion"])
    take_snapshot(current_token)
    lc.log("已用当前令牌重建快照，下一轮客户端换新后再验")
    return res


def main() -> int:
    lc.load_env_file()
    args = set(sys.argv[1:])

    if "--snapshot" in args:
        at = lc.get_access_token()
        info = take_snapshot(at)
        lc.log("已留快照：剩余 %s 天。等客户端换过新令牌后再跑 --test。"
               % ("%.1f" % info["days_left"] if info["days_left"] is not None else "未知"))
        return 0

    if "--status" in args:
        token, saved_at = load_snapshot()
        if not token:
            lc.log("没有快照，先运行 --snapshot")
            return 1
        cur = lc.get_access_token()
        same = (cur == token)
        lc.log("快照时间：%s | 与当前令牌%s | 快照剩余 %s 天"
               % (datetime.fromtimestamp(saved_at).strftime("%Y-%m-%d %H:%M:%S") if saved_at else "?",
                  "相同（客户端还没换新）" if same else "不同（客户端已换新）",
                  "%.1f" % (daily.token_days_left(token) or -1)))
        return 0

    if "--test" in args:
        cur = lc.get_access_token()
        res = probe(cur)
        lc.log(res["conclusion"] if res.get("conclusion") else res["msg"])
        return 0 if res.get("old_token_still_valid") else 1

    lc.log("用法：--snapshot | --test | --status")
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
