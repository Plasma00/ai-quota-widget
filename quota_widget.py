#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
AI 额度小组件
桌面实时显示 Claude Code / Antigravity / Codex 的「5 小时额度」和「每周额度」剩余百分比与重置倒计时。

只用 Python 标准库（tkinter + urllib），不需要 pip 安装任何东西。

    python quota_widget.py           # 打开桌面小组件
    python quota_widget.py --once    # 在终端打印一次查询结果（排查问题用）
    python quota_widget.py --demo    # 用示例数据预览界面

数据来源（均为各工具自己在用的非公开接口，以后可能变动）：
  Claude      ~/.claude/.credentials.json（macOS 为钥匙串 "Claude Code-credentials"）里的登录令牌
              -> GET https://api.anthropic.com/api/oauth/usage
              读不到令牌时（例如新版 Claude Code 把登录信息加密保存），改为让 Claude Code 自己发一条
              最短请求（claude -p … --output-format stream-json），读它输出的 rate_limit_event
  Codex       ~/.codex/auth.json 里的登录令牌 -> GET https://chatgpt.com/backend-api/wham/usage
              失败时退回读取 ~/.codex/sessions 下最近一次会话记录里的 rate_limits
  Antigravity 正在运行的 Antigravity 本地 language server（127.0.0.1）
              -> RetrieveUserQuotaSummary / GetUserStatus
