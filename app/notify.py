"""通知渠道：Telegram / 邮件 / Webhook / Bark（iOS）。

文案由 shift 模块统一构造（HTML + 纯文本双版本），这里只负责把消息送出去。
多渠道并发派发且共用 HTTP 连接池，所有渠道失败只记日志，绝不阻塞换班主流程。
"""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
import json
import logging
import re
import smtplib
import ssl
import threading
from dataclasses import dataclass, field
from email.header import Header
from email.mime.text import MIMEText
from email.utils import formataddr, formatdate
from typing import Any
from urllib.parse import urlparse

import requests
from requests.adapters import HTTPAdapter

from . import settings

log = logging.getLogger("cdt-guard.notify")

_ORIG_POST = requests.post
_ORIG_GET = requests.get
_ORIG_REQUEST = requests.request
_session_lock = threading.Lock()
_shared_session: requests.Session | None = None


def _http_session() -> requests.Session:
    """复用 TCP/TLS 连接池的共享 Session，减少 Telegram / Bark / Webhook 推送握手延迟。"""
    global _shared_session
    if _shared_session is not None:
        return _shared_session
    with _session_lock:
        if _shared_session is None:
            sess = requests.Session()
            adapter = HTTPAdapter(pool_connections=8, pool_maxsize=16)
            sess.mount("https://", adapter)
            sess.mount("http://", adapter)
            _shared_session = sess
        return _shared_session


def _http_post(url: str, **kwargs: Any) -> requests.Response:
    if requests.post is not _ORIG_POST:
        return requests.post(url, **kwargs)
    return _http_session().post(url, **kwargs)


def _http_get(url: str, **kwargs: Any) -> requests.Response:
    if requests.get is not _ORIG_GET:
        return requests.get(url, **kwargs)
    return _http_session().get(url, **kwargs)


def _http_request(method: str, url: str, **kwargs: Any) -> requests.Response:
    if requests.request is not _ORIG_REQUEST:
        return requests.request(method, url, **kwargs)
    return _http_session().request(method, url, **kwargs)


@dataclass
class Message:
    kind: str
    title: str
    html: str
    text: str
    fields: dict[str, Any] = field(default_factory=dict)


def _cfg(config: dict[str, str]) -> dict[str, str]:
    return config


def parse_bark_target(server: str, raw_key: str) -> tuple[str, str]:
    """解析 Bark 服务端地址与 Device Key，容忍用户直接粘贴完整推送 URL。

    支持两种填法：
      1) server="https://api.day.app", key="AbCdEf123"
      2) 直接把 Bark App 复制的完整地址 "https://bark.example.com/AbCdEf123/" 贴进 key 或 server
    """
    srv = (server or "").strip().rstrip("/")
    key = (raw_key or "").strip().strip("/")

    if key.startswith(("http://", "https://")):
        parsed = urlparse(key)
        parts = [p for p in parsed.path.split("/") if p]
        if parts:
            extracted_key = parts[0]
            extracted_srv = f"{parsed.scheme}://{parsed.netloc}"
            return extracted_srv, extracted_key

    if not key and srv.startswith(("http://", "https://")):
        parsed = urlparse(srv)
        parts = [p for p in parsed.path.split("/") if p]
        if parts:
            return f"{parsed.scheme}://{parsed.netloc}", parts[0]

    return (srv or "https://api.day.app"), key


def enabled_channels(config: dict[str, str]) -> list[str]:
    channels: list[str] = []
    if config.get("notify_tg_enabled") == "1" and config.get("notify_tg_token") and config.get(
        "notify_tg_chat_id"
    ):
        channels.append("telegram")
    if (
        config.get("notify_mail_enabled") == "1"
        and config.get("notify_mail_host")
        and config.get("notify_mail_to")
    ):
        channels.append("email")
    if config.get("notify_wh_enabled") == "1" and config.get("notify_wh_url"):
        channels.append("webhook")
    if config.get("notify_bark_enabled") == "1":
        _, bark_key = parse_bark_target(
            config.get("notify_bark_server", ""), config.get("notify_bark_key", "")
        )
        if bark_key:
            channels.append("bark")
    return channels


