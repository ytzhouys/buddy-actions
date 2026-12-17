#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""【仅在本机运行】本机签到：直接使用客户端已登录的 access token，不碰 refresh token。

为什么这样设计：
  * refresh token 是"一次一换"的，云端 Secret 里那份快照会被本机客户端刷新掉，
    于是云端每次换 access token 都是 401（这就是天天报错的根因）。
  * access token 本身有约 28 天有效期，客户端每次启动会续期。本机任务直接读它，
    只读不换，不会打掉客户端的登录态，也就不存在"互相顶掉"。
  * access token 在本机登录态文件里是 AES 信封加密的，密钥只驻留客户端进程内存，
    所以需要客户端在运行；解出来的明文只在本机 DPAPI 加密缓存，供客户端未运行时复用。

用法：
  python scripts/local_checkin.py            # 正常签到
  python scripts/local_checkin.py --no-push  # 只签到，不推送
  python scripts/local_checkin.py --check    # 只检查 token 是否可用

可选环境变量（也可写进 %USERPROFILE%\\.buddy-local.env，一行一个 KEY=VALUE）：
  FEISHU_WEBHOOK / FEISHU_SECRET / WECHAT_WEBHOOK / SERVERCHAN_KEY / PUSHPLUS_TOKEN /
  DINGTALK_WEBHOOK / DINGTALK_SECRET / WB_LOCATION_ID
