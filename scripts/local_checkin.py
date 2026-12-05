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
LOG_FILE = os.path.join(BASE_DIR, "local.log")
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


def read_cache():
    """返回 (access_token, 剩余天数) 或 (None, None)。"""
    try:
        with open(CACHE_FILE, "r", encoding="utf-8") as f:
            obj = json.load(f)
        token = dpapi_unprotect(obj["at"]).decode("utf-8")
        days = daily.token_days_left(token)
        if days is None or days <= 0.5:
            return None, days
        return token, days
    except Exception:  # noqa: BLE001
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


def get_access_token():
    """优先读客户端当前登录态（最新、到期时间最长），读不到再用本机缓存。"""
    try:
        token, _path = read_live_token()
        days = daily.token_days_left(token)
        log("已从客户端登录态读取 access token（剩余 %s）"
            % ("%.1f 天" % days if days is not None else "未知"))
        write_cache(token)
        return token
    except Exception as exc:  # noqa: BLE001
        cached, days = read_cache()
        if cached:
            log("客户端登录态不可读（%s），改用本机缓存（剩余 %.1f 天）"
                % (type(exc).__name__, days))
            return cached
        raise


def main() -> int:
    load_env_file()
    args = set(sys.argv[1:])

    try:
        at = get_access_token()
    except Exception as exc:  # noqa: BLE001
        log(str(exc)[:300])
        if "--no-push" not in args:
            daily.push_failure_alert(
                "Buddy 签到失败（本机）",
                "读取本机登录态失败：%s\\n请确认 WorkBuddy 客户端已登录；或稍后手动打开客户端再跑一次。" % str(exc)[:200])
        return 1

    if "--check" in args:
        days = daily.token_days_left(at)
        log("access token 可用，剩余 %s 天" % ("%.1f" % days if days is not None else "未知"))
        return 0

    evidence = {"run_at": daily.now_cst(), "apis": {}, "summary": {}}

    checkin = daily.do_checkin(at, evidence)
    log("签到：%s / %s" % (checkin.get("action"), checkin.get("msg")))

    try:
        cat = daily.do_travel(at, evidence, os.environ.get("WB_LOCATION_ID", "").strip() or None)
    except Exception as exc:  # noqa: BLE001
        cat = {"ok": False, "state": None, "actions": [], "error": str(exc)[:200]}
    log("猫猫：%s / %s" % (cat.get("state_text"), "; ".join(cat.get("actions") or [])))

    ok = bool(checkin.get("success"))
    if "--no-push" not in args:
        pushed, msg = daily.push_feishu(checkin, cat, ok)
        log(msg)
        try:
            title, common_md = daily.build_common_md(checkin, cat, ok)
            for name, res in notify.push_all(title, common_md).items():
                log("%s推送：%s" % (name, res["msg"]))
        except Exception as exc:  # noqa: BLE001
            log("额外渠道推送异常，已隔离：%s" % type(exc).__name__)

    evidence["summary"] = {"overall_success": ok, "checkin": daily.redact(checkin),
                           "cat": daily.redact(cat)}
    log("=== 本次运行结束：%s ===" % ("成功" if ok else "失败"))
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