# 对外展示 / 写日志前先把凭据抹掉：requests 的连接类异常会带完整 URL，
# Telegram token 或 Bark device key 可能出现在 URL 里，直接 str(exc) 会泄露敏感信息。
_SECRET_KEYS = (
    "notify_tg_token",
    "notify_tg_proxy",
    "notify_mail_password",
    "notify_mail_username",
    "notify_wh_url",
    "notify_wh_headers",
    "notify_bark_key",
    "ddns_cf_token",
    "ddns_cf_key",
    "ddns_ali_sk",
    "probe_password",
    "probe_cookie",
    "probe_headers",
)
_BOT_PATH_RE = re.compile(r"(/bot)[^/\s]+", re.IGNORECASE)


def safe_error(exc: Exception | str, config: dict[str, str] | None = None) -> str:
    """抹掉异常原文里的敏感值，但保留可读的失败原因。"""
    text = str(exc)
    cfg = config or {}
    for key in _SECRET_KEYS:
        value = str(cfg.get(key) or "").strip()
        if len(value) >= 4:
            text = text.replace(value, "***")
    # Bark 整串 URL 粘贴进 key 时，同时抹掉其中的 device_key 段
    _, bark_key = parse_bark_target(cfg.get("notify_bark_server", ""), cfg.get("notify_bark_key", ""))
    if len(bark_key) >= 4:
        text = text.replace(bark_key, "***")
    text = _BOT_PATH_RE.sub(r"\1***", text)
    return text[:300]


def send_all(config: dict[str, str], message: Message) -> dict[str, str]:
    """并发向所有已启用渠道派发通知，返回 {渠道: 结果}。单一渠道超时不会阻塞其余渠道。"""
    channels = enabled_channels(config)
    if not channels:
        return {}

    def _deliver(channel: str) -> tuple[str, str]:
        try:
            send(config, channel, message)
            return channel, "ok"
        except Exception as exc:  # noqa: BLE001 - 通知失败不能影响主流程
            safe = safe_error(exc, config)
            log.warning("通知发送失败 channel=%s error=%s", channel, safe)
            return channel, f"failed: {safe}"

    if len(channels) == 1:
        ch, res = _deliver(channels[0])
        return {ch: res}

    results: dict[str, str] = {}
    with ThreadPoolExecutor(max_workers=len(channels), thread_name_prefix="cdt-notify") as pool:
        futures = [pool.submit(_deliver, ch) for ch in channels]
        for fut in futures:
            ch, res = fut.result()
            results[ch] = res
    return results


def result_text(results: dict[str, str], what: str = "通知") -> str:
    """把 send_all 的返回值翻成一句写进事件进度的话。"""
    failed = [channel for channel, state in results.items() if state != "ok"]
    if failed:
        return f"{what}发送失败：{'、'.join(failed)}"
    if not results:
        return ""
    return f"{what}已发送"


def note_notify(event_id: int, results: dict[str, str], what: str = "通知") -> None:
    """把发送结果写成事件的最后一条进度。没渠道 / 没有事件时不做任何事。"""
    from . import repo  # 延迟导入，避免模块级循环依赖

    text = result_text(results, what)
    if not text or not event_id:
        return
    repo.add_event_progress(int(event_id), text)


def send(config: dict[str, str], channel: str, message: Message) -> None:
    if channel == "telegram":
        _send_telegram(config, message)
    elif channel == "email":
        _send_email(config, message)
    elif channel == "webhook":
        _send_webhook(config, message)
    elif channel == "bark":
        _send_bark(config, message)
    else:
        raise ValueError(f"未知通知渠道 {channel}")


# --------------------------------------------------------------------------
# Telegram
# --------------------------------------------------------------------------

TG_LIMIT = 4000

_TAG_RE = re.compile(r"<[^>]+>")


def _strip_tags(text: str) -> str:
    return _TAG_RE.sub("", text)


def _clip(text: str, limit: int) -> str:
    """按行截断：直接切字符串会把 <b> / <code> 切成两半，Telegram 就会 400。"""
    if len(text) <= limit:
        return text
    kept: list[str] = []
    size = 0
    for line in text.split("\n"):
        if size + len(line) + 1 > limit - 20:
            break
        kept.append(line)
        size += len(line) + 1
    return "\n".join(kept) + "\n…（内容过长已截断）"


def _proxies(proxy: str) -> dict[str, str] | None:
    proxy = (proxy or "").strip()
    if not proxy:
        return None
    return {"http": proxy, "https": proxy}