"""
from __future__ import annotations

import base64
import ctypes
import json
import os
import sys
import time
from ctypes import wintypes
from datetime import datetime

HERE = os.path.dirname(os.path.abspath(__file__))
if HERE not in sys.path:
    sys.path.insert(0, HERE)

import daily  # noqa: E402
import notify  # noqa: E402
import wb_auth  # noqa: E402

BASE_DIR = os.path.join(os.environ.get("LOCALAPPDATA", os.path.expanduser("~")), "BuddyCheckin")
CACHE_FILE = os.path.join(BASE_DIR, "access_token.dpapi")
STATE_FILE = os.path.join(BASE_DIR, "state.json")
LOG_FILE = os.path.join(BASE_DIR, "local.log")
PENDING_FILE = os.path.join(BASE_DIR, "pending_alert.json")
ENV_FILE = os.path.join(os.path.expanduser("~"), ".buddy-local.env")


def log(msg: str) -> None:
    line = "[%s] %s" % (datetime.now().strftime("%Y-%m-%d %H:%M:%S"), msg)
    print(line, flush=True)
    try:
        os.makedirs(BASE_DIR, exist_ok=True)
        with open(LOG_FILE, "a", encoding="utf-8") as f:
            f.write(line + "\n")
    except Exception:  # noqa: BLE001 - 日志失败不影响签到
        pass


def load_env_file() -> None:
    """读取本机私有配置（仓库外），已存在的环境变量优先。"""
    if not os.path.isfile(ENV_FILE):
        return
    try:
        with open(ENV_FILE, "r", encoding="utf-8-sig") as f:
            for raw in f:
                line = raw.strip()
                if not line or line.startswith("#") or "=" not in line:
                    continue
                key, val = line.split("=", 1)
                key, val = key.strip(), val.strip().strip('"').strip("'")
                if key and key not in os.environ:
                    os.environ[key] = val
    except Exception as exc:  # noqa: BLE001
        log("读取本机配置失败（忽略）：%s" % type(exc).__name__)


class _DATA_BLOB(ctypes.Structure):
    _fields_ = [("cbData", wintypes.DWORD),
                ("pbData", ctypes.POINTER(ctypes.c_char))]


def dpapi_protect(data: bytes) -> str:
    buf = ctypes.create_string_buffer(data, len(data))
    blob_in = _DATA_BLOB(len(data), ctypes.cast(buf, ctypes.POINTER(ctypes.c_char)))
    blob_out = _DATA_BLOB()
    ok = ctypes.windll.crypt32.CryptProtectData(
        ctypes.byref(blob_in), None, None, None, None, 0, ctypes.byref(blob_out))
    if not ok:
        raise OSError("CryptProtectData 失败")
    try:
        chunk = ctypes.string_at(blob_out.pbData, blob_out.cbData)
    finally:
        ctypes.windll.kernel32.LocalFree(blob_out.pbData)
    return base64.b64encode(chunk).decode("ascii")


def dpapi_unprotect(b64: str) -> bytes:
    return wb_auth._dpapi_unprotect(base64.b64decode(b64))


def read_cache(verbose: bool = False):
    """返回 (access_token, 剩余天数) 或 (None, None)。失败原因写日志，不再静默。"""
    try:
        with open(CACHE_FILE, "r", encoding="utf-8") as f:
            obj = json.load(f)
        token = dpapi_unprotect(obj["at"]).decode("utf-8")
        days = daily.token_days_left(token)
        if days is None or days <= 0.5:
            if verbose:
                log("缓存里的令牌已临期（剩余 %s 天），不再使用"
                    % ("%.1f" % days if days is not None else "未知"))
            return None, days
        return token, days
    except Exception as exc:  # noqa: BLE001
        if verbose:
            log("缓存读取失败：%s: %s" % (type(exc).__name__, str(exc)[:140]))
        return None, None


def write_cache(token: str) -> None:
    try:
        os.makedirs(BASE_DIR, exist_ok=True)
        with open(CACHE_FILE, "w", encoding="utf-8") as f:
            json.dump({"at": dpapi_protect(token.encode("utf-8")),
                       "saved_at": int(time.time())}, f)
        try:
            os.chmod(CACHE_FILE, 0o600)
        except Exception:  # noqa: BLE001
            pass
    except Exception as exc:  # noqa: BLE001
        log("写入缓存失败（不影响本次签到）：%s" % type(exc).__name__)


def read_live_token():
    """从正在运行的客户端登录态解密 access token。"""
    errors = []
    for path in wb_auth._auth_candidates():
        if not os.path.isfile(path):
            continue
        try:
            with open(path, "r", encoding="utf-8") as f:
                auth = json.load(f).get("auth", {})
            raw = auth.get("accessToken")
            if raw is None:
                errors.append("%s: 缺少 accessToken" % path)
                continue
            token = wb_auth.decrypt_access_token_field(raw)
            if not token or len(token) < 100:
                errors.append("%s: accessToken 内容异常" % path)
                continue
            return token, path
        except Exception as exc:  # noqa: BLE001
            errors.append("%s: %s: %s" % (path, type(exc).__name__, str(exc)[:120]))
    raise RuntimeError("无法读取本机 access token：" + " | ".join(errors))


def get_token_with_source():
    """返回 (token, source)：source 为 "live"（读客户端）或 "cache"（本机缓存兜底）。"""
    try:
        token, _path = read_live_token()
        days = daily.token_days_left(token)
        log("已从客户端登录态读取 access token（剩余 %s）"
            % ("%.1f 天" % days if days is not None else "未知"))
        write_cache(token)
        return token, "live"
    except Exception as exc:  # noqa: BLE001
        log("读取客户端登录态失败：%s: %s" % (type(exc).__name__, str(exc)[:160]))
        cached, days = read_cache(verbose=True)
        if cached:
            log("改用本机缓存（剩余 %.1f 天），客户端可能未启动" % days)
            return cached, "cache"
        raise RuntimeError("客户端登录态读不到，缓存也不可用：%s" % str(exc)[:200])


def get_access_token():
    """优先读客户端当前登录态（最新、到期时间最长），读不到再用本机缓存。"""
    return get_token_with_source()[0]


def load_state() -> dict:
    try:
        with open(STATE_FILE, "r", encoding="utf-8") as f:
            return json.load(f) or {}
    except Exception:  # noqa: BLE001
        return {}


def save_state(state: dict) -> None:
    try:
        os.makedirs(BASE_DIR, exist_ok=True)
        with open(STATE_FILE, "w", encoding="utf-8") as f:
            json.dump(state, f, ensure_ascii=False, indent=2)
    except Exception as exc:  # noqa: BLE001
        log("写入状态文件失败（忽略）：%s" % type(exc).__name__)


def has_push_channel() -> bool:
    return any(os.environ.get(k, "").strip() for k in (
        "FEISHU_WEBHOOK", "WECHAT_WEBHOOK", "SERVERCHAN_KEY",
        "PUSHPLUS_TOKEN", "DINGTALK_WEBHOOK"))


def desktop_alert(title: str, body: str) -> None:
    """没有任何推送渠道时的本地兜底：落一个显眼的失败文件 + 尝试弹一条消息。"""
    try:
        os.makedirs(BASE_DIR, exist_ok=True)
        path = os.path.join(BASE_DIR, "FAILED.txt")
        with open(path, "w", encoding="utf-8") as f:
            f.write("[%s] %s\n%s\n" % (datetime.now().strftime("%Y-%m-%d %H:%M:%S"), title, body))
        log("已写失败标记文件：%s" % path)
    except Exception:  # noqa: BLE001
        pass
    try:
        import subprocess
        subprocess.run(["msg", "*", "/TIME:60", "%s：%s" % (title, body[:120])],
                       capture_output=True, timeout=10,
                       creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    except Exception:  # noqa: BLE001 - 无 msg 命令/无会话时忽略
        pass


def relay_to_github(title: str, md: str, ok: bool) -> bool:
    """本机不存飞书 webhook：把结果交给云端 local_relay.yml 代推飞书卡片。

    这条 workflow run 同时是「今天本机签到跑过了」的心跳，供云端看门狗巡检。
    令牌走本机 git credential（现取、不落盘），不依赖客户端登录态。
    """
    try:
        import watchdog as wd
    except Exception as exc:  # noqa: BLE001
        log("代推模块加载失败：%s" % type(exc).__name__)
        return False
    token = wd.gh_token()
    if not token:
        log("取不到 GitHub 令牌，无法代推飞书卡片")
        return False
    payload = {
        "ref": "main",
        "inputs": {
            "relay_title": title,
            "relay_md_b64": base64.b64encode(md.encode("utf-8")).decode("ascii"),
            "relay_ok": "true" if ok else "false",
        },
    }
    try:
        st = wd.api_post("/actions/workflows/local_relay.yml/dispatches", token, payload)
        log("已触发云端代推（HTTP %s）：%s" % (st, title))
        return True
    except Exception as exc:  # noqa: BLE001
        log("触发云端代推失败：%s %s" % (type(exc).__name__, str(exc)[:160]))
        return False


def notify_failure(title: str, body: str) -> None:
    """失败/预警通知：有渠道直推 → 否则云端代推 → 都不行就本机留标记。

    留标记这一步很关键：网络不通时告警自己也发不出去（12-11 08:07 就是这样，
    全线失败且用户完全不知情）。留痕后由下一次成功运行补发。
    """
    if has_push_channel():
        try:
            daily.push_failure_alert(title, body)
            return
        except Exception as exc:  # noqa: BLE001
            log("推送告警失败：%s" % type(exc).__name__)
    if relay_to_github(title, body, ok=False):
        return
    save_pending(title, body)
    desktop_alert(title, body)


def save_pending(title: str, body: str) -> None:
    """留一条待发告警：网络恢复后由下一次成功运行补发。"""
    try:
        os.makedirs(BASE_DIR, exist_ok=True)
        with open(PENDING_FILE, "w", encoding="utf-8") as f:
            json.dump({"title": title, "body": body,
                       "at": datetime.now().strftime("%Y-%m-%d %H:%M:%S")},
                      f, ensure_ascii=False, indent=2)
        log("已留待发告警（网络恢复后补发）")
    except Exception as exc:  # noqa: BLE001
        log("写待发告警失败（忽略）：%s" % type(exc).__name__)


def load_pending() -> dict | None:
    try:
        with open(PENDING_FILE, "r", encoding="utf-8") as f:
            d = json.load(f)
        return d if isinstance(d, dict) and d.get("title") else None
    except Exception:  # noqa: BLE001
        return None


def clear_pending() -> None:
    try:
        if os.path.isfile(PENDING_FILE):
            os.remove(PENDING_FILE)
    except Exception:  # noqa: BLE001
        pass


def flush_pending() -> None:
    """补发此前因网络不通而没送出的告警。"""
    pending = load_pending()
    if not pending:
        return
    log("补发此前未送达的告警：%s" % pending.get("title"))
    title = pending.get("title") or "Buddy 任务异常"
    body = pending.get("body") or ""
    try:
        if has_push_channel():
            daily.push_failure_alert(title, body)
            clear_pending()
            log("待发告警已补发")
        elif relay_to_github(title, body, ok=False):
            clear_pending()
            log("待发告警已补发")
        else:
            log("待发告警仍无法送达，继续留痕")
    except Exception as exc:  # noqa: BLE001
        log("补发告警失败：%s" % type(exc).__name__)


def notify_physical_win(wins: list[dict]) -> None:
    """抽中实物奖时即时提醒填收货地址；不代填，提交后不可修改。"""
    lines = [
        "### 🎁 抽中实物奖 · 请填写收货地址",
        "**时间**：%s" % datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        "实物奖品需自行填写收件信息，提交后不可修改。",
    ]
    for w in wins:
        name = w.get("prize_name") or "实物奖"
        url = w.get("url") or ""
        lines.append("- %s：%s" % (
            name, "[点此填写收货地址](%s)" % url if url else
            "成长中心 → 我的奖品 → 填写收货地址"))
    lines.append("")
    lines.append("通用入口：%s/profile/growth-center/rewards?tab=shipping" % daily.TRAVEL_BASE)
    body = "\n".join(lines)
    title = "🎁 成长计划中奖 · 需填收货地址"
    if has_push_channel():
        pushed, msg = daily.push_alert(title, body, template="orange")
        log("中奖提醒：%s" % msg)
        if pushed:
            return
    if relay_to_github(title, body, ok=True):
        return
    desktop_alert(title, body)


def main() -> int:
    load_env_file()
    args = set(sys.argv[1:])
    # 本机互斥：同一时刻只跑一个 Buddy 任务。签到优先级最高，最多等 3 分钟；
    # 等不到就让位给正在跑的任务（TravelClaim 拿不到锁会直接退出，等下一个触发点）。
    if "--no-lock" not in args:
        if not daily.acquire_lock(wait_sec=180):
            log("本机任务锁被占用，本次不执行（稍后由开机守护/兜底补上）")
            return 0
    try:
        return _run(args)
    finally:
        if "--no-lock" not in args:
            daily.release_lock()


def _run(args: set) -> int:
    # 开机补跑时网络常常还没就绪，先等它（最多 3 分钟），否则整条链路会一次性失败
    if "--no-wait-network" not in args:
        daily.wait_for_network()
    # --note "..."：补签时标注「定时任务未成功」，让日报能看出不是正常定时跑的
    note = ""
    for i, a in enumerate(sys.argv[1:], 1):
        if a == "--note" and i + 1 < len(sys.argv):
            note = sys.argv[i + 1]
        elif a.startswith("--note="):
            note = a.split("=", 1)[1]
    if note:
        log("备注：%s" % note)

    try:
        at, source = get_token_with_source()
    except Exception as exc:  # noqa: BLE001
        log(str(exc)[:300])
        if "--no-push" not in args:
            notify_failure(
                "Buddy 签到失败（本机）",
                "读取登录态失败：%s\n请确认 WorkBuddy 客户端已登录，或打开客户端后再跑一次。" % str(exc)[:200])
        return 1

    if "--check" in args:
        days = daily.token_days_left(at)
        log("access token 可用，剩余 %s 天" % ("%.1f" % days if days is not None else "未知"))
        return 0

    evidence = {"run_at": daily.now_cst(), "apis": {}, "summary": {}}

    # 状态跟踪：连续走"缓存兜底"的天数，用于发现客户端侧悄悄坏掉的情况
    state = load_state()
    today = datetime.now().strftime("%Y-%m-%d")
    streak = int(state.get("cache_streak", 0)) + 1 if source == "cache" else 0
    warned = state.get("warned") or {}
    state.update({"cache_streak": streak, "last_source": source,
                  "last_run": datetime.now().strftime("%Y-%m-%d %H:%M:%S")})

    days_left = daily.token_days_left(at)
    if days_left is not None and days_left <= 3 and warned.get("expiry") != today:
        notify_failure("Buddy 令牌临期（本机）",
                       "access token 仅剩 %.1f 天，客户端可能多日未启动。请打开一次 WorkBuddy 客户端让它续期。"
                       % days_left)
        warned["expiry"] = today

    if streak >= 5 and warned.get("cache_streak") != today:
        notify_failure("Buddy 签到提醒（本机）",
                       "已连续 %d 天读不到客户端登录态，一直用本机缓存。可能是客户端升级改了加密格式或进程名，需人工确认。"
                       % streak)
        warned["cache_streak"] = today

    # 令牌快照实验：客户端换过令牌就顺手验一次旧令牌是否仍有效（只调只读接口）
    try:
        import token_probe
        res = token_probe.auto_check(at)
        if res and not res.get("old_token_still_valid") and warned.get("probe") != today:
            notify_failure("Buddy 缓存兜底可能不可用",
                           "实测旧 access token 在客户端换新后已失效（HTTP %s）。缓存只到客户端下次启动，"
                           "客户端未启动的早晨需要另行兜底（例如提前开一下客户端）。" % res.get("http_status"))
            warned["probe"] = today
    except Exception as exc:  # noqa: BLE001 - 实验失败不影响签到
        log("令牌快照比对失败（忽略）：%s" % type(exc).__name__)

    state["warned"] = warned
    save_state(state)

    checkin = daily.do_checkin(at, evidence)
    log("签到：%s / %s" % (checkin.get("action"), checkin.get("msg")))

    try:
        cat = daily.do_travel(at, evidence, os.environ.get("WB_LOCATION_ID", "").strip() or None)
    except Exception as exc:  # noqa: BLE001
        cat = {"ok": False, "state": None, "actions": [], "error": str(exc)[:200]}
    log("猫猫：%s / %s" % (cat.get("state_text"), "; ".join(cat.get("actions") or [])))

    ok = bool(checkin.get("success"))

    # 成长计划（连登领奖/任务领奖/开盲盒/抽奖）：失败隔离，不影响签到结论
    growth = None
    if "--no-growth" not in args:
        try:
            import growth_center
            growth = growth_center.run(at)
            log("成长计划：%s动作，%s错误" % (len(growth["actions"]), len(growth["errors"])))
        except Exception as exc:  # noqa: BLE001
            log("成长计划执行异常（已隔离）：%s" % type(exc).__name__)
            growth = {"ok": False, "lines": [], "actions": [],
                      "errors": ["执行异常：%s" % type(exc).__name__]}

    if "--no-push" not in args:
        # 先补发此前因网络不通而没送达的告警，再发今天的日报
        flush_pending()
        if growth and growth.get("physical_wins"):
            notify_physical_win(growth["physical_wins"])
        title, common_md = daily.build_common_md(checkin, cat, ok, growth=growth, note=note)
        # 幂等：当天日报只推一次。
        # 12-17 起 DailyCheckin 改成每小时触发（:13），否则一天会推 24 张卡片。
        # 判定：今天已经推过日报，且本次只是"已签到、无需重复打卡" → 不重复推。
        # 但如果是失败后补签成功（本次是 checked_in），仍要推一张成功日报。
        push_state = load_state()
        pushed_today = (push_state.get("last_push_date") == today)
        just_checked_in = (checkin.get("action") == "checked_in")
        if pushed_today and not just_checked_in:
            log("今日日报已推送过，本次无需重复推送（签到动作：%s）" % checkin.get("action"))
        else:
            if has_push_channel():
                pushed, msg = daily.push_feishu(checkin, cat, ok, growth=growth, note=note)
                log(msg)
                try:
                    for name, res in notify.push_all(title, common_md).items():
                        log("%s推送：%s" % (name, res["msg"]))
                except Exception as exc:  # noqa: BLE001
                    log("额外渠道推送异常，已隔离：%s" % type(exc).__name__)
            else:
                # 本机不存 webhook，交给云端代推；这条 run 也是给看门狗的心跳
                if not relay_to_github(title, common_md, ok):
                    desktop_alert(title, common_md)
            push_state["last_push_date"] = today
            save_state(push_state)

    evidence["summary"] = {"overall_success": ok, "checkin": daily.redact(checkin),
                           "cat": daily.redact(cat)}
    log("=== 本次运行结束：%s ===" % ("成功" if ok else "失败"))
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