令牌只在本机读取，只发给它本来所属的官方服务器；本程序不会刷新或改写任何登录文件。
"""

import base64
import http.server
import json
import os
import platform
import plistlib
import queue
import re
import socket
import ssl
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import webbrowser
from datetime import datetime, timedelta, timezone
from pathlib import Path

VERSION = "1.4.1"
CFG_VERSION = 3
IS_WIN = sys.platform.startswith("win")
IS_MAC = sys.platform == "darwin"
HOME = Path.home()
CONFIG_PATH = HOME / ".ai_quota_widget.json"
CACHE_PATH = HOME / ".ai_quota_widget_cache.json"
LOG_PATH = HOME / ".ai_quota_widget.log"
GOOGLE_CREDS_PATH = HOME / ".ai_quota_widget_google.json"
LOCK_PORT = 47653  # 防止重复启动

DEFAULT_CONFIG = {
    "x": None,
    "y": None,
    "topmost": True,
    "compact": False,
    "mini": False,  # 极简模式：只显示每个 AI 的图标和额度圆环
    "light": False,
    "opacity": 1.0,
    "claude_auto_renew": True,  # 读不到可用的 Claude 令牌时，让 Claude Code 自己发一条最短请求来查额度（会用掉极少量额度）
    "claude_cli_minutes": 10,  # 由 Claude Code 代查时，多少分钟查一次
    "antigravity_client_id": "",  # 一般不用填：默认从本机安装的 Antigravity 里读取
    "antigravity_client_secret": "",
    "refresh_seconds": 120,
    "proxy": "",  # 例如 "http://127.0.0.1:7890"；留空则使用系统/环境变量代理
    "providers": {"claude": True, "antigravity": True, "codex": True},
}


# --------------------------------------------------------------------------- #
# 通用工具
# --------------------------------------------------------------------------- #
class ProviderError(Exception):
    def __init__(self, msg, retry_after=None, transient=False, action=None):
        super().__init__(msg)
        self.msg = msg
        self.retry_after = retry_after
        self.transient = transient
        self.action = action


DEBUG_LOG = []
DEBUG = False


def dbg(msg):
    if DEBUG:
        DEBUG_LOG.append(msg)


def load_json_file(path, default):
    try:
        with open(path, "r", encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError):
        return default


def save_json_file(path, data):
    try:
        tmp = Path(str(path) + ".tmp")
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False, indent=2)
        os.replace(tmp, path)
    except OSError:
        pass


def load_config():
    cfg = json.loads(json.dumps(DEFAULT_CONFIG))
    user = load_json_file(CONFIG_PATH, {})
    if isinstance(user, dict):
        for k, v in user.items():
            if k == "providers":
                if isinstance(v, dict):
                    cfg["providers"].update(v)
            elif k in DEFAULT_CONFIG and DEFAULT_CONFIG[k] is not None and v is not None and \
                    not isinstance(v, type(DEFAULT_CONFIG[k])) and \
                    not (isinstance(DEFAULT_CONFIG[k], (int, float)) and isinstance(v, (int, float))):
                continue  # 类型不对的设置（文件被改坏了）直接忽略，用默认值
            else:
                cfg[k] = v
        if int(user.get("cfg_version") or 1) < CFG_VERSION:
            # 旧版本默认关闭自动续期、半透明；升级后改为新默认值（之后用户的选择会被保留）
            cfg["claude_auto_renew"] = True
            cfg["opacity"] = 1.0
    cfg["cfg_version"] = CFG_VERSION
    return cfg


def run_cmd(args, timeout=10, cwd=None):
    """运行外部命令，返回 (退出码, stdout, stderr)。Windows 下不弹黑框。"""
    kw = {"stdin": subprocess.DEVNULL, "stdout": subprocess.PIPE, "stderr": subprocess.PIPE, "cwd": cwd}
    if IS_WIN:
        kw["creationflags"] = 0x08000000  # CREATE_NO_WINDOW
    try:
        p = subprocess.run(args, timeout=timeout, **kw)
    except (OSError, subprocess.SubprocessError):
        return -1, "", ""
    return p.returncode, p.stdout.decode("utf-8", "replace"), p.stderr.decode("utf-8", "replace")


def parse_time(v):
    """ISO-8601 字符串 / 秒 / 毫秒 -> epoch 秒（float），失败返回 None。"""
    if v is None or v == "":
        return None
    if isinstance(v, bool):
        return None
    if isinstance(v, (int, float)):
        x = float(v)
        return x / 1000.0 if x > 1e11 else x
    s = str(v).strip()
    if re.fullmatch(r"\d+(\.\d+)?", s):
        return parse_time(float(s))
    s = s.replace("Z", "+00:00").replace("z", "+00:00")
    m = re.match(r"^(\d{4}-\d{2}-\d{2}[T ]\d{2}:\d{2}:\d{2})(\.\d+)?(.*)$", s)
    if m:
        frac = m.group(2) or ""
        if frac:
            frac = "." + (frac[1:] + "000000")[:6]
        s = m.group(1) + frac + m.group(3)
    try:
        dt = datetime.fromisoformat(s)
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.timestamp()


def jwt_claims(token):
    try:
        part = token.split(".")[1]
        part += "=" * (-len(part) % 4)
        return json.loads(base64.urlsafe_b64decode(part.encode("ascii")))
    except Exception:
        return {}


def mkrow(label, remaining, resets_at=None, minor=False):
    if remaining is not None:
        remaining = max(0.0, min(100.0, float(remaining)))
    return {"label": label, "remaining": remaining, "resets_at": resets_at, "minor": bool(minor)}


def window_label(minutes):
    if not minutes:
        return "额度"
    minutes = float(minutes)
    if minutes <= 360:
        h = minutes / 60.0
        return "%d小时" % round(h) if h >= 1 else "%d分钟" % round(minutes)
    days = minutes / 1440.0
    if 6 <= days <= 8:
        return "本周"
    if 27 <= days <= 32:
        return "本月"
    return "%d天" % round(days)


def fmt_left(sec):
    if sec <= 0:
        return "已重置"
    m = int(sec // 60)
    if m < 1:
        return "1分钟内重置"
    if m < 60:
        return "%d分钟后重置" % m
    h, mm = divmod(m, 60)
    if h < 24:
        return "%d时%02d分后重置" % (h, mm)
    d, hh = divmod(h, 24)
    return "%d天%d时后重置" % (d, hh)


WEEKDAYS = "一二三四五六日"


def fmt_abs(ts):
    """悬停时显示的绝对重置时间，例如「今天 17:30」「周五 09:00」「12/3 09:00」。"""
    dt = datetime.fromtimestamp(ts)
    today = datetime.now().date()
    if dt.date() == today:
        day = "今天"
    elif dt.date() == today + timedelta(days=1):
        day = "明天"
    elif dt.date() < today + timedelta(days=7):
        day = "周" + WEEKDAYS[dt.weekday()]
    else:
        day = "%d/%d" % (dt.month, dt.day)
    return "%s %s" % (day, dt.strftime("%H:%M"))


# --------------------------------------------------------------------------- #
# HTTP
# --------------------------------------------------------------------------- #
_ssl_ctx = None


def remote_ssl_context():
    global _ssl_ctx
    if _ssl_ctx is None:
        try:
            import certifi  # 可选：装了就用

            _ssl_ctx = ssl.create_default_context(cafile=certifi.where())
        except Exception:
            _ssl_ctx = ssl.create_default_context()
    return _ssl_ctx


def _decode_body(raw):
    text = raw.decode("utf-8", "replace") if raw else ""
    try:
        return json.loads(text) if text else None
    except ValueError:
        return text


def http_json(url, method="GET", headers=None, body=None, timeout=15, local=False, proxy="", form=None):
    hdrs = dict(headers or {})
    data = None
    if form is not None:
        data = urllib.parse.urlencode(form).encode("ascii")
        hdrs["Content-Type"] = "application/x-www-form-urlencoded"
    elif body is not None:
        data = json.dumps(body).encode("utf-8")
        hdrs.setdefault("Content-Type", "application/json")
    req = urllib.request.Request(url, data=data, method=method, headers=hdrs)
    if local:
        # 只对 127.0.0.1 跳过证书校验（Antigravity 本地服务用自签名证书），并且不走代理
        ctx = ssl.create_default_context()
        ctx.check_hostname = False
        ctx.verify_mode = ssl.CERT_NONE
        handlers = [urllib.request.ProxyHandler({}), urllib.request.HTTPSHandler(context=ctx)]
    else:
        handlers = [urllib.request.HTTPSHandler(context=remote_ssl_context())]
        if proxy:
            handlers.insert(0, urllib.request.ProxyHandler({"http": proxy, "https": proxy}))
    opener = urllib.request.build_opener(*handlers)
    try:
        with opener.open(req, timeout=timeout) as resp:
            return resp.status, _decode_body(resp.read()), resp.headers
    except urllib.error.HTTPError as e:
        try:
            raw = e.read()
        except Exception:
            raw = b""
        return e.code, _decode_body(raw), e.headers


def remote_json(url, headers, proxy="", method="GET", body=None, form=None):
    try:
        return http_json(url, method=method, headers=headers, body=body, form=form, timeout=20, proxy=proxy)
    except urllib.error.URLError as e:
        reason = getattr(e, "reason", e)
        if isinstance(reason, ssl.SSLCertVerificationError) or "CERTIFICATE_VERIFY_FAILED" in str(reason):
            msg = "证书校验失败"
            if IS_MAC:
                msg += "：请双击运行 /Applications/Python 3.x/Install Certificates.command"
            raise ProviderError(msg, transient=True)
        raise ProviderError("网络连接失败（%s），需要代理的话可在配置里填 proxy" % reason, transient=True)
    except (socket.timeout, TimeoutError):
        raise ProviderError("请求超时，需要代理的话可在配置里填 proxy", transient=True)
    except (OSError, ValueError) as e:
        raise ProviderError("网络错误：%s" % e, transient=True)


def retry_after_seconds(headers, default=300):
    try:
        v = headers.get("Retry-After") if headers is not None else None
        return max(30, int(float(v))) if v else default
    except (TypeError, ValueError):
        return default


# --------------------------------------------------------------------------- #
# Claude Code
# --------------------------------------------------------------------------- #
_claude_keychain = {"cred": None}


def claude_cred_path():
    return Path(os.environ.get("CLAUDE_CONFIG_DIR") or (HOME / ".claude")) / ".credentials.json"


def claude_cred_problem():
    """读不到登录令牌时，说清楚是哪种情况。"""
    p = claude_cred_path()
    if not p.exists():
        if IS_MAC:
            return "钥匙串里没有 Claude Code 的登录信息（可能已退出登录）"
        return "没找到 Claude Code 的登录文件（%s），可能已退出登录或从没登录过" % p
    try:
        d = json.loads(p.read_text(encoding="utf-8-sig") or "{}")
    except (OSError, ValueError) as e:
        return "Claude Code 的登录文件读不了（%s）" % e.__class__.__name__
    o = d.get("claudeAiOauth") if isinstance(d, dict) else None
    if not isinstance(o, dict) or not o.get("accessToken"):
        return "Claude Code 已退出登录（登录文件里没有令牌，常见于令牌续期失败后被清掉）"
    return "Claude Code 登录信息不完整"


def open_claude_login():
    """在一个新的终端窗口里打开 claude；没登录时它会直接进入登录流程。返回 (成功?, 说明)。"""
    exe = find_claude_cli()
    if not exe:
        return False, "没找到 claude 命令：请先安装 Claude Code（https://claude.com/claude-code）"
    try:
        if IS_WIN:
            subprocess.Popen(["cmd.exe", "/k", exe], cwd=str(HOME), creationflags=0x00000010)  # CREATE_NEW_CONSOLE
        elif IS_MAC:
            script = 'tell application "Terminal"\nactivate\ndo script "%s"\nend tell' % \
                     exe.replace("\\", "\\\\").replace('"', '\\"')
            subprocess.Popen(["osascript", "-e", script])
        else:
            for term in (["x-terminal-emulator", "-e"], ["gnome-terminal", "--"], ["konsole", "-e"], ["xterm", "-e"]):
                if shutil.which(term[0]):
                    subprocess.Popen(term + [exe], cwd=str(HOME))
                    break
            else:
                return False, "没找到终端程序：请自己打开终端运行 claude 并登录"
    except OSError as e:
        return False, "打不开终端（%s）：请自己打开终端运行 claude 并登录" % e
    return True, ""


def load_claude_credentials(force=False):
    d = load_json_file(claude_cred_path(), None)
    if isinstance(d, dict):
        o = d.get("claudeAiOauth")
        if isinstance(o, dict) and o.get("accessToken"):
            return o
    if IS_MAC:
        cached = _claude_keychain["cred"]
        if cached and not force:
            exp = cached.get("expiresAt")
            if not exp or float(exp) / 1000.0 > time.time() + 60:
                return cached
        # 第一次会弹出钥匙串授权窗口，点「始终允许」即可
        code, out, _ = run_cmd(["security", "find-generic-password", "-s", "Claude Code-credentials", "-w"], timeout=90)
        if code == 0 and out.strip():
            try:
                o = json.loads(out.strip()).get("claudeAiOauth")
            except (ValueError, AttributeError):
                o = None
            if isinstance(o, dict) and o.get("accessToken"):
                _claude_keychain["cred"] = o
                return o
    return None


def claude_plan(o):
    tier = str(o.get("rateLimitTier") or "").lower()
    sub = str(o.get("subscriptionType") or "").lower()
    if "max_20x" in tier:
        return "Max 20x"
    if "max_5x" in tier:
        return "Max 5x"
    return sub.capitalize() if sub else ""


def claude_expired(o):
    exp = o.get("expiresAt")
    try:
        return bool(exp) and float(exp) / 1000.0 < time.time()
    except (TypeError, ValueError):
        return False


def find_claude_cli():
    exe = shutil.which("claude")
    if exe:
        return exe
    name = "claude.exe" if IS_WIN else "claude"
    cands = [HOME / ".local" / "bin" / name, HOME / ".claude" / "local" / name]
    if IS_WIN:
        cands.append(Path(os.environ.get("APPDATA", "")) / "npm" / "claude.cmd")
    else:
        cands += [Path("/opt/homebrew/bin/claude"), Path("/usr/local/bin/claude")]
    for c in cands:
        if c.exists():
            return str(c)
    return None


_claude_cli = {"at": 0.0, "data": None, "lock": threading.Lock()}
CLAUDE_CLI_WINDOWS = (
    ("five_hour", "5小时", False),
    ("seven_day", "本周", False),
    ("seven_day_sonnet", "Sonnet 本周", True),
    ("seven_day_opus", "Opus 本周", True),
)


def claude_auth_status(exe):
    """claude auth status --json：不联网、不花额度，只看 Claude Code 自己认为有没有登录。失败返回 None。"""
    code, out, err = run_cmd([exe, "auth", "status", "--json"], timeout=30, cwd=tempfile.gettempdir())
    dbg("claude auth status exit=%s out=%r err=%r" % (code, _redact(out)[:300], err[-200:]))
    d = None
    if "{" in out:  # 没登录时它以退出码 1 结束，但照样输出 JSON
        try:
            d = json.loads(out[out.index("{"):out.rindex("}") + 1])
        except ValueError:
            d = None
    return d if isinstance(d, dict) else None


def _redact(text):
    """调试输出里隐去邮箱和组织名。"""
    text = re.sub(r"[\w.+-]+@[\w-]+(\.[\w-]+)+", "<email>", text or "")
    return re.sub(r'("(?:orgName|organizationName|email|accountUuid|orgId|organizationId)"\s*:\s*)"[^"]*"', r'\1"<hidden>"', text)


def parse_claude_rate_event(info):
    """解析 Claude Code 的 rate_limit_event（utilization 是 0–1 的比例）。"""
    wins = info.get("unifiedWindows") if isinstance(info, dict) else None
    if not isinstance(wins, dict) or not wins:
        wins = {}
        if isinstance(info, dict) and info.get("rateLimitType") and info.get("utilization") is not None:
            wins[info["rateLimitType"]] = {"utilization": info["utilization"], "resetsAt": info.get("resetsAt")}
    rows = []
    for key, label, minor in CLAUDE_CLI_WINDOWS:
        w = wins.get(key)
        if not isinstance(w, dict) or w.get("utilization") is None:
            continue
        try:
            u = float(w["utilization"])
        except (TypeError, ValueError):
            continue
        used = u * 100.0 if u <= 1.5 else u
        row = mkrow(label, max(0.0, 100.0 - used), parse_time(w.get("resetsAt")), minor)
        row["extra"] = minor
        rows.append(row)
    return rows


def claude_query_via_cli(cfg):
    """让 Claude Code 自己发一条最短的请求（Haiku、极短提示词、不带工具/MCP/hooks、不保存会话），
    从它输出的 rate_limit_event 里读额度。不管 Claude Code 把登录信息存在哪里、怎么加密都能用，
    顺便也让它自己续期令牌。每次约用掉 1–2 千个 Haiku token。"""
    exe = find_claude_cli()
    if not exe:
        raise ProviderError(claude_cred_problem() + "；也没找到 claude 命令")
    st = claude_auth_status(exe)
    if st is not None and st.get("loggedIn") is False:
        raise ProviderError("Claude Code 没有登录", action="login_claude")
    work = Path(tempfile.gettempdir()) / "ai-quota-widget-claude"
    try:
        work.mkdir(parents=True, exist_ok=True)
        settings = work / "settings.json"
        settings.write_text('{"disableAllHooks": true}', encoding="utf-8")
    except OSError as e:
        raise ProviderError("没法准备临时目录：%s" % e, transient=True)
    args = [exe, "-p", "Reply with just OK", "--model", "haiku", "--output-format", "stream-json", "--verbose",
            "--no-session-persistence", "--strict-mcp-config", "--settings", str(settings),
            "--system-prompt", "Reply with just OK.", "--tools", ""]
    code, out, err = run_cmd(args, timeout=180, cwd=str(work))
    info, result = None, None
    for line in out.splitlines():
        line = line.strip()
        if not line.startswith("{"):
            continue
        try:
            o = json.loads(line)
        except ValueError:
            continue
        if o.get("type") == "rate_limit_event" and isinstance(o.get("rate_limit_info"), dict):
            info = o["rate_limit_info"]
        elif o.get("type") == "result":
            result = o
    rtext = str((result or {}).get("result") or "").strip()
    dbg("claude cli exit=%s info=%s result_err=%s result=%r err=%r" % (
        code, json.dumps(info)[:400] if info else None, (result or {}).get("is_error"), _redact(rtext)[:300], err[-300:]))
    if not result and not info:
        dbg("claude cli stdout tail=%r" % _redact(out)[-400:])
    rows = parse_claude_rate_event(info) if info else []
    if rows:
        plan = ""
        if st:
            plan = str(st.get("subscriptionType") or st.get("subscription") or "").capitalize()
        return {"plan": plan, "rows": rows}
    low = " ".join([rtext, err]).lower()
    if "/login" in low or "not logged in" in low or "invalid api key" in low or ("oauth" in low and "expired" in low):
        raise ProviderError("Claude Code 需要重新登录", action="login_claude")
    tail = [x for x in (rtext + "\n" + (err or "")).strip().splitlines() if x.strip()]
    raise ProviderError("Claude Code 没返回额度信息" + (("：%s" % _redact(tail[0])[:120]) if tail else ""), transient=True)


def claude_cli_cached(cfg, force=False):
    """按间隔节流的 claude_query_via_cli。"""
    every = max(3, int(cfg.get("claude_cli_minutes") or 10)) * 60
    with _claude_cli["lock"]:
        now = time.time()
        if _claude_cli["data"] and not force and now - _claude_cli["at"] < every:
            return _claude_cli["data"]
        if force and _claude_cli["data"] and now - _claude_cli["at"] < 120:
            return _claude_cli["data"]
        data = claude_query_via_cli(cfg)
        data["note"] = "经 Claude Code 查询"
        _claude_cli["at"], _claude_cli["data"] = time.time(), data
        return data


def renew_claude_login():
    """点「自动续期」时调用：让 Claude Code 自己发一条最短请求（它会顺便续期令牌），同时拿到额度。返回 (成功?, 说明)。"""
    try:
        claude_cli_cached(load_config(), force=True)
        return True, ""
    except ProviderError as e:
        return False, "续期失败：" + e.msg


class _ClaudeTokenRejected(Exception):
    pass


def fetch_claude(cfg):
    fresh = _claude_cli["data"] and time.time() - _claude_cli["at"] < max(3, int(cfg.get("claude_cli_minutes") or 10)) * 60
    o = load_claude_credentials()
    if o and claude_expired(o):
        o = load_claude_credentials(force=True) or o
    if o and not claude_expired(o):
        try:
            return fetch_claude_api(cfg, o)
        except _ClaudeTokenRejected:
            pass  # 文件里的令牌已经作废（可能 Claude Code 换了存储方式）：改由 Claude Code 自己查
    if fresh:
        return _claude_cli["data"]
    if not cfg.get("claude_auto_renew"):
        raise ProviderError("登录令牌已过期（Claude Code 只在使用时才续期）" if o else claude_cred_problem(),
                            transient=True, action="renew_claude")
    # 读不到可用的令牌：新版 Claude Code 可能把登录信息加密保存了，交给 Claude Code 自己查
    return claude_cli_cached(cfg)


def fetch_claude_api(cfg, o):
    headers = {
        "Authorization": "Bearer " + o["accessToken"],
        "anthropic-beta": "oauth-2025-04-20",
        "Accept": "application/json",
        "Content-Type": "application/json",
        "User-Agent": "claude-code/2.1.0",
    }
    st, data, hdr = remote_json("https://api.anthropic.com/api/oauth/usage", headers, cfg.get("proxy", ""))
    if st == 429:
        raise ProviderError("查询太频繁，稍后自动重试", retry_after=retry_after_seconds(hdr), transient=True)
    if st == 401:
        _claude_keychain["cred"] = None
        raise _ClaudeTokenRejected()
    if st == 403:
        if "user:profile" in json.dumps(data, ensure_ascii=False):
            raise ProviderError("当前令牌没有查额度的权限（setup-token 不行），请用 claude /login 登录")
        raise ProviderError("服务器拒绝访问（HTTP 403）", transient=True)
    if st != 200 or not isinstance(data, dict):
        raise ProviderError("接口返回异常（HTTP %s）" % st, transient=True)
    rows = []
    for key, label, minor in (
        ("five_hour", "5小时", False),
        ("seven_day", "本周", False),
        ("seven_day_sonnet", "Sonnet 本周", True),
        ("seven_day_opus", "Opus 本周", True),
    ):
        w = data.get(key)
        if isinstance(w, dict) and w.get("utilization") is not None:
            try:
                used = float(w["utilization"])
            except (TypeError, ValueError):
                continue
            row = mkrow(label, 100.0 - used, parse_time(w.get("resets_at")), minor)
            row["extra"] = minor  # 按模型的额外限额，不参与极简模式的圆环
            rows.append(row)
    if not rows:
        raise ProviderError("这个账户没有订阅额度数据（免费版或企业版不返回）")
    return {"plan": claude_plan(o), "rows": rows}


# --------------------------------------------------------------------------- #
# Codex
# --------------------------------------------------------------------------- #
def codex_home():
    return Path(os.environ.get("CODEX_HOME") or (HOME / ".codex"))


def codex_base_url(home):
    try:
        text = (home / "config.toml").read_text(encoding="utf-8")
    except OSError:
        text = ""
    for line in text.splitlines():
        line = line.strip()
        if line.startswith("#"):
            continue
        m = re.match(r'chatgpt_base_url\s*=\s*["\']([^"\']+)["\']', line)
        if m:
            return m.group(1)
    return "https://chatgpt.com/backend-api/"


def _codex_window_row(w, prefix="", minor=False, now=None):
    if not isinstance(w, dict) or w.get("used_percent") is None:
        return None
    now = now or time.time()
    secs = w.get("limit_window_seconds")
    minutes = (float(secs) / 60.0) if secs else w.get("window_minutes")
    reset = parse_time(w.get("reset_at") or w.get("resets_at"))
    if reset is None and w.get("reset_after_seconds") is not None:
        reset = now + float(w["reset_after_seconds"])
    label = (prefix + " " if prefix else "") + window_label(minutes)
    return mkrow(label, 100.0 - float(w["used_percent"]), reset, minor)


def parse_wham_usage(data):
    rl = data.get("rate_limit") or {}
    rows = []
    for key in ("primary_window", "secondary_window"):
        r = _codex_window_row(rl.get(key))
        if r:
            rows.append(r)
    for extra in data.get("additional_rate_limits") or []:
        if not isinstance(extra, dict):
            continue
        name = extra.get("limit_name") or extra.get("metered_feature") or "其他"
        erl = extra.get("rate_limit") or {}
        for key in ("primary_window", "secondary_window"):
            r = _codex_window_row(erl.get(key), prefix=str(name), minor=True)
            if r:
                r["extra"] = True
                rows.append(r)
    note = ""
    cr = data.get("credits")
    if isinstance(cr, dict) and cr.get("has_credits") and not cr.get("unlimited"):
        try:
            note = "积分 %.0f" % float(cr.get("balance") or 0)
        except (TypeError, ValueError):
            pass
    return rows, str(data.get("plan_type") or ""), note


def _iter_recent_rollouts(home, limit=10):
    root = home / "sessions"
    out = []

    def numeric_dirs(p):
        try:
            ds = [d for d in p.iterdir() if d.is_dir() and d.name.isdigit()]
        except OSError:
            return []
        return sorted(ds, key=lambda d: int(d.name), reverse=True)

    for y in numeric_dirs(root):
        for m in numeric_dirs(y):
            for d in numeric_dirs(m):
                try:
                    files = sorted(d.glob("*.jsonl"), key=lambda f: f.stat().st_mtime, reverse=True)
                except OSError:
                    files = []
                out.extend(files)
                if len(out) >= limit:
                    return out[:limit]
    return out


def _last_rate_limits(path):
    try:
        size = path.stat().st_size
        with open(path, "rb") as f:
            f.seek(max(0, size - 4 * 1024 * 1024))
            chunk = f.read()
    except OSError:
        return None
    for line in reversed(chunk.decode("utf-8", "replace").splitlines()):
        if '"rate_limits"' not in line:
            continue
        try:
            obj = json.loads(line)
        except ValueError:
            continue
        payload = obj.get("payload") if isinstance(obj.get("payload"), dict) else obj
        rl = payload.get("rate_limits")
        if isinstance(rl, dict) and (rl.get("primary") or rl.get("secondary")):
            ts = parse_time(obj.get("timestamp")) or path.stat().st_mtime
            return rl, ts
    return None


def codex_rollout_snapshot(home):
    for f in _iter_recent_rollouts(home):
        got = _last_rate_limits(f)
        if not got:
            continue
        rl, ts = got
        rows = []
        for key in ("primary", "secondary"):
            w = rl.get(key)
            if not isinstance(w, dict) or w.get("used_percent") is None:
                continue
            reset = parse_time(w.get("resets_at"))
            if reset is None and w.get("resets_in_seconds") is not None:
                reset = ts + float(w["resets_in_seconds"])
            rows.append(mkrow(window_label(w.get("window_minutes")), 100.0 - float(w["used_percent"]), reset))
        if rows:
            return rows, str(rl.get("plan_type") or ""), ts
    return None


def fetch_codex(cfg):
    home = codex_home()
    auth = load_json_file(home / "auth.json", None)
    api_err = None
    plan_hint = ""
    if not isinstance(auth, dict):
        api_err = "没找到 ~/.codex/auth.json：先运行 codex 并用 ChatGPT 账号登录"
    else:
        tokens = auth.get("tokens") or {}
        tok = tokens.get("access_token") or tokens.get("accessToken")
        acct = tokens.get("account_id") or tokens.get("accountId")
        idc = jwt_claims(tokens.get("id_token") or "")
        plan_hint = str((idc.get("https://api.openai.com/auth") or {}).get("chatgpt_plan_type") or "")
        if not tok:
            api_err = "当前是 API Key 登录，没有订阅额度" if auth.get("OPENAI_API_KEY") else "auth.json 里没有登录令牌"
        else:
            exp = jwt_claims(tok).get("exp")
            if exp and float(exp) < time.time():
                api_err = "登录令牌已过期：运行一次 codex 会自动续期"
            else:
                headers = {
                    "Authorization": "Bearer " + tok,
                    "Accept": "application/json",
                    "User-Agent": "ai-quota-widget/" + VERSION,
                }
                if acct:
                    headers["ChatGPT-Account-Id"] = acct
                url = codex_base_url(home).rstrip("/") + "/wham/usage"
                try:
                    st, data, hdr = remote_json(url, headers, cfg.get("proxy", ""))
                    if st == 200 and isinstance(data, dict):
                        rows, plan, note = parse_wham_usage(data)
                        if rows:
                            return {"plan": (plan or plan_hint).capitalize(), "rows": rows, "note": note}
                        api_err = "接口没有返回额度窗口"
                    elif st == 401:
                        api_err = "令牌无效：请重新 codex login"
                    elif st == 429:
                        api_err = "查询太频繁"
                    else:
                        api_err = "接口返回 HTTP %s" % st
                except ProviderError as e:
                    api_err = e.msg
    snap = codex_rollout_snapshot(home)
    if snap:
        rows, plan, ts = snap
        note = "本地记录 " + datetime.fromtimestamp(ts).strftime("%H:%M")
        return {"plan": (plan or plan_hint).capitalize(), "rows": rows, "note": note, "warn": api_err}
    raise ProviderError(api_err or "没有可用的额度数据", transient=True)


# --------------------------------------------------------------------------- #
# Antigravity（本地 language server）
# --------------------------------------------------------------------------- #
AG_SERVICE = "/exa.language_server_pb.LanguageServerService/"
AG_META = {"metadata": {"ideName": "antigravity", "extensionName": "antigravity", "ideVersion": "unknown", "locale": "en"}}
LS_RE = re.compile(r"(^|[/\\])language[_-]server(?:[_-][a-z0-9]+)*(?:\.exe)?(?=[\s\"']|$)", re.I)
_ag_endpoints = {}  # pid -> endpoint dict


def _flag(cmd, name):
    m = re.search(re.escape(name) + r"(?:=|\s+)[\"']?([^\s\"']+)", cmd)
    return m.group(1) if m else None


def _is_language_server(low_cmd):
    """只看被执行的程序本身（第 1 个参数，或解释器后的第 2 个），避免把提到 language_server 的其他命令误认。"""
    m = re.match(r'\s*("[^"]+"|\S+)(?:\s+("[^"]+"|\S+))?', low_cmd)
    if not m:
        return False
    first = m.group(1).strip('"')
    if LS_RE.search(first + " "):
        return True
    second = (m.group(2) or "").strip('"')
    interp = re.search(r"(^|[/\\])(python|pythonw|node|bun)[\d.]*(\.exe)?$", first)
    return bool(interp and second and LS_RE.search(second + " "))


def ag_find_processes():
    procs = []
    if IS_WIN:
        ps = (
            "[Console]::OutputEncoding=[Text.Encoding]::UTF8;"
            "Get-CimInstance Win32_Process -Filter \"Name like 'language_server%' or Name like 'antigravity%'\" | "
            "Select-Object ProcessId,Name,CommandLine | ConvertTo-Json -Compress"
        )
        code, out, err = run_cmd(["powershell", "-NoProfile", "-NonInteractive", "-Command", ps], timeout=30)
        dbg("powershell exit=%s, %d bytes, stderr=%r" % (code, len(out), err[:300]))
        try:
            data = json.loads(out) if out.strip() else []
        except ValueError:
            data = []
        if isinstance(data, dict):
            data = [data]
        for p in data:
            try:
                procs.append((int(p.get("ProcessId")), p.get("CommandLine") or p.get("Name") or ""))
            except (TypeError, ValueError):
                pass
    else:
        code, out, _ = run_cmd(["ps", "axww", "-o", "pid=,command="])
        for line in out.splitlines():
            m = re.match(r"\s*(\d+)\s+(.*)$", line)
            if m:
                procs.append((int(m.group(1)), m.group(2)))
    found = []
    def exe_of(cmd):
        m = re.match(r'\s*"([^"]+)"|\s*(\S+)', cmd)
        return ((m.group(1) or m.group(2)) if m else "").lower()

    ag_find_processes.saw_app = any("antigravity" in exe_of(c) for _, c in procs)
    ag_find_processes.saw_ls = False
    ag_find_processes.exe_paths = []
    for pid, cmd in procs:
        low = cmd.lower()
        is_ls = _is_language_server(low)
        if is_ls or "antigravity" in low:
            dbg("process pid=%s language_server=%s antigravity=%s csrf=%s: %s" % (
                pid, is_ls, "antigravity" in low, "--csrf_token" in cmd, re.sub(r"(token[=\s]+)\S+", r"\1***", cmd)[:220]))
        if not is_ls or "antigravity" not in low:
            continue
        ag_find_processes.saw_ls = True
        m = re.match(r'\s*"([^"]+)"|\s*(\S+)', cmd)
        if m:
            ag_find_processes.exe_paths.append(m.group(1) or m.group(2))
        csrf = _flag(cmd, "--csrf_token") or ""  # 新版不再把令牌放在命令行里；仍试一次不带令牌的请求
        found.append(
            {
                "pid": pid,
                "csrf": csrf,
                "ext_port": _flag(cmd, "--extension_server_port"),
                "ext_csrf": _flag(cmd, "--extension_server_csrf_token"),
            }
        )
    return found


def _ports_from_proc(pid):
    inodes = set()
    try:
        for fd in os.listdir("/proc/%d/fd" % pid):
            try:
                link = os.readlink("/proc/%d/fd/%s" % (pid, fd))
            except OSError:
                continue
            if link.startswith("socket:["):
                inodes.add(link[8:-1])
    except OSError:
        return []
    ports = []
    for name in ("tcp", "tcp6"):
        try:
            with open("/proc/%d/net/%s" % (pid, name)) as f:
                next(f, None)
                for line in f:
                    parts = line.split()
                    if len(parts) > 9 and parts[3] == "0A" and parts[9] in inodes:
                        ports.append(int(parts[1].rsplit(":", 1)[1], 16))
        except OSError:
            pass
    return ports


def ag_listening_ports(pid):
    ports = []
    if IS_WIN:
        code, out, _ = run_cmd(["netstat", "-ano", "-p", "TCP"], timeout=15)
        for line in out.splitlines():
            parts = line.split()
            # 监听中的套接字：外部地址为 0.0.0.0:0（状态列可能被本地化，所以不依赖 LISTENING 字样）
            if len(parts) >= 5 and parts[0].upper() == "TCP" and parts[-1] == str(pid) and parts[2] in ("0.0.0.0:0", "[::]:0"):
                try:
                    ports.append(int(parts[1].rsplit(":", 1)[1]))
                except ValueError:
                    pass
    else:
        code, out, _ = run_cmd(["lsof", "-nP", "-iTCP", "-sTCP:LISTEN", "-a", "-p", str(pid), "-Fn"])
        for line in out.splitlines():
            if line.startswith("n") and ":" in line:
                tail = line.rsplit(":", 1)[1]
                if tail.isdigit():
                    ports.append(int(tail))
        if not ports and sys.platform.startswith("linux"):
            ports = _ports_from_proc(pid)
    seen, uniq = set(), []
    for p in ports:
        if p not in seen:
            seen.add(p)
            uniq.append(p)
    return uniq


def ag_call(ep, method, body, timeout=6):
    url = "%s://127.0.0.1:%s%s%s" % (ep["scheme"], ep["port"], AG_SERVICE, method)
    headers = {"Content-Type": "application/json", "Connect-Protocol-Version": "1"}
    if ep.get("csrf"):
        headers["X-Codeium-Csrf-Token"] = ep["csrf"]
    try:
        return http_json(url, "POST", headers=headers, body=body, timeout=timeout, local=True)[:2]
    except Exception as e:  # 端口不对、TLS 握手失败等
        return -1, str(e)


def ag_endpoint(proc):
    cached = _ag_endpoints.get(proc["pid"])
    if cached:
        st, _ = ag_call(cached, "GetUserStatus", AG_META, timeout=4)
        if st == 200:
            return cached
        _ag_endpoints.pop(proc["pid"], None)
    candidates = [{"scheme": "https", "port": p, "csrf": proc["csrf"]} for p in ag_listening_ports(proc["pid"])]
    if proc.get("ext_port"):
        candidates.append({"scheme": "http", "port": proc["ext_port"], "csrf": proc.get("ext_csrf") or proc["csrf"]})
    dbg("pid %s candidate endpoints: %s" % (proc["pid"], ["%s:%s" % (c["scheme"], c["port"]) for c in candidates]))
    for ep in candidates:
        st, data = ag_call(ep, "GetUserStatus", AG_META, timeout=3)
        dbg("  probe %s:%s GetUserStatus -> %s %s" % (ep["scheme"], ep["port"], st, str(data)[:120] if st != 200 else "ok"))
        if st == 200 and isinstance(data, dict):
            ep["summary"] = None  # None = 未知是否支持 RetrieveUserQuotaSummary
            _ag_endpoints[proc["pid"]] = ep
            return ep
    return None


def _ag_pool(name):
    low = (name or "").lower()
    if "gemini" in low:
        return "Gemini"
    if "claude" in low or "gpt" in low:
        return "Claude/GPT"
    return name.strip() if name and name.strip() else "其他"


def _ag_bucket_kind(b):
    vals = [b.get("window")] if b.get("window") else [b.get("bucketId") or b.get("id"), b.get("displayName") or b.get("name")]
    for v in vals:
        s = str(v or "").lower().replace("_", "-").strip()
        if not s:
            continue
        if any(a in s for a in ("5h", "5-hour", "five hour", "five-hour", "session")):
            return "session"
        if "week" in s:
            return "weekly"
    return "other"


def _ag_fraction(obj, has_reset):
    frac = obj.get("remainingFraction")
    if frac is None and isinstance(obj.get("remaining"), dict):
        rem = obj["remaining"]
        frac = rem.get("remainingFraction")
        if frac is None and rem.get("case") == "remainingFraction":
            frac = rem.get("value")
        if frac is None and not rem:
            frac = 0.0
    if frac is None and has_reset:
        frac = 0.0  # proto3 JSON 会省略 0 值：有重置时间却没有剩余比例 = 已用完
    return None if frac is None else float(frac) * 100.0


def ag_parse_summary(d):
    if not isinstance(d, dict):
        return []
    payload = d.get("response") or d.get("summary") or d
    rows = []
    for g in payload.get("groups") or []:
        if not isinstance(g, dict):
            continue
        gname = g.get("displayName") or g.get("name") or ""
        title = gname.strip() if re.search(r"\d", gname) else _ag_pool(gname)
        grank = {"Gemini": 0, "Claude/GPT": 1}.get(title, 2)
        for b in g.get("buckets") or []:
            if not isinstance(b, dict) or b.get("disabled"):
                continue
            reset = parse_time(b.get("resetTime"))
            rem = _ag_fraction(b, reset is not None)
            kind = _ag_bucket_kind(b)
            label = title + " " + {"session": "5小时", "weekly": "本周"}.get(kind, b.get("displayName") or "")
            r = mkrow(label.strip(), rem, reset, minor=(kind == "weekly"))
            r["_rank"] = (grank, {"session": 0, "weekly": 1}.get(kind, 2))
            rows.append(r)
    rows.sort(key=lambda r: r.pop("_rank"))
    # 只有每周额度（没有 5 小时）的分组，精简模式下也要显示
    groups_with_session = {r["label"].rsplit(" ", 1)[0] for r in rows if r["label"].endswith("5小时")}
    for r in rows:
        if r["minor"] and r["label"].rsplit(" ", 1)[0] not in groups_with_session:
            r["minor"] = False
    return rows


def ag_parse_models(configs):
    pools = {}
    for m in configs or []:
        if not isinstance(m, dict) or not isinstance(m.get("quotaInfo"), dict):
            continue
        q = m["quotaInfo"]
        reset = parse_time(q.get("resetTime"))
        rem = _ag_fraction(q, reset is not None)
        if rem is None and reset is None:
            continue
        label = m.get("label") or (m.get("modelOrAlias") or {}).get("model") or "模型"
        pools.setdefault(_ag_pool(label), []).append((label, rem, reset))
    rows = []
    for pool in sorted(pools, key=lambda p: {"Gemini": 0, "Claude/GPT": 1}.get(p, 2)):
        items = pools[pool]
        distinct = {(round(r or 0, 1), int(t or 0)) for _, r, t in items}
        known = [it for it in items if it[1] is not None]
        worst = min(known, key=lambda it: it[1]) if known else items[0]
        if len(distinct) == 1:
            rows.append(mkrow(pool, worst[1], worst[2]))
        else:
            rows.append(mkrow(pool + " 最低", worst[1], worst[2]))
            seen = set()
            for label, rem, reset in sorted(items, key=lambda it: (it[1] is None, it[1])):
                if label in seen:
                    continue
                seen.add(label)
                rows.append(mkrow(label, rem, reset, minor=True))
    return rows


def ag_plan(user_status_resp):
    us = (user_status_resp or {}).get("userStatus") or {}
    info = (us.get("planStatus") or {}).get("planInfo") or {}
    for k in ("planDisplayName", "displayName", "planShortName", "planName", "productName"):
        if info.get(k):
            return str(info[k])
    tier = us.get("userTier") or {}
    return str(tier.get("name") or tier.get("preferredName") or "")


# ---- 方式一：用 Google 账号直接向服务器查（登录一次即可，不需要打开 Antigravity） ----
AG_CONSUMER_CLIENT_ID = "1071006060591-tmhssin2h21lcre235vtolojh4g403ep.apps.googleusercontent.com"
GOOGLE_AUTH_URL = "https://accounts.google.com/o/oauth2/v2/auth"
GOOGLE_TOKEN_URL = "https://oauth2.googleapis.com/token"
GOOGLE_USERINFO_URL = "https://www.googleapis.com/oauth2/v2/userinfo"
GOOGLE_SCOPES = "https://www.googleapis.com/auth/cloud-platform https://www.googleapis.com/auth/userinfo.email"
CLOUDCODE = "https://cloudcode-pa.googleapis.com/v1internal:"
CLOUDCODE_DAILY = "https://daily-cloudcode-pa.googleapis.com/v1internal:"
AG_CLIENT_META = {"ideType": "ANTIGRAVITY", "platform": "PLATFORM_UNSPECIFIED", "pluginType": "GEMINI"}
SECRET_RE = re.compile(rb"GOCSPX-[A-Za-z0-9_-]{28}")


def ag_user_agent():
    plat = "windows" if IS_WIN else ("darwin" if IS_MAC else "linux")
    arch = "arm64" if platform.machine().lower() in ("arm64", "aarch64") else "amd64"
    return "antigravity/hub/2.9.1 %s/%s" % (plat, arch)


def _ag_install_files():
    """可能含有 Antigravity 登录客户端配置的文件：安装目录里的 out/main.js 和语言服务程序。"""
    roots = _ag_install_roots()
    return _ag_scan_roots(roots)


def _ag_install_roots():
    roots = []
    for exe in getattr(ag_find_processes, "exe_paths", []):
        # 从正在运行的语言服务往上找，只取名字里带 antigravity 的那几层（最外层就是安装目录）
        ups = [d for d in list(Path(exe).parents)[:8] if "antigravity" in d.name.lower()]
        if ups:
            roots.append(ups[-1])
    if IS_WIN:
        for env in ("LOCALAPPDATA", "ProgramFiles", "ProgramFiles(x86)"):
            base = os.environ.get(env)
            if base:
                for sub in (Path(base) / "Programs", Path(base)):
                    try:
                        roots += [d for d in sub.iterdir() if "antigravity" in d.name.lower()]
                    except OSError:
                        pass
    elif IS_MAC:
        for apps in (Path("/Applications"), HOME / "Applications"):
            try:
                roots += [d / "Contents" / "Resources" for d in apps.iterdir()
                          if d.suffix == ".app" and "antigravity" in d.name.lower()]
            except OSError:
                pass
    else:
        for base in (Path("/usr/share"), Path("/opt"), HOME / ".local" / "share", HOME / "Applications"):
            try:
                roots += [d for d in base.iterdir() if "antigravity" in d.name.lower()]
            except OSError:
                pass
    if IS_WIN:
        for env in ("LOCALAPPDATA", "APPDATA"):
            base = os.environ.get(env)
            if base:
                try:
                    roots += [d for d in Path(base).iterdir() if "antigravity" in d.name.lower()]
                except OSError:
                    pass
    roots.append(HOME / ".antigravity")
    seen, uniq = set(), []
    for r in roots:
        k = str(r).lower()
        if k not in seen:
            seen.add(k)
            uniq.append(r)
    return uniq


def _ag_scan_roots(roots):
    files, seen = [], set()

    def add(f):
        k = str(f).lower()
        if k not in seen and f.is_file():
            seen.add(k)
            files.append(f)

    for exe in getattr(ag_find_processes, "exe_paths", []):
        add(Path(exe))
    wanted = re.compile(r"^(main\.js|extension\.js|language[_-]server.*|agy(\.exe)?|antigravity[_-]cli.*)$", re.I)
    budget = [20000]  # 最多查看这么多个目录项，防止扫描太久
    for r in roots:
        if not r.is_dir():
            continue
        for dirpath, dirnames, filenames in os.walk(r):
            budget[0] -= len(dirnames) + len(filenames)
            dirnames[:] = [d for d in dirnames if d.lower() not in ("node_modules", "locales", "logs", "cache", "gpucache", "code cache")]
            for fn in filenames:
                if wanted.match(fn):
                    add(Path(dirpath) / fn)
            if budget[0] <= 0 or dirpath.count(os.sep) - str(r).count(os.sep) > 7:
                dirnames[:] = []
    return files[:60]


def _secrets_near_client(data):
    cid = AG_CONSUMER_CLIENT_ID.encode()
    if cid not in data:
        return []
    found = []  # (与 client_id 的距离, secret)：离得最近的最可能是配对的那个
    hits = []
    i = data.find(cid)
    while i >= 0 and len(hits) < 16:
        hits.append(i)
        i = data.find(cid, i + 1)
    for m in SECRET_RE.finditer(data):  # 编译后的程序里 id 和 secret 不一定挨着，所以全文件找
        found.append((min(abs(m.start() - h) for h in hits), m.group().decode("ascii")))
    marker = data.find(b"vs/platform/cloudCode/common/oauthClient.js")
    if marker >= 0:
        for m in SECRET_RE.finditer(data[marker: marker + 4000]):
            found.append((10 ** 9, m.group().decode("ascii")))
    out = []
    for _, sec in sorted(found):
        if sec not in out:
            out.append(sec)
    return out[:8]


def ag_discover_client(cfg):
    """返回 (client_id, [候选 client_secret])。默认从本机安装的 Antigravity 里读取。"""
    if cfg.get("antigravity_client_id") and cfg.get("antigravity_client_secret"):
        return cfg["antigravity_client_id"], [cfg["antigravity_client_secret"]]
    if not getattr(ag_find_processes, "exe_paths", None):
        try:
            ag_find_processes()
        except Exception:
            pass
    files = _ag_install_files()
    dbg("client discovery: %d file(s) to check" % len(files))
    for f in files:
        try:
            data = f.read_bytes()
        except OSError:
            continue
        secs = _secrets_near_client(data)
        dbg("client discovery %s (%d KB, client_id=%s, secrets=%d) -> %d candidate(s)" % (
            f, len(data) // 1024, AG_CONSUMER_CLIENT_ID.encode() in data, len(SECRET_RE.findall(data)), len(secs)))
        if secs:
            return AG_CONSUMER_CLIENT_ID, secs
    return AG_CONSUMER_CLIENT_ID, []


def load_google_creds():
    d = load_json_file(GOOGLE_CREDS_PATH, None)
    return d if isinstance(d, dict) and d.get("refresh_token") else None


def save_google_creds(d):
    save_json_file(GOOGLE_CREDS_PATH, d)
    try:
        os.chmod(GOOGLE_CREDS_PATH, 0o600)
    except OSError:
        pass


def google_sign_in(cfg, open_browser=None, timeout=300):
    """打开浏览器登录 Google（和 Antigravity 用同一个登录客户端），成功后保存到 ~/.ai_quota_widget_google.json。"""
    client_id, secrets_ = ag_discover_client(cfg)
    if not secrets_:
        return False, "没在本机找到 Antigravity 的登录配置。请在终端运行 python quota_widget.py --debug 并把输出发给我"
    state = base64.urlsafe_b64encode(os.urandom(24)).decode("ascii").rstrip("=")
    result = {}

    class Handler(http.server.BaseHTTPRequestHandler):
        def log_message(self, *a):
            pass

        def do_GET(self):
            q = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)
            if q.get("state", [""])[0] == state and ("code" in q or "error" in q):
                result["code"] = q.get("code", [None])[0]
                result["error"] = q.get("error", [None])[0]
                ok = bool(result["code"])
                msg = "登录成功，可以关闭这个页面，回到小组件查看额度。" if ok else "登录没有完成：%s" % result["error"]
            else:
                msg = "等待登录中…"
            body = ("<!doctype html><meta charset=utf-8><title>AI 额度</title>"
                    "<body style='font-family:sans-serif;padding:40px;font-size:18px'>%s</body>" % msg).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

    server = http.server.HTTPServer(("127.0.0.1", 0), Handler)
    server.timeout = 1
    redirect = "http://127.0.0.1:%d/callback" % server.server_address[1]
    url = GOOGLE_AUTH_URL + "?" + urllib.parse.urlencode({
        "client_id": client_id, "redirect_uri": redirect, "response_type": "code", "scope": GOOGLE_SCOPES,
        "access_type": "offline", "prompt": "select_account consent", "state": state})
    (open_browser or webbrowser.open)(url)
    deadline = time.time() + timeout
    try:
        while "code" not in result and time.time() < deadline:
            server.handle_request()
    finally:
        server.server_close()
    if not result.get("code"):
        return False, "Google 登录没有完成" + ("（%s）" % result["error"] if result.get("error") else "（超时）")
    last = ""
    for sec in secrets_:
        try:
            st, d, _ = remote_json(GOOGLE_TOKEN_URL, {"Accept": "application/json"}, cfg.get("proxy", ""), method="POST",
                                   form={"code": result["code"], "client_id": client_id, "client_secret": sec,
                                         "redirect_uri": redirect, "grant_type": "authorization_code"})
        except ProviderError as e:
            return False, "登录时网络出错：%s" % e.msg
        if st == 200 and isinstance(d, dict) and d.get("refresh_token"):
            creds = {"client_id": client_id, "client_secret": sec, "refresh_token": d["refresh_token"],
                     "access_token": d.get("access_token"), "expires_at": time.time() + float(d.get("expires_in") or 0)}
            try:
                st2, ui, _ = remote_json(GOOGLE_USERINFO_URL, {"Authorization": "Bearer " + creds["access_token"]},
                                         cfg.get("proxy", ""))
                if st2 == 200 and isinstance(ui, dict):
                    creds["email"] = ui.get("email") or ""
            except ProviderError:
                pass
            save_google_creds(creds)
            return True, creds.get("email", "")
        last = (d.get("error") if isinstance(d, dict) else str(d)[:80]) or ("HTTP %s" % st)
        if last != "invalid_client":
            break
    return False, "Google 登录失败（%s）" % last


def google_access_token(creds, proxy):
    if creds.get("access_token") and float(creds.get("expires_at") or 0) > time.time() + 60:
        return creds["access_token"]
    st, d, _ = remote_json(GOOGLE_TOKEN_URL, {"Accept": "application/json"}, proxy, method="POST", form={
        "client_id": creds["client_id"], "client_secret": creds["client_secret"],
        "refresh_token": creds["refresh_token"], "grant_type": "refresh_token"})
    if st == 200 and isinstance(d, dict) and d.get("access_token"):
        creds["access_token"] = d["access_token"]
        creds["expires_at"] = time.time() + float(d.get("expires_in") or 3600)
        save_google_creds(creds)
        return creds["access_token"]
    if st in (400, 401) and isinstance(d, dict) and d.get("error") in ("invalid_grant", "unauthorized_client", "invalid_client"):
        raise ProviderError("Google 登录已失效，需要重新登录", action="google_login")
    raise ProviderError("刷新 Google 登录失败（HTTP %s）" % st, transient=True)


def _ag_project(d):
    p = (d or {}).get("cloudaicompanionProject")
    if isinstance(p, dict):
        p = p.get("id") or p.get("projectId")
    return p.strip() if isinstance(p, str) and p.strip() else None


def _ag_remote_plan(ca):
    paid = ca.get("paidTier") or {}
    if paid.get("name") or paid.get("id"):
        return paid.get("name") or "Paid"
    if (ca.get("planInfo") or {}).get("planType"):
        return ca["planInfo"]["planType"]
    cur = ca.get("currentTier") or {}
    return cur.get("name") or {"standard-tier": "Paid", "free-tier": "Free"}.get(cur.get("id"), "")


def fetch_antigravity_remote(cfg, creds):
    proxy = cfg.get("proxy", "")
    tok = google_access_token(creds, proxy)
    headers = {"Authorization": "Bearer " + tok, "Content-Type": "application/json", "User-Agent": ag_user_agent()}

    def post(url, body):
        st, d, _ = remote_json(url, headers, proxy, method="POST", body=body)
        dbg("POST %s -> %s %s" % (url.rsplit(":", 1)[-1], st, str(d)[:160] if st != 200 else "ok"))
        if st == 401:
            creds["access_token"] = None
            save_google_creds(creds)
            raise ProviderError("Google 登录已失效，需要重新登录", action="google_login")
        return st, d if isinstance(d, dict) else {}

    st, ca = post(CLOUDCODE + "loadCodeAssist", {"metadata": AG_CLIENT_META})
    project = creds.get("project_id") or _ag_project(ca)
    if not project and st == 200:
        tier = next((t.get("id") for t in ca.get("allowedTiers") or [] if t.get("isDefault")), None) or "free-tier"
        st2, ob = post(CLOUDCODE + "onboardUser", {"tierId": tier, "metadata": AG_CLIENT_META})
        project = _ag_project(ob.get("response") or {})
    if project and project != creds.get("project_id"):
        creds["project_id"] = project
        save_google_creds(creds)
    body = {"project": project} if project else {}
    rows = []
    st, d = post(CLOUDCODE_DAILY + "retrieveUserQuotaSummary", body)
    if st == 200:
        rows = ag_parse_summary(d)
    if not rows:
        st, d = post(CLOUDCODE + "fetchAvailableModels", body)
        models = d.get("models") or {}
        if isinstance(models, dict):
            rows = ag_parse_models([{"label": m.get("displayName") or m.get("label") or mid, "quotaInfo": m.get("quotaInfo")}
                                    for mid, m in models.items() if isinstance(m, dict)])
    if not rows:
        raise ProviderError("Google 服务器没有返回 Antigravity 额度（HTTP %s）" % st, transient=True)
    return {"plan": _ag_remote_plan(ca), "rows": rows}


# ---- 方式二：问本机正在运行的 Antigravity ----
def fetch_antigravity(cfg):
    creds = load_google_creds()
    remote_err = None
    if creds:
        try:
            return fetch_antigravity_remote(cfg, creds)
        except ProviderError as e:
            if e.action:
                raise
            remote_err = e
    try:
        return fetch_antigravity_local(cfg)
    except ProviderError as e:
        if remote_err:
            raise remote_err
        e.action = "google_login"  # 没登录 Google：提示登录后就不依赖 Antigravity 是否打开
        raise


def fetch_antigravity_local(cfg):
    procs = ag_find_processes()
    if not procs:
        if getattr(ag_find_processes, "saw_app", False):
            raise ProviderError("Antigravity 已打开，但它的语言服务还没启动", transient=True)
        raise ProviderError("Antigravity 没在运行", transient=True)
    last_err = "Antigravity 新版不允许直接读取本地额度"
    for proc in procs:
        ep = ag_endpoint(proc)
        if not ep:
            continue
        rows, plan = [], ""
        if ep.get("summary") is not False:
            st, d = ag_call(ep, "RetrieveUserQuotaSummary", {"forceRefresh": True}, timeout=10)
            if st == 200:
                rows = ag_parse_summary(d)
            if not rows:
                ep["summary"] = False if st in (404, 501) or st == 200 else ep.get("summary")
        st, us = ag_call(ep, "GetUserStatus", AG_META)
        if st == 200 and isinstance(us, dict):
            plan = ag_plan(us)
            if not rows:
                cmc = (us.get("userStatus") or {}).get("cascadeModelConfigData") or {}
                rows = ag_parse_models(cmc.get("clientModelConfigs"))
        if not rows:
            st, d = ag_call(ep, "GetCommandModelConfigs", AG_META)
            if st == 200 and isinstance(d, dict):
                rows = ag_parse_models(d.get("clientModelConfigs"))
        if rows:
            return {"plan": plan, "rows": rows}
        last_err = "本地服务没有返回额度数据"
    raise ProviderError(last_err, transient=True)


PROVIDERS = [
    ("claude", "Claude", fetch_claude),
    ("antigravity", "Antigravity", fetch_antigravity),
    ("codex", "Codex", fetch_codex),
]
PROVIDER_NAMES = {k: n for k, n, _ in PROVIDERS}


# --------------------------------------------------------------------------- #
# 刷新引擎（在后台线程里跑，不卡界面）
# --------------------------------------------------------------------------- #
class Engine:
    def __init__(self, cfg):
        self.cfg = cfg
        self.backoff = {}
        self.last_auto_renew = 0.0
        cache = load_json_file(CACHE_PATH, {})
        self.results = {}
        for key, _, _ in PROVIDERS:
            r = cache.get(key) if isinstance(cache, dict) else None
            if isinstance(r, dict) and r.get("rows"):
                r["stale"] = True
                r["error"] = None
                self.results[key] = r

    def fetch_one(self, key, fn):
        prev = self.results.get(key) or {}
        now = time.time()
        if now < self.backoff.get(key, 0):
            return prev or None
        try:
            try:
                data = fn(self.cfg)
            except ProviderError as e:
                # 用户在菜单里打开了「自动续期」时：让 Claude Code 自己续期，然后重试一次（最多 30 分钟试一次）
                if e.action == "renew_claude" and self.cfg.get("claude_auto_renew") and now - self.last_auto_renew > 1800:
                    self.last_auto_renew = now
                    ok, _ = renew_claude_login()
                    if not ok:
                        raise
                    data = fn(self.cfg)
                else:
                    raise
            res = {
                "plan": data.get("plan") or "",
                "rows": data.get("rows") or [],
                "note": data.get("note") or "",
                "error": data.get("warn") if data.get("note", "").startswith("本地记录") else None,
                "updated": now,
                "stale": False,
                "action": None,
            }
            self.backoff.pop(key, None)
        except ProviderError as e:
            if e.retry_after:
                self.backoff[key] = now + e.retry_after
            res = dict(prev) if prev.get("rows") else {"plan": prev.get("plan", ""), "rows": [], "note": ""}
            res["error"] = e.msg
            res["action"] = e.action
            res["stale"] = bool(res.get("rows"))
        except Exception as e:  # 兜底：任何意外都不应让小组件崩掉
            res = dict(prev) if prev.get("rows") else {"plan": "", "rows": [], "note": ""}
            res["error"] = "%s: %s" % (type(e).__name__, e)
            res["stale"] = bool(res.get("rows"))
        return res

    def refresh_all(self, keys, emit):
        for key, _, fn in PROVIDERS:
            if key in keys:
                res = self.fetch_one(key, fn)
                if res is not None:
                    self.results[key] = res
                    emit(key, res)
        save_json_file(CACHE_PATH, {k: v for k, v in self.results.items() if v.get("rows")})


def demo_results():
    now = time.time()
    return {
        "claude": {"plan": "Max 5x", "note": "", "error": None, "stale": False, "updated": now, "rows": [
            mkrow("5小时", 63, now + 2 * 3600 + 14 * 60), mkrow("本周", 81, now + 3 * 86400 + 5 * 3600),
            dict(mkrow("Sonnet 本周", 92, now + 3 * 86400 + 5 * 3600, True), extra=True)]},
        "antigravity": {"plan": "Google AI Pro", "note": "", "error": None, "stale": False, "updated": now, "rows": [
            mkrow("Gemini 5小时", 100, now + 5 * 3600), mkrow("Gemini 本周", 74, now + 4 * 86400, True),
            mkrow("Claude/GPT 5小时", 12, now + 47 * 60), mkrow("Claude/GPT 本周", 38, now + 4 * 86400, True)]},
        "codex": {"plan": "Plus", "note": "", "error": None, "stale": False, "updated": now, "rows": [
            mkrow("5小时", 41, now + 3 * 3600 + 2 * 60), mkrow("本周", 22, now + 1 * 86400 + 9 * 3600)]},
    }


# --------------------------------------------------------------------------- #
# 开机自启
# --------------------------------------------------------------------------- #
AUTOSTART_NAME = "AIQuotaWidget"


def _launch_cmd():
    exe = sys.executable
    if IS_WIN:
        pw = Path(exe).with_name("pythonw.exe")
        if pw.exists():
            exe = str(pw)
    return [exe, str(Path(__file__).resolve())]


def _mac_plist():
    return HOME / "Library" / "LaunchAgents" / "com.aiquota.widget.plist"


def _linux_desktop():
    return HOME / ".config" / "autostart" / "ai-quota-widget.desktop"


def autostart_enabled():
    if IS_WIN:
        try:
            import winreg

            with winreg.OpenKey(winreg.HKEY_CURRENT_USER, r"Software\Microsoft\Windows\CurrentVersion\Run") as k:
                winreg.QueryValueEx(k, AUTOSTART_NAME)
                return True
        except OSError:
            return False
    return (_mac_plist() if IS_MAC else _linux_desktop()).exists()


def set_autostart(on):
    cmd = _launch_cmd()
    if IS_WIN:
        import winreg

        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, r"Software\Microsoft\Windows\CurrentVersion\Run", 0, winreg.KEY_SET_VALUE) as k:
            if on:
                winreg.SetValueEx(k, AUTOSTART_NAME, 0, winreg.REG_SZ, " ".join('"%s"' % c for c in cmd))
            else:
                try:
                    winreg.DeleteValue(k, AUTOSTART_NAME)
                except OSError:
                    pass
    elif IS_MAC:
        p = _mac_plist()
        if on:
            p.parent.mkdir(parents=True, exist_ok=True)
            with open(p, "wb") as f:
                plistlib.dump({"Label": "com.aiquota.widget", "ProgramArguments": cmd, "RunAtLoad": True}, f)
        elif p.exists():
            p.unlink()
    else:
        p = _linux_desktop()
        if on:
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_text(
                "[Desktop Entry]\nType=Application\nName=AI 额度小组件\nExec=%s\nX-GNOME-Autostart-enabled=true\n"
                % " ".join('"%s"' % c for c in cmd),
                encoding="utf-8",
            )
        elif p.exists():
            p.unlink()


# --------------------------------------------------------------------------- #
# 界面
# --------------------------------------------------------------------------- #
THEMES = {
    "dark": {
        "surface": "#191919", "border": "#303030", "text": "#efefef", "muted": "#9c9c9c",
        "track": "#303030", "badge": "#262626", "hover": "#222222",
        "accent": {"claude": "#e76624", "antigravity": "#338ced", "codex": "#9887ef"},
    },
    "light": {
        "surface": "#ffffff", "border": "#e7e7e7", "text": "#191919", "muted": "#666666",
        "track": "#e7e7e7", "badge": "#f3f3f3", "hover": "#f6f6f6",
        "accent": {"claude": "#f47230", "antigravity": "#257de0", "codex": "#6a4ce2"},
    },
}
STATUS = {"good": "#0aac23", "warning": "#fbb315", "critical": "#dc3c3d"}


# Claude 商标（来自 Simple Icons，CC0 数据；商标归 Anthropic 所有，这里仅用于标识）
CLAUDE_LOGO_PNG = (
    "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"
)
SCRIPT_DIR = Path(__file__).resolve().parent


def _icon_candidates(key):
    """按优先级列出可能的图标文件：用户自己放的 > 本机安装的软件里的图标。"""
    out = []
    for ext in ("png", "ico", "icns", "jpg", "jpeg", "webp"):
        out.append(SCRIPT_DIR / ("icon_%s.%s" % (key, ext)))
    lad = Path(os.environ.get("LOCALAPPDATA", HOME / "AppData" / "Local"))
    if key == "claude":
        if IS_WIN:
            out += [lad / "AnthropicClaude" / "app.ico", lad / "Programs" / "Claude" / "app.ico"]
        if IS_MAC:
            out += sorted((Path("/Applications") / "Claude.app" / "Contents" / "Resources").glob("*.icns"))
    elif key == "codex":
        # VS Code 系编辑器里的 OpenAI（Codex）扩展：读它 package.json 里声明的图标
        for ed in (".vscode", ".vscode-insiders", ".cursor", ".windsurf", ".antigravity", ".kiro", ".trae"):
            try:
                exts = sorted((HOME / ed / "extensions").glob("openai.chatgpt-*"), reverse=True)
            except OSError:
                exts = []
            for d in exts:
                pkg = load_json_file(d / "package.json", {})
                if isinstance(pkg, dict) and pkg.get("icon"):
                    out.append(d / pkg["icon"])
        if IS_WIN:
            for base in (lad / "Programs", lad):
                try:
                    for d in base.iterdir():
                        if "codex" in d.name.lower() or d.name.lower() in ("chatgpt", "openai"):
                            out += sorted(d.glob("*.ico")) + [d / "app.ico"]
                except OSError:
                    pass
        if IS_MAC:
            for app in ("Codex.app", "ChatGPT.app"):
                out += sorted((Path("/Applications") / app / "Contents" / "Resources").glob("*.icns"))
    elif key == "antigravity":
        for r in _ag_install_roots():
            out += [r / "resources" / "app" / "resources" / "win32" / "code_150x150.png",
                    r / "resources" / "app" / "resources" / "linux" / "code.png",
                    r / "app.ico"]
            try:
                out += sorted(r.glob("*.ico")) + sorted(r.glob("*.icns"))
                out += sorted((r / "resources").glob("*.png"))
                out += sorted(x for x in r.glob("*.exe") if "antigravity" in x.name.lower())
            except OSError:
                pass
    if IS_WIN and key == "claude":
        out += [lad / "AnthropicClaude" / "claude.exe"]
    if IS_WIN and key == "codex":
        for base in (lad / "Programs", lad):
            try:
                for d in base.iterdir():
                    if "codex" in d.name.lower():
                        out += sorted(d.glob("*.exe"))
            except OSError:
                pass
    return out


def exe_icon_ico_bytes(path):
    """从 Windows 程序（.exe）的资源里取出图标，拼成 .ico 文件内容。失败返回 None。"""
    import mmap
    import struct
    try:
        with open(path, "rb") as fh:
            data = mmap.mmap(fh.fileno(), 0, access=mmap.ACCESS_READ)
    except (OSError, ValueError):
        return None
    try:
        u = struct.unpack_from
        pe = u("<I", data, 0x3C)[0]
        if data[pe:pe + 4] != b"PE\0\0":
            return None
        nsec, optsz = u("<H", data, pe + 6)[0], u("<H", data, pe + 20)[0]
        opt = pe + 24
        ddir = opt + (96 if u("<H", data, opt)[0] == 0x10B else 112)
        rsrc_rva = u("<I", data, ddir + 16)[0]
        secs = [u("<IIII", data, opt + optsz + i * 40 + 8) for i in range(nsec)]

        def off(rva):
            for vsize, vaddr, rawsize, rawptr in secs:
                if vaddr <= rva < vaddr + max(vsize, rawsize):
                    return rva - vaddr + rawptr
            raise ValueError("rva")

        base = off(rsrc_rva)

        def entries(d):
            n = sum(u("<HH", data, d + 12))
            return [u("<II", data, d + 16 + i * 8) for i in range(n)]

        def leaves(type_id):
            out = {}
            for name, o in entries(base):
                if name == type_id and o & 0x80000000:
                    for nm, o2 in entries(base + (o & 0x7FFFFFFF)):
                        langs = entries(base + (o2 & 0x7FFFFFFF)) if o2 & 0x80000000 else []
                        if langs:
                            rva, size = u("<II", data, base + langs[0][1])
                            out[nm] = (rva, size)
            return out

        icons, groups = leaves(3), leaves(14)
        if not groups:
            return None
        rva, size = sorted(groups.items())[0][1]
        g = data[off(rva): off(rva) + size]
        count = u("<H", g, 4)[0]
        head, body, pos = [], [], 6 + 16 * count
        for i in range(count):
            e = g[6 + i * 14: 6 + i * 14 + 14]
            icon_id = u("<H", e, 12)[0]
            if icon_id not in icons:
                continue
            irva, isize = icons[icon_id]
            blob = data[off(irva): off(irva) + isize]
            head.append(e[:8] + struct.pack("<II", len(blob), pos))
            body.append(blob)
            pos += len(blob)
        if not body:
            return None
        hdr = struct.pack("<HHH", 0, 1, len(body))
        fixed = []  # 偏移量要按实际写入的数量重算
        pos = 6 + 16 * len(body)
        for h, b in zip(head, body):
            fixed.append(h[:12] + struct.pack("<I", pos))
            pos += len(b)
        return hdr + b"".join(fixed) + b"".join(body)
    except (struct.error, ValueError, IndexError):
        return None
    finally:
        data.close()


def find_icon_file(key):
    for f in _icon_candidates(key):
        try:
            if f.is_file() and f.stat().st_size > 0:
                return f
        except OSError:
            pass
    return None


def load_logo_image(key):
    """返回 Pillow RGBA 图片（已裁掉透明边），找不到返回 None。"""
    from PIL import Image
    import io
    f = find_icon_file(key)
    img = None
    if f is not None:
        try:
            if f.suffix.lower() == ".exe":
                raw = exe_icon_ico_bytes(f)
                if not raw:
                    raise ValueError("exe 里没有图标")
                im = Image.open(io.BytesIO(raw))
            else:
                im = Image.open(f)
            if im.format == "ICO" and hasattr(im, "ico"):
                im = im.ico.getimage(max(im.ico.sizes()))
            img = im.convert("RGBA")
            dbg("icon %s <- %s %s" % (key, f, img.size))
        except Exception as e:
            dbg("icon %s: cannot read %s (%s)" % (key, f, e))
            img = None
    if img is None and key == "claude":
        img = Image.open(io.BytesIO(base64.b64decode("".join(CLAUDE_LOGO_PNG)))).convert("RGBA")
    if img is None:
        return None
    box = img.getchannel("A").getbbox()
    img = img.crop(box) if box else img
    return _mono_to_mask(img)


def _mono_to_mask(img):
    """黑白图标（如 ChatGPT/OpenAI）：去掉纯色底，只留图形，标记为 mono，绘制时按主题文字颜色上色。"""
    from PIL import Image, ImageChops
    small = img.resize((64, 64))
    rgb, alpha = small.convert("RGB"), small.getchannel("A")
    sat = small.convert("HSV").getchannel("S")
    opaque_px = [v for v, a in zip(sat.getdata(), alpha.getdata()) if a > 128]
    if not opaque_px or sum(opaque_px) / float(len(opaque_px)) > 25:
        return img  # 彩色图标保持原样
    lum = img.convert("L")
    w, h = img.size
    border = [lum.getpixel((x, y)) for x, y in ((w // 2, 1), (1, h // 2), (w - 2, h // 2), (w // 2, h - 2))]
    a = img.getchannel("A")
    solid_bg = min(a.getpixel((w // 2, 1)), a.getpixel((1, h // 2))) > 200
    if solid_bg:
        mask = lum if sum(border) / 4.0 < 128 else ImageChops.invert(lum)
        mask = ImageChops.multiply(mask, a)
    else:
        mask = a  # 本来就是透明底的单色图形
    box = mask.point(lambda v: 255 if v > 40 else 0).getbbox()
    out = Image.new("RGBA", img.size, (255, 255, 255, 0))
    out.putalpha(mask)
    out = out.crop(box) if box else out
    out.info["mono"] = True
    return out


def _rgb(hexcolor):
    h = hexcolor.lstrip("#")
    return tuple(int(h[i:i + 2], 16) for i in (0, 2, 4))


def status_color(rem):
    if rem >= 50:
        return STATUS["good"]
    if rem >= 20:
        return STATUS["warning"]
    return STATUS["critical"]


class Widget:
    WIDTH = 380

    def __init__(self, demo=False):
        import tkinter as tk
        import tkinter.font as tkfont

        self.tk, self.tkfont = tk, tkfont
        self.demo = demo
        self.cfg = load_config()
        self.engine = Engine(self.cfg)
        if demo:
            self.engine.results = demo_results()
        self.q = queue.Queue()
        self.busy = False
        self.renewing = False
        self.signing_in = False
        self.started = time.time()
        self.last_refresh = 0.0
        self.hover = None
        self.hits = {}
        self.row_boxes = []
        self.drag = None

        if IS_WIN:
            try:
                import ctypes

                ctypes.windll.shcore.SetProcessDpiAwareness(1)
            except Exception:
                pass

        self.root = root = tk.Tk()
        root.report_callback_exception = self._report_callback_exception
        root.withdraw()
        root.title("AI 额度")
        self.scale = 1.0 if IS_MAC else max(1.0, root.winfo_fpixels("1i") / 96.0)
        family = self._pick_family()
        S = self.S
        self.f_title = tkfont.Font(root, family=family, size=-S(14), weight="bold")
        self.f_name = tkfont.Font(root, family=family, size=-S(13), weight="bold")
        self.f_label = tkfont.Font(root, family=family, size=-S(12))
        self.f_pct = tkfont.Font(root, family=family, size=-S(12), weight="bold")
        self.f_small = tkfont.Font(root, family=family, size=-S(11))

        root.overrideredirect(True)
        self.rounded = True
        self.key = None
        try:
            if IS_WIN:
                self.key = "#010203"
                root.config(bg=self.key)
                root.wm_attributes("-transparentcolor", self.key)
            elif IS_MAC:
                root.wm_attributes("-transparent", True)
                root.config(bg="systemTransparent")
                self.key = "systemTransparent"
            else:
                self.rounded = False
        except tk.TclError:
            self.rounded = False
        self.canvas = tk.Canvas(root, width=S(self.WIDTH), height=S(200), highlightthickness=0, bd=0)
        self.canvas.pack(fill="both", expand=True)
        self._apply_window_attrs()

        c = self.canvas
        c.bind("<ButtonPress-1>", self._on_press)
        c.bind("<B1-Motion>", self._on_drag)
        c.bind("<ButtonRelease-1>", self._on_release)
        c.bind("<Double-Button-1>", lambda e: self.refresh(force=True))
        c.bind("<Motion>", self._on_motion)
        c.bind("<Leave>", lambda e: (self._hide_tip(), self._set_hover(None)))
        for seq in (("<Button-2>", "<Button-3>", "<Control-Button-1>") if IS_MAC else ("<Button-3>",)):
            c.bind(seq, self._show_menu)

        self.render()
        self._place_initial()
        root.deiconify()
        root.lift()
        root.after(200, self._poll_queue)
        root.after(300, lambda: self.refresh(force=True))
        root.after(1000, self._tick)

    # ---- helpers ----
    def S(self, v):
        return int(round(v * self.scale))

    def _pick_family(self):
        fams = set(self.tkfont.families(self.root))
        for f in ("Microsoft YaHei UI", "Microsoft YaHei", "PingFang SC", "Hiragino Sans GB", "Noto Sans CJK SC",
                  "Noto Sans SC", "Source Han Sans SC", "WenQuanYi Micro Hei", "WenQuanYi Zen Hei"):
            if f in fams:
                return f
        return "TkDefaultFont"

    @property
    def T(self):
        return THEMES["light" if self.cfg.get("light") else "dark"]

    def _apply_window_attrs(self):
        try:
            self.root.wm_attributes("-topmost", bool(self.cfg.get("topmost")))
        except self.tk.TclError:
            pass
        try:
            self.root.wm_attributes("-alpha", float(self.cfg.get("opacity", 0.95)))
        except (self.tk.TclError, ValueError):
            pass
        self.canvas.config(bg=self.key if self.rounded else self.T["surface"])

    def _place_initial(self):
        self.root.update_idletasks()
        x, y = self.cfg.get("x"), self.cfg.get("y")
        sw, sh = self.root.winfo_screenwidth(), self.root.winfo_screenheight()
        if x is None or y is None or x > sw * 4 or y > sh * 4 or x < -sw * 3 or y < -sh * 3:
            x, y = sw - self.S(self.WIDTH) - self.S(24), self.S(64)
        self.root.geometry("+%d+%d" % (x, y))

    def save_cfg(self):
        if not self.demo:
            save_json_file(CONFIG_PATH, self.cfg)

    def _ellipsis(self, text, font, width):
        if font.measure(text) <= width:
            return text
        while text and font.measure(text + "…") > width:
            text = text[:-1]
        return text + "…"

    def _wrap(self, text, font, width):
        lines, cur = [], ""
        for ch in text:
            if font.measure(cur + ch) > width and cur:
                lines.append(cur)
                cur = ch
            else:
                cur += ch
        if cur:
            lines.append(cur)
        return lines[:3]

    def _round_rect(self, x1, y1, x2, y2, r, **kw):
        pts = [x1 + r, y1, x2 - r, y1, x2, y1, x2, y1 + r, x2, y2 - r, x2, y2,
               x2 - r, y2, x1 + r, y2, x1, y2, x1, y2 - r, x1, y1 + r, x1, y1]
        return self.canvas.create_polygon(pts, smooth=True, **kw)

    # ---- drawing ----
    def render(self):
        if self.cfg.get("mini"):
            return self.render_mini()
        self._hide_tip()
        c, T, S = self.canvas, self.T, self.S
        c.delete("all")
        self.hits, self.row_boxes, self.cells = {}, [], []
        W = S(self.WIDTH)
        pad = S(16)
        now = time.time()
        compact = bool(self.cfg.get("compact"))

        # 标题栏
        y = S(14)
        c.create_text(pad, y + S(9), text="AI 额度", anchor="w", font=self.f_title, fill=T["text"])
        # 关闭 ×
        cx = W - pad - S(6)
        cy = y + S(9)
        r = S(4)
        c.create_line(cx - r, cy - r, cx + r, cy + r, fill=T["muted"], width=max(1, S(1.5)))
        c.create_line(cx - r, cy + r, cx + r, cy - r, fill=T["muted"], width=max(1, S(1.5)))
        self.hits["close"] = (cx - S(10), cy - S(10), cx + S(10), cy + S(10))
        # 刷新 ↻（画出来，不依赖字体）
        rx = cx - S(26)
        rr = S(5.5)
        col = T["text"] if self.busy else T["muted"]
        c.create_arc(rx - rr, cy - rr, rx + rr, cy + rr, start=60, extent=280, style="arc", outline=col, width=max(1, S(1.5)))
        ax, ay = rx + rr * 0.5, cy - rr * 0.87
        c.create_polygon(ax - S(1), ay - S(3.5), ax + S(3.5), ay, ax - S(1), ay + S(3), fill=col, outline=col)
        self.hits["refresh"] = (rx - S(10), cy - S(10), rx + S(10), cy + S(10))
        status = "刷新中…" if self.busy else (
            datetime.fromtimestamp(self.last_refresh).strftime("%H:%M 更新") if self.last_refresh else "")
        c.create_text(rx - S(14), cy, text=status, anchor="e", font=self.f_small, fill=T["muted"])
        y += S(30)

        shown = [k for k, _, _ in PROVIDERS if self.cfg["providers"].get(k, True)]
        # 各列宽度按实际文字自适应，所有工具的进度条左右对齐
        labels = [r["label"] for k in shown for r in (self.engine.results.get(k) or {}).get("rows") or []
                  if not (compact and r.get("minor"))]
        label_x = pad + S(14)
        label_w = min(max([self.f_label.measure(t) for t in labels] + [S(56)]), S(150))
        reset_w = max(self.f_small.measure("30天23时后重置"), self.f_small.measure("12/30 23:59"))
        pct_w = self.f_pct.measure("100%")
        reset_r = W - pad
        pct_r = reset_r - reset_w - S(10)
        bar_x = label_x + label_w + S(10)
        bar_w = max(S(40), pct_r - pct_w - S(10) - bar_x)
        row_h = S(22)
        inner_w = W - label_x - pad
        for i, key in enumerate(shown):
            res = self.engine.results.get(key) or {}
            c.create_line(pad, y, W - pad, y, fill=T["border"])
            y += S(10)
            # 名称行
            mid = y + S(9)
            dr = S(4)
            c.create_oval(pad + S(1), mid - dr, pad + S(1) + 2 * dr, mid + dr, fill=T["accent"][key], outline="")
            name = PROVIDER_NAMES[key]
            c.create_text(label_x, mid, text=name, anchor="w", font=self.f_name, fill=T["text"])
            nx = label_x + self.f_name.measure(name) + S(8)
            plan = res.get("plan") or ""
            if plan:
                plan = self._ellipsis(plan, self.f_small, S(110))
                pw = self.f_small.measure(plan) + S(12)
                self._round_rect(nx, mid - S(9), nx + pw, mid + S(9), S(6), fill=T["badge"], outline=T["border"])
                c.create_text(nx + pw / 2, mid, text=plan, font=self.f_small, fill=T["muted"])
            note = res.get("note") or ""
            if res.get("stale") and res.get("updated"):
                note = "上次 " + datetime.fromtimestamp(res["updated"]).strftime("%m-%d %H:%M")
            if note:
                c.create_text(reset_r, mid, text=note, anchor="e", font=self.f_small, fill=T["muted"])
            y += S(24)

            rows = [r for r in res.get("rows") or [] if not (compact and r.get("minor"))]
            if not res:
                rows = []
                c.create_text(label_x, y + S(8), text="查询中…", anchor="w", font=self.f_small, fill=T["muted"])
                y += S(20)
            for row in rows:
                cy = y + row_h / 2
                hovered = self.hover == (key, row["label"])
                if hovered:
                    self._round_rect(pad - S(4), y, W - pad + S(4), y + row_h, S(6), fill=T["hover"], outline="")
                rem = row.get("remaining")
                reset = row.get("resets_at")
                if reset and reset <= now:
                    rem, reset_txt = 100.0, "已重置"
                elif reset:
                    reset_txt = fmt_abs(reset) if hovered else fmt_left(reset - now)
                else:
                    reset_txt = ""
                c.create_text(label_x, cy, text=self._ellipsis(row["label"], self.f_label, bar_x - label_x - S(8)),
                              anchor="w", font=self.f_label, fill=T["muted"])
                bh = S(6)
                track = "#d4d4d4" if self.cfg.get("light") else "#3d3d3d"  # 底色加深，已用掉的部分才看得出来
                c.create_line(bar_x + bh / 2, cy, bar_x + bar_w - bh / 2, cy, width=bh, capstyle="round", fill=track)
                if rem is not None and rem > 0:
                    # 圆头会多出半个线宽：按「含圆头的总长度 = 进度条宽度 × 百分比」来画，看起来才准确
                    fx = max(bar_x + bh / 2, bar_x + bar_w * rem / 100.0 - bh / 2)
                    c.create_line(bar_x + bh / 2, cy, fx, cy, width=bh, capstyle="round",
                                  fill=self._bar_color(rem, res.get("stale") and res.get("error")))
                pct = "—" if rem is None else "%d%%" % int(round(rem))
                c.create_text(pct_r, cy, text=pct, anchor="e", font=self.f_pct, fill=T["text"])
                c.create_text(reset_r, cy, text=reset_txt, anchor="e", font=self.f_small, fill=T["muted"])
                self.row_boxes.append((y, y + row_h, (key, row["label"])))
                y += row_h
            err = res.get("error")
            if err:
                prefix = "⚠ " if rows else ""
                for line in self._wrap(prefix + err, self.f_small, inner_w):
                    c.create_text(label_x, y + S(8), text=line, anchor="w", font=self.f_small, fill=T["muted"])
                    y += S(17)
            action = res.get("action")
            if action in ("renew_claude", "google_login", "login_claude"):
                y += S(2)
                busy = (self.renewing and "正在让 Claude Code 查询…（约 5–30 秒）") if action == "renew_claude" else \
                       (self._claude_login_waiting() and "已打开 Claude Code：在弹出的窗口里登录，完成后自动更新") \
                       if action == "login_claude" else (self.signing_in and "请在打开的浏览器里登录 Google…")
                if busy:
                    c.create_text(label_x, y + S(8), text=busy, anchor="w", font=self.f_small, fill=T["text"])
                else:
                    link = {"renew_claude": "点此让 Claude Code 查一次 ›", "login_claude": "点此打开 Claude Code 登录 ›"}.get(
                        action, "登录 Google 后不用开 Antigravity 也能看 ›")
                    lw = self.f_small.measure(link)
                    bx1, by1, bx2, by2 = label_x - S(6), y - S(2), label_x + lw + S(6), y + S(18)
                    self._round_rect(bx1, by1, bx2, by2, S(6), fill=T["badge"], outline=T["border"])
                    c.create_text(label_x, y + S(8), text=link, anchor="w", font=self.f_small, fill=T["text"])
                    self.hits[{"renew_claude": "renew", "login_claude": "clogin"}.get(action, "glogin")] = (bx1, by1, bx2, by2)
                y += S(22)
            y += S(8)

        if not shown:
            c.create_text(pad, y + S(10), text="右键菜单里勾选要显示的工具", anchor="w", font=self.f_small, fill=T["muted"])
            y += S(26)
        if not compact:
            y += S(4)
            c.create_text(pad, y + S(6), text="剩余额度 · 右键设置 · 拖动移动 · 悬停看重置时间", anchor="w",
                          font=self.f_small, fill="#5c5c5c" if not self.cfg.get("light") else "#b5b5b5")
            y += S(18)
        H = int(y + S(8))

        if self.rounded:
            bg = self._round_rect(1, 1, W - 2, H - 2, S(14), fill=T["surface"], outline=T["border"])
        else:
            bg = c.create_rectangle(0, 0, W - 1, H - 1, fill=T["surface"], outline=T["border"])
        c.tag_lower(bg)
        c.config(width=W, height=H)
        self.root.geometry("%dx%d" % (W, H))

    # ---- 极简模式：图标 + 圆环 ----
    @staticmethod
    def _effective(row, now):
        rem, reset = row.get("remaining"), row.get("resets_at")
        if reset and reset <= now:
            return 100.0
        return rem

    def _bar_color(self, rem, dim=False):
        if dim:
            return "#9a9a9a" if self.cfg.get("light") else "#6b6b6b"
        return status_color(rem)

    def _rings_for(self, res, now):
        """返回 [外圈(5小时), 内圈(本周)] 的剩余百分比；同类有多行时取最低的那个。"""
        session, weekly = [], []
        for r in res.get("rows") or []:
            rem = self._effective(r, now)
            if rem is None or r.get("extra"):
                continue
            label = r["label"]
            if "本周" in label or "本月" in label or label.endswith("天"):
                weekly.append(rem)
            elif not r.get("minor"):
                session.append(rem)
        rings = []
        if session:
            rings.append(min(session))
        if weekly:
            rings.append(min(weekly))
        return rings

    def _draw_glyph(self, key, cx, cy, r, color):
        c, S = self.canvas, self.S
        w = max(2, r * 0.2)
        if key == "claude":  # 放射状星形
            import math
            for i in range(8):
                a = math.pi * 2 * i / 8 + math.pi / 8
                c.create_line(cx + math.cos(a) * r * 0.18, cy + math.sin(a) * r * 0.18,
                              cx + math.cos(a) * r * 0.78, cy + math.sin(a) * r * 0.78,
                              width=w, capstyle="round", fill=color)
        elif key == "antigravity":  # 向上的拱形
            c.create_line(cx - r * 0.62, cy + r * 0.5, cx, cy - r * 0.55, cx + r * 0.62, cy + r * 0.5,
                          width=w * 1.1, capstyle="round", joinstyle="round", fill=color)
        else:  # 终端提示符 >_
            c.create_line(cx - r * 0.62, cy - r * 0.42, cx - r * 0.12, cy, cx - r * 0.62, cy + r * 0.42,
                          width=w, capstyle="round", joinstyle="round", fill=color)
            c.create_line(cx + r * 0.05, cy + r * 0.45, cx + r * 0.62, cy + r * 0.45, width=w, capstyle="round", fill=color)

    def _logo(self, key):
        cache = self.__dict__.setdefault("_logo_cache", {})
        if key not in cache:
            try:
                cache[key] = load_logo_image(key)
            except Exception as e:
                dbg("logo %s failed: %s" % (key, e))
                cache[key] = None
        return cache[key]

    def _render_cell_pil(self, key, rings, has_data, warn, D, dim=False):
        """用 Pillow 以 4 倍尺寸绘制再缩小，得到平滑（抗锯齿）的圆环和图标。"""
        import math
        from PIL import Image, ImageDraw
        T, ss = self.T, 4
        B = D * ss
        img = Image.new("RGBA", (B, B), _rgb(T["surface"]) + (255,))
        d = ImageDraw.Draw(img)
        rw = max(2.0, 3.0 * self.scale) * ss
        gap = 1.4 * self.scale * ss
        n = 1 if len(rings) == 1 else 2
        c0 = B / 2.0
        radii = [c0 - rw / 2 - ss, c0 - rw * 1.5 - gap - ss]

        def box(rc):
            return [c0 - rc - rw / 2, c0 - rc - rw / 2, c0 + rc + rw / 2, c0 + rc + rw / 2]

        track = _rgb("#d4d4d4" if self.cfg.get("light") else "#3d3d3d")  # 比普通模式深一点，已用掉的部分才看得出来
        for j in range(n):
            d.ellipse(box(radii[j]), outline=track, width=int(rw))
        for j, rem in enumerate(rings[:2]):
            if rem <= 0:
                continue
            rc, col = radii[j], _rgb(self._bar_color(rem, dim))
            ext = 360.0 * rem / 100.0
            if ext >= 359.5:
                d.ellipse(box(rc), outline=col, width=int(rw))
                continue
            # 圆头会让弧线两端各多出半个线宽：把弧线两端各收回这么多，看起来的长度才和百分比一致
            cap = math.degrees((rw / 2) / rc)
            a0, a1 = -90 + cap, -90 + ext - cap
            if a1 > a0:
                d.arc(box(rc), start=a0, end=a1, fill=col, width=int(rw))
            else:
                a0 = a1 = -90 + ext / 2
            for ang in (a0, a1):  # 圆头端点
                a = math.radians(ang)
                px, py = c0 + rc * math.cos(a), c0 + rc * math.sin(a)
                d.ellipse([px - rw / 2, py - rw / 2, px + rw / 2, py + rw / 2], fill=col)
        disc = radii[n - 1] - rw / 2 - gap
        d.ellipse([c0 - disc, c0 - disc, c0 + disc, c0 + disc], fill=_rgb(T["badge"]))
        logo = self._logo(key)
        if logo is not None and logo.info.get("mono"):
            tinted = Image.new("RGBA", logo.size, _rgb(T["text"]) + (255,))
            tinted.putalpha(logo.getchannel("A"))
            tinted.info["mono"] = True
            logo = tinted
        if logo is not None:
            lw, lh = logo.size
            alpha = logo.getchannel("A")
            opaque = (not logo.info.get("mono")) and sum(alpha.histogram()[200:]) / float(lw * lh) > 0.85  # 不透明的方形 App 图标：铺满并裁成圆
            if opaque:
                side = int(disc * 2)
                scale = side / float(min(lw, lh))
            else:
                side = int(disc * 2 * 0.92)
                scale = side / float(max(lw, lh))
            lg = logo.resize((max(1, int(lw * scale)), max(1, int(lh * scale))), Image.LANCZOS)
            if not has_data:
                gray = lg.convert("LA").convert("RGBA")
                gray.putalpha(lg.getchannel("A").point(lambda v: int(v * 0.55)))
                lg = gray
            layer = Image.new("RGBA", (B, B), (0, 0, 0, 0))
            layer.paste(lg, (int(c0 - lg.size[0] / 2), int(c0 - lg.size[1] / 2)), lg)
            if opaque:
                mask = Image.new("L", (B, B), 0)
                ImageDraw.Draw(mask).ellipse([c0 - disc, c0 - disc, c0 + disc, c0 + disc], fill=255)
                layer.putalpha(Image.composite(layer.getchannel("A"), mask, mask))
            img.alpha_composite(layer)
        if warn:
            br = 4.2 * self.scale * ss
            d.ellipse([B - 2 * br - ss, ss, B - ss, 2 * br + ss], fill=_rgb(STATUS["warning"]),
                      outline=_rgb(T["surface"]), width=int(1.5 * self.scale * ss))
        return img.resize((D, D), Image.LANCZOS)

    def render_mini(self):
        c, T, S = self.canvas, self.T, self.S
        c.delete("all")
        self.hits, self.row_boxes, self.cells = {}, [], []
        now = time.time()
        shown = [k for k, _, _ in PROVIDERS if self.cfg["providers"].get(k, True)] or [k for k, _, _ in PROVIDERS]
        D, gap, pad = S(40), S(8), S(8)
        W = pad * 2 + len(shown) * D + (len(shown) - 1) * gap
        H = pad * 2 + D
        try:
            from PIL import ImageTk
            use_pil = True
        except Exception:
            use_pil = False
        imgs = self.__dict__.setdefault("_cell_imgs", {})
        if len(imgs) > 60:
            self._cell_imgs = imgs = {}
        for i, key in enumerate(shown):
            res = self.engine.results.get(key) or {}
            x0 = pad + i * (D + gap)
            cx, cy = x0 + D / 2, pad + D / 2
            rings = self._rings_for(res, now)
            has_data = bool(rings)
            warn = bool(res.get("action") or res.get("error"))
            dim = bool(res.get("stale") and res.get("error"))  # 查询失败、显示的是旧数据：圆环变灰，免得误以为是最新的
            self.cells.append((x0, x0 + D, key))
            if use_pil:
                ck = (key, tuple(int(round(r)) for r in rings), has_data, warn, dim, self.cfg.get("light"), D)
                if ck not in imgs:
                    try:
                        imgs[ck] = ImageTk.PhotoImage(self._render_cell_pil(key, rings, has_data, warn, D, dim))
                    except Exception as e:
                        dbg("pil render failed: %s" % e)
                        use_pil = False
                if use_pil:
                    c.create_image(x0, pad, image=imgs[ck], anchor="nw")
                    if self._logo(key) is None:  # 找不到真实图标时，叠一个简易图形
                        self._draw_glyph(key, cx, cy, D * 0.2, T["accent"][key] if has_data else T["muted"])
                    continue
            # 没装 Pillow 时的退路：直接在画布上画（Windows 上边缘会有锯齿）
            rw = max(2, S(3.5))
            radii = [D / 2 - rw / 2, D / 2 - rw * 1.5 - S(2)]
            for j in range(1 if len(rings) == 1 else 2):
                rr = radii[j]
                c.create_oval(cx - rr, cy - rr, cx + rr, cy + rr, outline=T["track"], width=rw)
            for j, rem in enumerate(rings[:2]):
                rr = radii[j]
                if rem > 0:
                    c.create_arc(cx - rr, cy - rr, cx + rr, cy + rr, start=90, extent=-min(359.9, 360 * rem / 100.0),
                                 style="arc", outline=self._bar_color(rem, dim), width=rw)
            inner = (radii[1] if len(rings) != 1 else radii[0]) - rw / 2 - S(3)
            c.create_oval(cx - inner, cy - inner, cx + inner, cy + inner, fill=T["badge"], outline="")
            self._draw_glyph(key, cx, cy, inner, T["accent"][key] if has_data else T["muted"])
            if warn:
                br = S(4)
                c.create_oval(x0 + D - 2 * br, pad, x0 + D, pad + 2 * br, fill=STATUS["warning"], outline=T["surface"], width=S(1.5))
        bg = self._round_rect(1, 1, W - 2, H - 2, S(14), fill=T["surface"], outline=T["border"]) if self.rounded \
            else c.create_rectangle(0, 0, W - 1, H - 1, fill=T["surface"], outline=T["border"])
        c.tag_lower(bg)
        c.config(width=W, height=H)
        self.root.geometry("%dx%d" % (W, H))
        if self.hover and self.hover[0] == "mini":
            self._show_tip(self.hover[1])

    def _cell_at(self, x):
        for x0, x1, key in getattr(self, "cells", []):
            if x0 <= x <= x1:
                return key
        return None

    def _tip_text(self, key):
        res = self.engine.results.get(key) or {}
        now = time.time()
        lines = [PROVIDER_NAMES[key] + ("  " + res["plan"] if res.get("plan") else "")]
        for r in res.get("rows") or []:
            if r.get("minor") and self.cfg.get("compact"):
                continue
            rem = self._effective(r, now)
            reset = r.get("resets_at")
            when = "已重置" if reset and reset <= now else (fmt_left(reset - now) if reset else "")
            lines.append("%s  %s  %s" % (r["label"], "—" if rem is None else "%d%%" % round(rem), when))
        if res.get("stale") and res.get("updated"):
            lines.append("（上次数据 %s）" % datetime.fromtimestamp(res["updated"]).strftime("%m-%d %H:%M"))
        elif res.get("note"):
            lines.append("（%s）" % res["note"])
        if res.get("error"):
            lines.append(res["error"])
        if res.get("action") == "renew_claude":
            lines.append("→ 点击图标：让 Claude Code 查一次")
        elif res.get("action") == "google_login":
            lines.append("→ 点击图标：登录 Google")
        elif res.get("action") == "login_claude":
            lines.append("→ 已打开 Claude Code：在弹出的窗口里登录" if self._claude_login_waiting()
                         else "→ 点击图标：打开 Claude Code 登录")
        if len(lines) == 1:
            lines.append("查询中…")
        return "\n".join(lines)

    def _show_tip(self, key):
        tk, T = self.tk, self.T
        text = self._tip_text(key)
        if getattr(self, "_tip", None) is None:
            self._tip = tk.Toplevel(self.root)
            self._tip.overrideredirect(True)
            try:
                self._tip.wm_attributes("-topmost", True)
            except tk.TclError:
                pass
            self._tip_label = tk.Label(self._tip, justify="left", font=self.f_small, padx=self.S(10), pady=self.S(8),
                                       bd=1, relief="solid")
            self._tip_label.pack()
        self._tip_label.config(text=text, bg=T["surface"], fg=T["text"], highlightbackground=T["border"])
        self._tip.update_idletasks()
        x0 = next((a for a, b, k in self.cells if k == key), 0)
        tx = self.root.winfo_rootx() + int(x0)
        ty = self.root.winfo_rooty() + self.root.winfo_height() + self.S(6)
        if ty + self._tip.winfo_reqheight() > self.root.winfo_screenheight():
            ty = self.root.winfo_rooty() - self._tip.winfo_reqheight() - self.S(6)
        self._tip.geometry("+%d+%d" % (tx, ty))
        self._tip.deiconify()

    def _hide_tip(self):
        if getattr(self, "_tip", None) is not None:
            self._tip.withdraw()

    # ---- refresh ----
    def refresh(self, force=False):
        if self.demo:
            self.last_refresh = time.time()
            self.render()
            return
        if self.busy:
            return
        keys = {k for k, v in self.cfg["providers"].items() if v}
        if not keys:
            return
        if force and time.time() - _claude_cli["at"] > 120:
            _claude_cli["at"] = 0.0  # 手动刷新：代查结果超过 2 分钟就重新查
        self.busy = True
        self.render()

        def work():
            try:
                self.engine.refresh_all(keys, lambda k, r: self.q.put(("result", k, r)))
            finally:
                self.q.put(("done", None, None))

        threading.Thread(target=work, daemon=True).start()

    def renew_claude(self):
        if self.renewing or self.demo:
            return
        self.renewing = True
        self.render()

        def work():
            ok, msg = renew_claude_login()
            self.q.put(("renewed", "claude", (ok, msg)))

        threading.Thread(target=work, daemon=True).start()

    def _claude_login_waiting(self):
        return time.time() < getattr(self, "fast_until", 0)

    def login_claude(self):
        if self.demo:
            return
        threading.Thread(target=lambda: self.q.put(("clogin", "claude", open_claude_login())), daemon=True).start()

    def google_login(self):
        if self.signing_in or self.demo:
            return
        self.signing_in = True
        self.render()

        def work():
            ok, msg = google_sign_in(self.cfg)
            self.q.put(("glogin", "antigravity", (ok, msg)))

        threading.Thread(target=work, daemon=True).start()

    def google_logout(self):
        try:
            GOOGLE_CREDS_PATH.unlink()
        except OSError:
            pass
        self.refresh(force=True)

    def listen_for_show(self, lock):
        def serve():
            while True:
                try:
                    conn, _ = lock.accept()
                    with conn:
                        if conn.recv(16).startswith(b"show"):
                            self.q.put(("show", None, None))
                except OSError:
                    return

        threading.Thread(target=serve, daemon=True).start()

    def _report_callback_exception(self, exc, val, tb):
        import traceback
        text = "".join(traceback.format_exception(exc, val, tb))
        log_error(text)
        if not getattr(self, "_error_shown", False):  # 只弹一次，避免刷屏
            self._error_shown = True
            from tkinter import messagebox
            messagebox.showerror("AI 额度 出错", "请把这段内容截图发给我：\n\n%s\n（也已保存到 %s）" % (text[-1500:], LOG_PATH))

    def _poll_queue(self):
        changed = False
        try:
            while True:
                kind, key, res = self.q.get_nowait()
                changed = True
                if kind == "show":
                    self._reset_pos()
                    self.root.deiconify()
                    self.root.lift()
                elif kind == "done":
                    self.busy = False
                    self.last_refresh = time.time()
                elif kind == "glogin":
                    self.signing_in = False
                    ok, msg = res
                    if ok:
                        self.root.after(100, lambda: self.refresh(force=True))
                    else:
                        r = dict(self.engine.results.get("antigravity") or {})
                        r["error"] = msg
                        self.engine.results["antigravity"] = r
                elif kind == "renewed":
                    self.renewing = False
                    ok, msg = res
                    if ok:
                        self.engine.backoff.pop("claude", None)
                        self.root.after(100, lambda: self.refresh(force=True))
                    else:
                        r = dict(self.engine.results.get("claude") or {})
                        r["error"], r["action"] = msg, "login_claude"
                        self.engine.results["claude"] = r
                elif kind == "clogin":
                    ok, msg = res
                    r = dict(self.engine.results.get("claude") or {})
                    if ok:
                        self.fast_until = time.time() + 900
                    else:
                        r["error"], r["action"] = msg, None
                        self.engine.results["claude"] = r
        except queue.Empty:
            pass
        if changed:
            self.render()
        self.root.after(200, self._poll_queue)

    def _tick(self):
        interval = max(30, int(self.cfg.get("refresh_seconds") or 120))
        if time.time() - self.started < 300 and any(
                (r or {}).get("error") and not (r or {}).get("action") for r in self.engine.results.values()):
            interval = 30  # 刚开机时网络可能还没好：前 5 分钟出错就 30 秒重试一次
        if time.time() < getattr(self, "fast_until", 0) and (self.engine.results.get("claude") or {}).get("action"):
            interval = 15  # 刚打开 Claude Code 登录：登录完成后尽快显示
        if not self.busy and time.time() - self.last_refresh >= interval:
            self.refresh()
        elif int(time.time()) % 20 == 0:
            self.render()  # 更新倒计时
        self.root.after(1000, self._tick)

    # ---- mouse ----
    def _hit(self, name, e):
        b = self.hits.get(name)
        return b and b[0] <= e.x <= b[2] and b[1] <= e.y <= b[3]

    def _on_press(self, e):
        self.press_at = (e.x_root, e.y_root)
        if any(self._hit(k, e) for k in ("close", "refresh", "renew", "glogin", "clogin")):
            self.drag = None
            return
        self.drag = (e.x_root - self.root.winfo_x(), e.y_root - self.root.winfo_y())

    def _on_drag(self, e):
        if self.drag:
            self.root.geometry("+%d+%d" % (e.x_root - self.drag[0], e.y_root - self.drag[1]))

    def _on_release(self, e):
        moved = abs(e.x_root - getattr(self, "press_at", (e.x_root, 0))[0]) + abs(e.y_root - getattr(self, "press_at", (0, e.y_root))[1])
        if self.cfg.get("mini") and moved < 4:
            self.drag = None
            key = self._cell_at(e.x)
            action = (self.engine.results.get(key) or {}).get("action") if key else None
            if action == "renew_claude":
                self.renew_claude()
            elif action == "google_login":
                self.google_login()
            elif action == "login_claude":
                self.login_claude()
            return
        if self.drag is None:
            if self._hit("close", e):
                self.quit()
            elif self._hit("refresh", e):
                self.refresh(force=True)
            elif self._hit("renew", e):
                self.renew_claude()
            elif self._hit("glogin", e):
                self.google_login()
            elif self._hit("clogin", e):
                self.login_claude()
            return
        self.drag = None
        self.cfg["x"], self.cfg["y"] = self.root.winfo_x(), self.root.winfo_y()
        self.save_cfg()

    def _on_motion(self, e):
        if self.cfg.get("mini"):
            key = self._cell_at(e.x)
            if (("mini", key) if key else None) != self.hover:
                self.hover = ("mini", key) if key else None
                if key:
                    self._show_tip(key)
                else:
                    self._hide_tip()
            res = self.engine.results.get(key) or {} if key else {}
            self.canvas.config(cursor="hand2" if res.get("action") else "")
            return
        hit = None
        for y0, y1, ident in self.row_boxes:
            if y0 <= e.y < y1:
                hit = ident
                break
        self._set_hover(hit)
        cursor = "hand2" if any(self._hit(k, e) for k in ("close", "refresh", "renew", "glogin", "clogin")) else ""
        self.canvas.config(cursor=cursor)

    def _set_hover(self, ident):
        if ident != self.hover:
            self.hover = ident
            self.render()

    # ---- menu ----
    def _show_menu(self, e):
        tk = self.tk
        m = tk.Menu(self.root, tearoff=0)
        m.add_command(label="立即刷新", command=lambda: self.refresh(force=True))
        m.add_separator()
        v_top = tk.BooleanVar(value=bool(self.cfg.get("topmost")))
        v_compact = tk.BooleanVar(value=bool(self.cfg.get("compact")))
        v_light = tk.BooleanVar(value=bool(self.cfg.get("light")))
        v_mini = tk.BooleanVar(value=bool(self.cfg.get("mini")))
        m.add_checkbutton(label="极简模式（只看图标和圆环）", variable=v_mini, command=lambda: self._set("mini", v_mini.get()))
        m.add_checkbutton(label="窗口置顶", variable=v_top, command=lambda: self._set("topmost", v_top.get()))
        m.add_checkbutton(label="精简模式（只看主要额度）", variable=v_compact, command=lambda: self._set("compact", v_compact.get()))
        m.add_checkbutton(label="浅色主题", variable=v_light, command=lambda: self._set("light", v_light.get()))

        sub_op = tk.Menu(m, tearoff=0)
        cur_op = tk.DoubleVar(value=float(self.cfg.get("opacity", 0.95)))
        for val in (1.0, 0.95, 0.9, 0.8, 0.7):
            sub_op.add_radiobutton(label="%d%%" % int(val * 100), value=val, variable=cur_op,
                                   command=lambda v=val: self._set("opacity", v))
        m.add_cascade(label="不透明度", menu=sub_op)

        sub_iv = tk.Menu(m, tearoff=0)
        cur_iv = tk.IntVar(value=int(self.cfg.get("refresh_seconds") or 120))
        for sec, text in ((60, "1 分钟"), (120, "2 分钟"), (300, "5 分钟"), (600, "10 分钟")):
            sub_iv.add_radiobutton(label=text, value=sec, variable=cur_iv, command=lambda s=sec: self._set("refresh_seconds", s))
        m.add_cascade(label="自动刷新间隔", menu=sub_iv)

        sub_pv = tk.Menu(m, tearoff=0)
        self._pvars = []
        for key, name, _ in PROVIDERS:
            v = tk.BooleanVar(value=bool(self.cfg["providers"].get(key, True)))
            self._pvars.append(v)
            sub_pv.add_checkbutton(label=name, variable=v, command=lambda k=key, vv=v: self._set_provider(k, vv.get()))
        m.add_cascade(label="显示哪些", menu=sub_pv)

        gc = load_google_creds()
        if gc:
            m.add_command(label="Antigravity：退出 Google 登录（%s）" % (gc.get("email") or "已登录"), command=self.google_logout)
        else:
            m.add_command(label="Antigravity：登录 Google（之后不用开 Antigravity）", command=self.google_login)
        v_renew = tk.BooleanVar(value=bool(self.cfg.get("claude_auto_renew")))
        m.add_checkbutton(label="读不到 Claude 令牌时让 Claude Code 代查（每次用掉极少量额度）", variable=v_renew,
                          command=lambda: self._set("claude_auto_renew", v_renew.get()))
        v_auto = tk.BooleanVar(value=autostart_enabled())
        m.add_checkbutton(label="开机自动启动", variable=v_auto, command=lambda: self._toggle_autostart(v_auto.get()))
        m.add_command(label="重置位置", command=self._reset_pos)
        m.add_separator()
        m.add_command(label="退出", command=self.quit)
        self._menu_vars = (v_top, v_compact, v_light, v_mini, cur_op, cur_iv, v_renew, v_auto)
        try:
            m.tk_popup(e.x_root, e.y_root)
        finally:
            m.grab_release()

    def _set(self, k, v):
        self.cfg[k] = v
        self.hover = None
        self._hide_tip()
        self.save_cfg()
        self._apply_window_attrs()
        self.render()

    def _set_provider(self, k, v):
        self.cfg["providers"][k] = v
        self.save_cfg()
        self.render()
        if v:
            self.refresh(force=True)

    def _toggle_autostart(self, on):
        try:
            set_autostart(on)
        except Exception as e:
            from tkinter import messagebox

            messagebox.showerror("AI 额度", "设置开机自启失败：%s" % e)

    def _reset_pos(self):
        self.cfg["x"] = self.cfg["y"] = None
        self.save_cfg()
        self._place_initial()

    def quit(self):
        self.save_cfg()
        self.root.destroy()

    def run(self):
        self.root.mainloop()


# --------------------------------------------------------------------------- #
# 命令行
# --------------------------------------------------------------------------- #
def print_once():
    cfg = load_config()
    engine = Engine(cfg)
    now = time.time()
    for key, name, fn in PROVIDERS:
        res = engine.fetch_one(key, fn) or {}
        print("== %s %s" % (name, res.get("plan") or ""))
        for r in res.get("rows") or []:
            v = 100.0 if r.get("resets_at") and r["resets_at"] <= now else r["remaining"]
            rem = "—" if v is None else "%5.1f%%" % v
            reset = fmt_left(r["resets_at"] - now) if r.get("resets_at") else ""
            print("   %-18s 剩余 %s  %s" % (r["label"], rem, reset))
        if res.get("stale") and res.get("updated"):
            print("   (上次数据 %s)" % datetime.fromtimestamp(res["updated"]).strftime("%m-%d %H:%M"))
        elif res.get("note"):
            print("   (%s)" % res["note"])
        if res.get("error"):
            print("   ! %s" % res["error"])
    print()


def log_error(text):
    try:
        with open(LOG_PATH, "a", encoding="utf-8") as f:
            f.write("[%s] v%s %s\n%s\n" % (datetime.now().strftime("%Y-%m-%d %H:%M:%S"), VERSION, sys.platform, text))
    except OSError:
        pass


def show_error_box(title, text):
    """用 pythonw/pyw 启动时没有控制台，错误只能弹窗显示。"""
    try:
        import tkinter as tk
        from tkinter import messagebox
        r = tk.Tk()
        r.withdraw()
        messagebox.showerror(title, text)
        r.destroy()
    except Exception:
        pass


def main():
    args = sys.argv[1:]
    if "--version" in args:
        print(VERSION)
        return
    if "--google-login" in args:
        print("正在打开浏览器登录 Google…")
        ok, msg = google_sign_in(load_config(), open_browser=lambda u: (print(u), webbrowser.open(u)))
        print("登录成功 %s" % msg if ok else msg)
        return
    if "--once" in args or "--debug" in args:
        global DEBUG
        DEBUG = "--debug" in args
        print_once()
        if DEBUG:
            print("---- 诊断信息 ----")
            print("系统: %s  Python: %s" % (sys.platform, sys.version.split()[0]))
            print("claude 命令: %s" % (find_claude_cli() or "未找到"))
            co = load_claude_credentials()
            print("Claude 登录文件: %s" % (("有令牌，%s" % ("已过期" if claude_expired(co) else "未过期")) if co
                                         else claude_cred_problem()))
            exe = find_claude_cli()
            if exe:
                vcode, vout, _ = run_cmd([exe, "--version"], timeout=30)
                print("Claude Code 版本: %s" % (vout.strip() or "读不到（退出码 %s）" % vcode))
                stt = claude_auth_status(exe) or {}
                print("Claude Code 自己的登录状态: loggedIn=%s authMethod=%s" % (stt.get("loggedIn"), stt.get("authMethod")))
            cid, secs = ag_discover_client(load_config())
            print("Antigravity 登录配置: %s" % ("找到 %d 个候选" % len(secs) if secs else "未找到"))
            try:
                import PIL
                print("Pillow: %s（极简模式图标平滑显示）" % PIL.__version__)
            except Exception:
                print("Pillow: 未安装（极简模式会退回简易图形；安装：python -m pip install pillow）")
            for k in ("claude", "antigravity", "codex"):
                f = find_icon_file(k)
                print("图标 %s: %s" % (k, f if f else ("内置商标" if k == "claude" else "未找到，使用简易图形")))
            for line in DEBUG_LOG:
                print(line)
        return
    demo = "--demo" in args
    lock = None
    if not demo:
        lock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        try:
            lock.bind(("127.0.0.1", LOCK_PORT))
            lock.listen(4)
        except OSError:
            lock.close()
            # 已经有一个在运行：让它回到屏幕右上角并显示出来（它可能跑到屏幕外或被挡住了）
            try:
                with socket.create_connection(("127.0.0.1", LOCK_PORT), timeout=3) as c:
                    c.sendall(b"show")
                print("小组件已经在运行，已把它移回屏幕右上角。")
            except OSError:
                show_error_box("AI 额度", "小组件好像已经在运行，但联系不上它。\n"
                                         "请在任务管理器里结束 pythonw.exe / pyw.exe 后重新打开。")
            return
    try:
        import tkinter  # noqa: F401
    except ImportError:
        print("缺少 tkinter。macOS Homebrew 用户请运行：brew install python-tk；"
              "Linux 请安装 python3-tk；Windows 请用 python.org 的安装包（默认带 tkinter）。")
        sys.exit(1)
    try:
        w = Widget(demo=demo)
        if lock:
            w.listen_for_show(lock)
        w.run()
    except KeyboardInterrupt:
        pass
    except Exception:
        import traceback
        tb = traceback.format_exc()
        log_error(tb)
        show_error_box("AI 额度 启动失败", "出错了，请把这段内容截图发给我：\n\n%s\n（也已保存到 %s）" % (tb[-1500:], LOG_PATH))
    finally:
        if lock:
            lock.close()


if __name__ == "__main__":
    main()