def _send_telegram(config: dict[str, str], message: Message) -> None:
    token = config.get("notify_tg_token", "")
    chat_id = config.get("notify_tg_chat_id", "")
    if not token or not chat_id:
        raise ValueError("Telegram token 或 chat_id 未配置")

    api_base = (config.get("notify_tg_api_base") or "").strip().rstrip("/")
    if api_base:
        if not api_base.startswith(("http://", "https://")):
            raise ValueError("Telegram 反代地址必须以 http:// 或 https:// 开头")
    else:
        api_base = "https://api.telegram.org"

    url = f"{api_base}/bot{token}/sendMessage"
    payload = {
        "chat_id": chat_id,
        "text": _clip(message.html, TG_LIMIT),
        "parse_mode": "HTML",
        "disable_web_page_preview": True,
    }
    last_error: Exception | None = None
    for attempt in range(3):
        try:
            response = _http_post(
                url,
                json=payload,
                timeout=settings.HTTP_TIMEOUT,
                proxies=_proxies(config.get("notify_tg_proxy", "")),
            )
            if response.status_code == 200:
                return
            last_error = RuntimeError(f"HTTP {response.status_code}: {response.text[:200]}")
            if response.status_code == 400 and payload.get("parse_mode"):
                payload = {
                    **payload,
                    "text": _strip_tags(payload["text"]),
                }
                payload.pop("parse_mode", None)
                continue
            if 400 <= response.status_code < 500:
                break
        except Exception as exc:  # noqa: BLE001
            last_error = exc
        if attempt < 2:
            import time as _time

            _time.sleep(2)
    raise RuntimeError(f"Telegram 推送失败：{last_error}")


# --------------------------------------------------------------------------
# Bark（iOS 推送，官方 JSON API v2：POST {server}/push）
# --------------------------------------------------------------------------

BARK_LIMIT = 3500
_BARK_LEVELS = {"active", "timeSensitive", "passive", "critical"}
_URGENT_KINDS = {
    "breaker",
    "limit_stop",
    "error",
    "balance_breaker",
    "balance_limit",
    "balance_error",
    "probe_burst",
    "probe_assist_stop",
}
_RULE_RE = re.compile(r"^[─━\-]{6,}$")


def format_bark_body(message: Message) -> str:
    """为 Bark（iOS 锁屏/通知中心）生成精炼无冗余的正文：去重标题行、收起长横线。"""
    raw = str(message.fields.get("body_text") or "").strip()
    if not raw:
        raw = (message.text or _strip_tags(message.html) or message.title).strip()
    lines: list[str] = []
    for line in raw.replace("\r\n", "\n").splitlines():
        stripped = line.strip()
        if not stripped:
            continue
        if _RULE_RE.match(stripped):
            lines.append("")
            continue
        # 将双空格键值行收敛为紧凑「键：值」，避免 iPhone 窄屏折行
        compact = re.sub(r"^(\S{2,4})\s{2,}(.+)$", r"\1：\2", stripped)
        lines.append(compact)
    body = "\n".join(lines).strip()
    body = re.sub(r"\n{3,}", "\n\n", body)
    return _clip(body or message.title, BARK_LIMIT)


def _send_bark(config: dict[str, str], message: Message) -> None:
    server, device_key = parse_bark_target(
        config.get("notify_bark_server", ""), config.get("notify_bark_key", "")
    )
    if not device_key:
        raise ValueError("Bark Device Key 未配置")
    if not server.startswith(("http://", "https://")):
        raise ValueError("Bark 服务端地址必须以 http:// 或 https:// 开头")

    title = message.title.strip() or settings.BRAND
    if not title.startswith(("CDT", settings.BRAND)):
        title = f"{settings.BRAND} · {title}"

    body_text = format_bark_body(message)
    level = (config.get("notify_bark_level") or "auto").strip()
    if level == "auto":
        level = "timeSensitive" if message.kind in _URGENT_KINDS else "active"
    elif level not in _BARK_LEVELS:
        level = "active"

    payload: dict[str, Any] = {
        "device_key": device_key,
        "title": title,
        "body": body_text,
        "group": (config.get("notify_bark_group") or settings.BRAND).strip(),
        "level": level,
    }
    sound = (config.get("notify_bark_sound") or "").strip()
    if sound:
        payload["sound"] = sound
    icon = (config.get("notify_bark_icon") or "").strip()
    if icon and icon.startswith(("http://", "https://")):
        payload["icon"] = icon

    url = f"{server.rstrip('/')}/push"
    last_error: Exception | None = None
    for attempt in range(3):
        try:
            response = _http_post(url, json=payload, timeout=settings.HTTP_TIMEOUT)
            if response.status_code == 200:
                try:
                    data = response.json()
                    if isinstance(data, dict) and data.get("code") not in (None, 200):
                        raise RuntimeError(
                            f"Bark 返回异常 code={data.get('code')}: {data.get('message') or ''}"
                        )
                except ValueError:
                    pass
                return
            last_error = RuntimeError(f"HTTP {response.status_code}: {response.text[:200]}")
            if 400 <= response.status_code < 500:
                break
        except Exception as exc:  # noqa: BLE001
            last_error = exc
        if attempt < 2:
            import time as _time

            _time.sleep(1.5)
    raise RuntimeError(f"Bark 推送失败：{last_error}")


