#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""签到看门狗：检查两个每日签到任务当天是否成功，并检查凭证有效期，异常时推飞书告警。

两种运行模式：
  1) 默认（云端 GitHub Actions）：检查 daily.yml / ima.yml 当天成功 run + 凭证天数，
     异常推飞书，正常静默。需要 GITHUB_TOKEN(自动) / WB_REFRESH_TOKEN / IMA_CREDENTIALS /
     FEISHU_WEBHOOK / FEISHU_SECRET。
  2) --ensure-watchdog（本机 Windows 任务计划兜底）：检查 watchdog.yml 今天有没有跑过，
     没跑就手动触发它一次。只需要本机 git credential 里的 GitHub 令牌，不碰任何凭证与飞书。

设计要点：与签到任务解耦——签到任务失败或漏跑，本脚本照样能发现并告警。
"""
from __future__ import annotations

import argparse
import base64
import hashlib
import hmac
import json
import os
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timedelta, timezone

CST = timezone(timedelta(hours=8))
REPO = os.environ.get("GITHUB_REPOSITORY", "ytzhouys/buddy-actions")
API = "https://api.github.com/repos/" + REPO
UA = {"User-Agent": "buddy-watchdog", "Accept": "application/vnd.github+json"}

# 本机签到模式：云端看不到本机任务，也不该再拿已失效的共用 Secret 反复告警
LOCAL_CHECKIN = os.environ.get("LOCAL_CHECKIN_MODE", "").strip().lower() in ("1", "true", "yes")

TASKS = [("ima.yml", "ima 算力签到")]
if LOCAL_CHECKIN:
    # 本机签到完成后会触发 local_relay.yml 代推飞书卡片；这条 run 同时是「今天签到跑过了」的心跳。
    # 看门狗 10:00 查不到当天成功 run，就说明本机签到漏跑或失败，主动推告警。
    TASKS.insert(0, ("local_relay.yml", "Buddy 本机签到"))
else:
    TASKS.insert(0, ("daily.yml", "Buddy 签到+派猫"))


def now_cst() -> datetime:
    return datetime.now(CST)


def log(msg: str) -> None:
    line = "[%s] %s" % (now_cst().strftime("%Y-%m-%d %H:%M:%S"), msg)
    print(line, flush=True)
    # 本机落盘：任务被终止时 stdout 直接丢失，事后无从定位。只在本机写，云端 runner 不写。
    if os.name == "nt":
        try:
            base = os.path.join(
                os.environ.get("LOCALAPPDATA", os.path.expanduser("~\\AppData\\Local")),
                "BuddyCheckin")
            os.makedirs(base, exist_ok=True)
            with open(os.path.join(base, "watchdog.log"), "a", encoding="utf-8") as f:
                f.write(line + "\n")
        except Exception:  # noqa: BLE001
            pass


def _git_env() -> dict:
    """禁止 git/GCM 弹出交互窗口。

    计划任务由系统定时触发时用户会话可能已锁定，GCM（credential.helper=manager）
    取不到凭据会尝试交互，进程挂住不返回。10 分钟 ExecutionTimeLimit 一到，
    任务被系统终止（LastTaskResult=0x41306），而且一行日志都来不及写——
    12-08 10:30 的兜底任务就是这么"消失"的。宁可快速失败，也不要挂起。
    """
    env = os.environ.copy()
    env["GIT_TERMINAL_PROMPT"] = "0"   # 不在终端问用户名/密码
    env["GCM_INTERACTIVE"] = "never"   # GCM 不弹 GUI/交互提示
    env["GCM_GUI_PROMPT"] = "0"
    return env


LOCALAPPDATA = os.environ.get("LOCALAPPDATA", os.path.expanduser("~\\AppData\\Local"))
TOKEN_CACHE = os.path.join(LOCALAPPDATA, "BuddyCheckin", "gh_token.dpapi")


def _cache_get() -> str:
    """本机 DPAPI 缓存的 GitHub 令牌：GCM 不可用时的兜底（锁屏时段必用）。"""
    if os.name != "nt":
        return ""
    try:
        import local_checkin as lc
        with open(TOKEN_CACHE, "r", encoding="utf-8") as f:
            blob = json.load(f).get("token")
        if not blob:
            return ""
        # dpapi_unprotect 接受 base64 字符串，自己会解码
        return lc.dpapi_unprotect(blob).decode("utf-8")
    except Exception:  # noqa: BLE001
        return ""


def _cache_set(token: str) -> None:
    if os.name != "nt" or not token:
        return
    try:
        import local_checkin as lc
        os.makedirs(os.path.dirname(TOKEN_CACHE), exist_ok=True)
        # dpapi_protect 返回的就是 base64 字符串，别再编码一次
        enc = lc.dpapi_protect(token.encode("utf-8"))
        with open(TOKEN_CACHE, "w", encoding="utf-8") as f:
            json.dump({"token": enc, "saved_at": int(time.time())}, f)
        try:
            os.chmod(TOKEN_CACHE, 0o600)
        except Exception:  # noqa: BLE001
            pass
        log("已更新本机 GitHub 令牌缓存")
    except Exception as exc:  # noqa: BLE001
        log("写令牌缓存失败（忽略）：%s" % type(exc).__name__)


def _cache_drop() -> None:
    try:
        if os.name == "nt" and os.path.isfile(TOKEN_CACHE):
            os.remove(TOKEN_CACHE)
            log("GitHub 令牌已失效，已清除本机缓存")
    except Exception:  # noqa: BLE001
        pass


def gh_token() -> str:
    """云端用 GITHUB_TOKEN；本机从 git credential 现取，不落盘。

    取不到时用本机 DPAPI 缓存兜底（锁屏时段 GCM 拿不到凭据是常态）。
    """
    t = os.environ.get("GITHUB_TOKEN") or os.environ.get("GH_TOKEN") or ""
    if t:
        return t
    # 计划任务环境 PATH 精简，git 可能不在 PATH 里；按优先级找可用的 git
    git_candidates = ["git"]
    for p in (
        r"C:\Program Files\Git\bin\git.exe",
        r"C:\Program Files\Git\cmd\git.exe",
    ):
        if os.path.isfile(p) and p not in git_candidates:
            git_candidates.append(p)
    # WorkBuddy 自带 PortableGit，客户端升级后路径里会带版本号；用通配找，别写死版本
    import glob
    for pattern in (
        r"C:\Users\Administrator\AppData\Local\Programs\WorkBuddy\versions\*\resources\vendor\PortableGit\mingw64\bin\git.exe",
        r"C:\Users\Administrator\AppData\Local\Programs\WorkBuddy\resources\vendor\PortableGit\mingw64\bin\git.exe",
    ):
        for p in glob.glob(pattern):
            if os.path.isfile(p) and p not in git_candidates:
                git_candidates.append(p)
    log("获取 GitHub 令牌：git credential fill（已禁用交互）")
    token = ""
    try:
        p = None
        for git_exe in git_candidates:
            try:
                p = subprocess.run(
                    [git_exe, "credential", "fill"],
                    input="protocol=https\nhost=github.com\n\n",
                    capture_output=True, text=True, timeout=15,
                    env=_git_env(),
                    creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
                )
                if p.stdout.strip():
                    break
            except FileNotFoundError:
                continue
            except subprocess.TimeoutExpired:
                log("git credential 超时（%s），换下一个候选" % git_exe)
                continue
        if p is not None and p.stdout.strip():
            for line in p.stdout.splitlines():
                if line.startswith("password="):
                    token = line.split("=", 1)[1].strip()
                    break
    except Exception as exc:  # noqa: BLE001
        log("从 git credential 取令牌失败：%s" % type(exc).__name__)

    if token:
        _cache_set(token)
        return token

    cached = _cache_get()
    if cached:
        log("git credential 不可用，改用本机缓存的令牌")
        return cached
    return ""


def api_get(path: str, token: str) -> dict | list:
    req = urllib.request.Request(API + path, headers={**UA, "Authorization": "Bearer " + token})
    try:
        with urllib.request.urlopen(req, timeout=30) as r:
            return json.loads(r.read().decode("utf-8", "replace"))
    except urllib.error.HTTPError as exc:
        if exc.code == 401:
            _cache_drop()
        raise


def api_post(path: str, token: str, payload: dict) -> int:
    body = json.dumps(payload).encode("utf-8")
    req = urllib.request.Request(
        API + path, data=body, method="POST",
        headers={**UA, "Authorization": "Bearer " + token, "Content-Type": "application/json"},
    )
    with urllib.request.urlopen(req, timeout=30) as r:
        return r.status


def today_utc_start() -> str:
    """北京时间今天 00:00 对应的 UTC 时间（ISO Z 字符串）。"""
    start = now_cst().replace(hour=0, minute=0, second=0, microsecond=0)
    return start.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def runs_today(workflow_file: str, token: str) -> tuple[list, str]:
    """返回 (今天的 run 列表, 错误说明)。查询失败与「没有记录」必须区分开。"""
    try:
        data = api_get("/actions/workflows/%s/runs?per_page=30" % workflow_file, token)
        cutoff = today_utc_start()
        return [r for r in data.get("workflow_runs", [])
                if r.get("created_at", "") >= cutoff], ""
    except urllib.error.HTTPError as exc:
        return [], "HTTP %s" % exc.code
    except Exception as exc:  # noqa: BLE001
        return [], "%s: %s" % (type(exc).__name__, str(exc)[:100])


def task_status(workflow_file: str, token: str) -> tuple[str, str]:
    """返回 (状态, 说明)。状态：success / failed / running / missing / error。"""
    runs, err = runs_today(workflow_file, token)
    if err:
        return "error", "查询失败（%s）" % err
    if not runs:
        return "missing", "今天没有运行记录"
    # 优先看成功的（含手动补跑）；其次看有没有还在跑的；否则算失败
    for r in runs:
        if r.get("conclusion") == "success":
            return "success", "成功（%s，%s）" % (
                r.get("created_at", "")[11:19] + "Z", r.get("event", ""))
    for r in runs:
        if r.get("status") in ("in_progress", "queued", "waiting"):
            return "running", "运行中（%s）" % r.get("created_at", "")[11:19]
    last = runs[0]
    return "failed", "失败（%s，%s）" % (last.get("conclusion"), last.get("created_at", "")[11:19])


def jwt_days_left(token: str) -> float | None:
    """解析 JWT 的 exp，返回剩余天数；失败返回 None。"""
    try:
        parts = token.split(".")
        if len(parts) < 2:
            return None
        payload = parts[1]
        payload += "=" * (-len(payload) % 4)
        obj = json.loads(base64.urlsafe_b64decode(payload).decode("utf-8", "ignore"))
        exp = obj.get("exp")
        if not exp:
            return None
        return (float(exp) - time.time()) / 86400.0
    except Exception:  # noqa: BLE001
        return None


def buddy_token_status() -> str:
    raw = os.environ.get("WB_REFRESH_TOKEN", "").strip()
    if not raw:
        return "未配置 WB_REFRESH_TOKEN，无法检查"
    days = jwt_days_left(raw)
    if days is None:
        return "凭证非 JWT 格式，无法解析到期日（建议重新导出）"
    if days < 0:
        return "🔴 凭证已过期 %.1f 天，签到会失败，请立即重新导出" % abs(days)
    if days <= 2:
        return "🔴 凭证仅剩 %.1f 天，请立即重新导出" % days
    if days <= 7:
        return "🟠 凭证仅剩 %.1f 天，请尽快重新导出" % days
    return "正常（剩余 %.1f 天）" % days


def ima_cred_status() -> str:
    raw = os.environ.get("IMA_CREDENTIALS", "").strip()
    if not raw:
        return "未配置 IMA_CREDENTIALS，无法检查"
    try:
        cred = json.loads(raw)
    except Exception:
        return "IMA_CREDENTIALS 不是合法 JSON"
    saved = cred.get("saved_at")
    if not saved:
        return "凭证无 saved_at，无法估算天数"
    try:
        age = (now_cst() - datetime.strptime(saved, "%Y-%m-%d %H:%M:%S").replace(tzinfo=CST)).days
    except Exception:
        return "saved_at 格式异常：%s" % saved
    if age >= 60:
        return "🔴 凭证已用 %d 天，极可能失效，请重新扫码" % age
    if age >= 45:
        return "🟠 凭证已用 %d 天，建议重新扫码" % age
    return "正常（已用 %d 天）" % age


def feishu_sign(secret: str, ts: int) -> str:
    s = "%s\n%s" % (ts, secret)
    return base64.b64encode(hmac.new(s.encode(), digestmod=hashlib.sha256).digest()).decode()


def push_feishu(lines: list, ok: bool, title: str | None = None) -> bool:
    webhook = os.environ.get("FEISHU_WEBHOOK", "").strip()
    if not webhook:
        log("未配置 FEISHU_WEBHOOK，跳过推送")
        return False
    title = title or ("签到看门狗 · %s" % now_cst().strftime("%m-%d %H:%M"))
    card = {
        "msg_type": "interactive",
        "card": {
            "config": {"wide_screen_mode": True},
            "header": {"title": {"tag": "plain_text", "content": title},
                       "template": "green" if ok else "red"},
            "elements": [{"tag": "div", "text": {"tag": "lark_md", "content": "\n".join(lines)}}],
        },
    }
    secret = os.environ.get("FEISHU_SECRET", "").strip()
    if secret:
        ts = int(time.time())
        card["timestamp"] = str(ts)
        card["sign"] = feishu_sign(secret, ts)
    req = urllib.request.Request(webhook, data=json.dumps(card, ensure_ascii=False).encode(), method="POST")
    req.add_header("Content-Type", "application/json")
    try:
        with urllib.request.urlopen(req, timeout=20) as r:
            body = json.loads(r.read().decode("utf-8", "replace"))
        if body.get("code") in (0, None) and body.get("StatusCode", 0) == 0:
            log("飞书告警推送成功")
            return True
        log("飞书推送返回异常：%s" % json.dumps(body, ensure_ascii=False)[:200])
    except Exception as exc:  # noqa: BLE001
        log("飞书推送失败：%s %s" % (type(exc).__name__, str(exc)[:120]))
    return False


def acquire_lock(wait_sec: int = 120) -> bool:
    """本机互斥锁（仅 Windows 本机有效；云端 runner 直接放行）。"""
    if os.name != "nt":
        return True
    try:
        import daily
        return daily.acquire_lock(wait_sec)
    except Exception:  # noqa: BLE001
        return True


def release_lock() -> None:
    if os.name != "nt":
        return
    try:
        import daily
        daily.release_lock()
    except Exception:  # noqa: BLE001
        pass


def _decode(raw: bytes) -> str:
    if not raw:
        return ""
    try:
        return raw.decode("utf-8")
    except UnicodeDecodeError:
        return raw.decode("gbk", "replace")


def restore_tasks() -> bool:
    """幂等重建本机三个任务：防任务被删、防参数被改（12-07 的反引号事故就是这么来的）。

    restore_tasks.ps1 内部只在「配置与预期不符」时才重建，正常情况下是秒退的空操作。
    """
    ps1 = os.path.join(os.path.dirname(os.path.abspath(__file__)), "restore_tasks.ps1")
    if not os.path.isfile(ps1):
        log("找不到 restore_tasks.ps1，跳过任务重建")
        return False
    ps = os.path.join(os.environ.get("WINDIR", r"C:\Windows"),
                      "System32", "WindowsPowerShell", "v1.0", "powershell.exe")
    cmd = [ps, "-NoProfile", "-ExecutionPolicy", "Bypass", "-WindowStyle", "Hidden", "-File", ps1]
    try:
        r = subprocess.run(cmd, capture_output=True, timeout=180,
                           creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        for line in _decode(r.stdout).strip().splitlines()[-8:]:
            log("  " + line.strip())
        if r.returncode != 0:
            log("任务重建返回非零(%s)：%s" % (r.returncode, _decode(r.stderr)[:200]))
            return False
        return True
    except Exception as exc:  # noqa: BLE001
        log("任务重建失败：%s: %s" % (type(exc).__name__, str(exc)[:150]))
        return False


def mode_ensure_watchdog(token: str | None = None) -> int:
    """本机兜底（每天 10:30 由计划任务调用）：四件事，顺序不能乱。

    1) 看三个任务各自的执行结果，退出码非 0 就告警；今天还没签到就顺手补签；
    2) 幂等重建任务（配置被改/任务被删时自愈）；
    3) 收取猫猫归来的旅行积分（对应成长计划「领取礼物」）；
    4) 最后才取 GitHub 令牌去补触发云端看门狗——令牌依赖 git credential，
       锁屏时段可能拿不到，所以放在最后，取不到也不影响前面三件本地的事。

    令牌获取放到最后是有教训的：12-08 10:30 那次任务卡在 git 凭据交互上，
    10 分钟 ExecutionTimeLimit 到点被系统终止（0x41306），而且一行日志都没写出来。
    """
    if os.name == "nt":
        # 本机互斥：同一时刻只跑一个 Buddy 任务，避免与签到/收取并发踩同一份登录态
        if not acquire_lock(wait_sec=60):
            log("本机任务锁被占用，本次兜底跳过（等下一个触发点）")
            return 0
        try:
            try:
                import task_health
                res = task_health.check(notify=True, compensate=True)
                log("任务层检查：%s / %s" % (res.get("status"),
                                          res.get("comp_msg") or res.get("detail")))
                for p in res.get("problems") or []:
                    log("  异常：%s" % p)
            except Exception as exc:  # noqa: BLE001
                log("任务层检查异常（不影响后续兜底）：%s" % type(exc).__name__)

            # 任务自愈：配置被改或任务被删时自动重建
            if restore_tasks():
                log("任务自愈检查完成（配置正常则未改动）")
            else:
                log("任务自愈检查未完成")

            # 顺手收一趟猫：10:30 时猫可能已归来，不必等整点任务
            try:
                import travel_claim
                r = travel_claim.run(notify=False, lock=False)   # 已持锁
                log("顺带收取旅行积分：+%s" % r.get("claimed", 0))
            except Exception as exc:  # noqa: BLE001
                log("顺带收取失败（忽略）：%s" % type(exc).__name__)
        finally:
            release_lock()

    if not token:
        token = gh_token()
    if not token:
        log("取不到 GitHub 令牌，跳过云端看门狗补触发（本地部分已完成，任务算成功）")
        return 0

    runs, err = runs_today("watchdog.yml", token)
    if err:
        log("查询云端看门狗运行记录失败（%s），不重复触发" % err)
        return 0
    if runs:
        log("云端看门狗今天已有运行记录（%d 次），本机无需补触发" % len(runs))
        return 0
    log("云端看门狗今天没有运行记录，手动补触发")
    try:
        st = api_post("/actions/workflows/watchdog.yml/dispatches", token, {"ref": "main"})
        log("补触发 watchdog.yml -> HTTP %s" % st)
        return 0 if st == 204 else 1
    except Exception as exc:  # noqa: BLE001
        log("补触发失败：%s %s" % (type(exc).__name__, str(exc)[:120]))
        return 1


def mode_relay() -> int:
    """云端代推：本机签到把结果经 workflow_dispatch inputs 传过来，用云端 Secret 推飞书。

    本机不存飞书 webhook。成功推绿色卡片，失败推红色卡片。
    正文用 base64 传，避免换行、引号在 inputs / shell 里被破坏。
    这条 workflow run 同时也是「本机签到今天跑过了」的心跳，供看门狗巡检。
    """
    title = os.environ.get("RELAY_TITLE", "").strip() or "Buddy 本机签到结果"
    b64 = os.environ.get("RELAY_MD_B64", "").strip()
    try:
        md = base64.b64decode(b64).decode("utf-8") if b64 else ""
    except Exception:  # noqa: BLE001
        md = ""
    ok = os.environ.get("RELAY_OK", "").strip().lower() in ("1", "true", "yes")
    lines = md.splitlines() or ["（无正文）"]
    lines.insert(0, "**%s**" % title)
    sent = push_feishu(lines, ok=ok, title=title)
    log("代推%s：%s" % ("成功" if sent else "失败", title))
    return 0 if sent else 1


def mode_check(token: str, dry_run: bool = False) -> int:
    """云端主逻辑：检查任务状态 + 凭证，异常推飞书。"""
    problems = []
    lines = ["**每日签到巡检** · %s" % now_cst().strftime("%Y-%m-%d %H:%M"), ""]

    lines.append("**① 任务状态**")
    for wf, name in TASKS:
        status, detail = task_status(wf, token)
        if status in ("success",):
            lines.append("- ✅ %s：%s" % (name, detail))
        elif status == "running":
            lines.append("- ⏳ %s：%s" % (name, detail))
        else:
            mark = {"missing": "⚠️", "failed": "❌", "error": "⚠️"}.get(status, "⚠️")
            lines.append("- %s %s：%s" % (mark, name, detail))
            problems.append("%s %s" % (name, detail))

    lines.append("")
    lines.append("**② 凭证有效期**")
    checks = [("ima", ima_cred_status)]
    if not LOCAL_CHECKIN:
        checks.insert(0, ("Buddy", buddy_token_status))
    for name, fn in checks:
        s = fn()
        lines.append("- %s：%s" % (name, s))
        if "🔴" in s or "🟠" in s or "无法" in s or "未配置" in s:
            problems.append("%s 凭证：%s" % (name, s))

    # 无论是否异常都打印摘要到日志，便于追溯（飞书仅在异常时推送）
    for line in lines:
        log("  " + line)

    if dry_run:
        log("[dry-run] 异常项 %d 个，未推送飞书" % len(problems))
        return 0

    if problems:
        lines.append("")
        lines.append("**需处理**：%d 项异常，详见上方标记。" % len(problems))
        push_feishu(lines, ok=False)
        log("巡检发现 %d 项异常，已推飞书" % len(problems))
        return 1

    log("巡检全部正常，静默")
    return 0


def main() -> int:
    ap = argparse.ArgumentParser(description="签到任务看门狗")
    ap.add_argument("--ensure-watchdog", action="store_true", help="本机兜底：确保云端看门狗今天跑过")
    ap.add_argument("--dry-run", action="store_true", help="只查询打印，不推送飞书")
    ap.add_argument("--test-alert", action="store_true", help="推送一张测试告警卡片，验证飞书通道")
    ap.add_argument("--relay", action="store_true", help="云端代推：把本机签到结果推成飞书卡片")
    args = ap.parse_args()

    if args.relay:
        return mode_relay()

    if args.test_alert:
        ok = push_feishu([
            "**看门狗通道测试** · %s" % now_cst().strftime("%Y-%m-%d %H:%M"),
            "这是一条测试告警，用于确认飞书通道正常。",
            "收到即表示：当签到失败或凭证到期时，告警能正常送达。",
        ], ok=False)
        log("测试告警推送结果：%s" % ("成功" if ok else "失败"))
        return 0 if ok else 1

    if args.ensure_watchdog:
        # 不在 main 里先取令牌：本机兜底模式要让本地检查先跑完，令牌取不到也不影响
        return mode_ensure_watchdog(None)

    token = gh_token()
    if not token:
        log("无法取得 GitHub 令牌")
        return 2

    return mode_check(token, dry_run=args.dry_run)


if __name__ == "__main__":
    raise SystemExit(main())