# --------------------------------------------------------------------------
# 邮件
# --------------------------------------------------------------------------

_EMAIL_ACCENT = {
    "ok": ("#5F8A52", "#EDF4EB", "正常"),
    "warn": ("#C8623F", "#FBF0EC", "注意"),
    "danger": ("#C53B3B", "#FCEEEE", "紧急"),
    "info": ("#4F7EA6", "#EEF3F8", "简报"),
}


def render_email_html(message: Message) -> str:
    """渲染与 WebUI 一致的「墨池 · Claude」暖宣纸编辑风 HTML 邮件卡片。"""
    import html as _html

    tone = str(message.fields.get("tone") or "")
    if tone not in _EMAIL_ACCENT:
        if message.kind in _URGENT_KINDS:
            tone = "danger"
        elif "warn" in message.kind or "failover" in message.kind or "error" in message.kind:
            tone = "warn"
        elif message.kind in ("daily_report", "test"):
            tone = "info"
        else:
            tone = "ok"
    accent, pill_bg, default_badge = _EMAIL_ACCENT[tone]
    badge = _html.escape(str(message.fields.get("badge") or default_badge))
    title_text = _html.escape(message.title or settings.BRAND)

    raw_body = str(message.fields.get("body_html") or message.html or "").replace("\r\n", "\n").strip()
    # 把细线分隔符转成真正的 HTML 发丝横线，连续键值行收敛为标准 <table> 严格左缘对齐
    sections: list[str] = []
    kv_buf: list[tuple[str, str]] = []

    def _flush_kv() -> None:
        if not kv_buf:
            return
        rows_html = "".join(
            "<tr>"
            '<td style="width:46px;padding:2px 12px 2px 0;font-size:12.5px;line-height:1.7;'
            f'color:#7D776E;white-space:nowrap;vertical-align:baseline;">{k}</td>'
            '<td style="padding:2px 0;font-size:12.5px;line-height:1.7;color:#262523;'
            f'font-variant-numeric:tabular-nums;vertical-align:baseline;">{v}</td>'
            "</tr>"
            for k, v in kv_buf
        )
        sections.append(
            f'<table role="presentation" width="100%" cellspacing="0" cellpadding="0" '
            f'style="border-collapse:collapse;margin:3px 0;">{rows_html}</table>'
        )
        kv_buf.clear()

    for line in raw_body.splitlines():
        if _RULE_RE.match(line.strip()):
            _flush_kv()
            sections.append(
                '<div style="height:1px;background:#E6E1D8;margin:12px 0;"></div>'
            )
            continue
        styled = line.replace(
            "<code>",
            '<code style="font-family:ui-monospace,SFMono-Regular,Menlo,Consolas,monospace;'
            'font-size:12px;color:#262523;background:#EFECE6;padding:1px 5px;margin-left:-5px;'
            'border-radius:4px;">',
        )
        if styled.startswith("  "):
            parts = re.split(r"\s{2,}", styled.strip(), maxsplit=1)
            if len(parts) == 2:
                kv_buf.append((parts[0], parts[1]))
                continue
        _flush_kv()
        sections.append(
            f'<div style="font-size:13px;line-height:1.7;color:#262523;margin:2px 0;">{styled or "&nbsp;"}</div>'
        )
    _flush_kv()

    content_html = "\n".join(sections)
    brand_esc = _html.escape(settings.BRAND)

    return (
        '<!doctype html><html lang="zh-CN"><body style="margin:0;padding:24px 16px;background:#F5F4F1;'
        "font-family:-apple-system,BlinkMacSystemFont,'SF Pro Text','Segoe UI','PingFang SC',"
        '\'Microsoft YaHei\',sans-serif;color:#262523;">'
        '<table role="presentation" width="100%" cellspacing="0" cellpadding="0">'
        '<tr><td align="center">'
        '<div style="max-width:560px;width:100%;text-align:left;background:#FDFCFA;'
        'border:1px solid #E3DFD7;border-radius:14px;overflow:hidden;">'
        f'<div style="height:3px;background:{accent};"></div>'
        '<div style="padding:14px 20px;border-bottom:1px solid #ECE8E1;background:#FAF8F4;">'
        f'<span style="display:inline-block;width:8px;height:8px;border-radius:50%;background:{accent};'
        'vertical-align:middle;margin-right:8px;"></span>'
        f'<span style="font-size:12.5px;font-weight:600;color:#262523;letter-spacing:-0.01em;">{brand_esc}</span>'
        f'<span style="float:right;font-size:11px;font-weight:600;color:{accent};background:{pill_bg};'
        f'padding:2px 8px;border-radius:999px;">{badge}</span>'
        "</div>"
        '<div style="padding:18px 20px 20px;">'
        f'<div style="font-size:16px;font-weight:650;color:#1D1C1A;letter-spacing:-0.02em;margin:0 0 12px;">{title_text}</div>'
        f"{content_html}"
        "</div>"
        '<div style="padding:11px 20px;border-top:1px solid #ECE8E1;background:#FAF8F4;'
        'font-size:11.5px;color:#8A8379;">'
        f"由 {brand_esc} 自动巡检推送 · 可在面板「系统设置 → 通知」调整规则"
        "</div>"
        "</div>"
        "</td></tr></table></body></html>"
    )


def _email_html(message: Message) -> str:
    return render_email_html(message)


def _send_email(config: dict[str, str], message: Message) -> None:
    host = config.get("notify_mail_host", "")
    port = int(config.get("notify_mail_port") or 465)
    username = config.get("notify_mail_username", "")
    password = config.get("notify_mail_password", "")
    recipient = config.get("notify_mail_to", "")
    security = (config.get("notify_mail_security") or "ssl").lower()

    mime = MIMEText(_email_html(message), "html", "utf-8")
    subject = message.title
    if not subject.startswith(settings.BRAND):
        subject = f"{settings.BRAND} · {subject}"
    mime["Subject"] = Header(subject, "utf-8")
    mime["From"] = formataddr((str(Header(settings.BRAND, "utf-8")), username or recipient))
    mime["To"] = recipient
    mime["Date"] = formatdate(localtime=True)

    context = ssl.create_default_context()
    if security == "ssl" or port == 465:
        server = smtplib.SMTP_SSL(host, port, timeout=settings.HTTP_TIMEOUT, context=context)
    else:
        server = smtplib.SMTP(host, port, timeout=settings.HTTP_TIMEOUT)
        if security in ("tls", "starttls"):
            server.starttls(context=context)
    try:
        if password:
            server.login(username, password)
        server.sendmail(username or recipient, [recipient], mime.as_string())
    finally:
        try:
            server.quit()
        except Exception:
            pass


# --------------------------------------------------------------------------
# Webhook
# --------------------------------------------------------------------------

def _json_inner(value: str) -> str:
    return json.dumps(str(value), ensure_ascii=False)[1:-1]


def _send_webhook(config: dict[str, str], message: Message) -> None:
    url = config.get("notify_wh_url", "")
    method = (config.get("notify_wh_method") or "POST").upper()
    headers = {"Content-Type": "application/json"}
    raw_headers = config.get("notify_wh_headers", "")
    if raw_headers:
        try:
            headers.update(json.loads(raw_headers))
        except Exception:
            log.warning("Webhook 自定义 headers 不是合法 JSON，已忽略")

    body = config.get("notify_wh_body", "")
    if not body:
        body = json.dumps(
            {
                "title": message.title,
                "text": message.text,
                "kind": message.kind,
                "tone": message.fields.get("tone") or "info",
                "summary": message.fields.get("summary") or "",
            },
            ensure_ascii=False,
        )
    else:
        body = (
            body.replace("{title}", _json_inner(message.title))
            .replace("{text}", _json_inner(message.text))
            .replace("{kind}", _json_inner(message.kind))
        )

    if method == "GET":
        response = _http_get(url, headers=headers, timeout=settings.HTTP_TIMEOUT)
    else:
        response = _http_request(
            method, url, headers=headers, data=body.encode(), timeout=settings.HTTP_TIMEOUT
        )
    if response.status_code >= 300:
        raise RuntimeError(f"Webhook 返回 HTTP {response.status_code}")
