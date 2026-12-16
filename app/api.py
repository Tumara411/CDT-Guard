"""HTTP API。"""

from __future__ import annotations

import calendar
import datetime as dt
import ipaddress
import json
import logging
import math
import os
import threading
import time
from typing import Any

from fastapi import Depends, FastAPI, HTTPException, Request
from fastapi.responses import JSONResponse, PlainTextResponse

from . import aliyun, balance, billing, ddns, dns, fuse, guard, keepalive, messages, notify, owners, probe, readiness, repo, security, settings
from .keepalive import keepalive_window
from .owners import _hhmm_to_minutes, _timezone, active_members, actual_duty
from .shift import (
    PHASE_BREAKER,
    PHASE_DRAINING,
    PHASE_ERROR,
    PHASE_FAILOVER,
    PHASE_LIMIT_STOP,
    PHASE_MANUAL,
    PHASE_PREWARMING,
    PHASE_ROLLED_BACK,
    PHASE_SETTLED,
    PHASE_SWITCHING,
    TRANSIENT_STATUS,
    current_member_index,
    engine,
    member_span_label,
    next_switch_at,
)

log = logging.getLogger("cdt-guard.api")

# 心跳接口 5 秒探针叠加缓存，避免双机/多机心跳并发反复全量重算 overview_snapshot
_FUSE_OV_CACHE_LOCK = threading.Lock()
_FUSE_OV_CACHE: dict[str, Any] = {"ts": 0.0, "overlays": {}}

PHASE_LABELS = {
    PHASE_PREWARMING: "预热中",
    PHASE_SWITCHING: "换班中",
    PHASE_DRAINING: "排空中",
    PHASE_SETTLED: "已就绪",
    PHASE_FAILOVER: "故障转移",
    PHASE_MANUAL: "手动换班",
    PHASE_ROLLED_BACK: "已回滚",
    PHASE_BREAKER: "熔断停机",
    PHASE_LIMIT_STOP: "流量超限停机",
    PHASE_ERROR: "异常",
    "pending": "待执行",
}

# 换班组徽章：说「此刻真实状态」，而不是上一轮写进库的阶段。
# 手动把当班关掉、换班还没落地、被抢占正在拉起，界面上都要如实显示。
GROUP_STATES = {
    "scheduled": "正常排班中",
    "prewarming": "预热中",
    "switching": "换班中",
    "draining": "排空中",
    "failover": "故障转移中",
    "manual": "手动换班中",
    "rolled_back": "已回滚",
    "recovering": "恢复中",
    "breaker": "已熔断停机",
    "limit_stop": "已超限停机",
    "error": "换班异常",
    "disabled": "已停用",
    "idle": "待排班",
    "unknown": "状态未知",
}


def group_state(
    group: dict[str, Any],
    run: dict[str, Any],
    picked: tuple[dict[str, Any], int] | None,
    members: list[dict[str, Any]],
    servers: dict[int, dict[str, Any]],
) -> str:
    """按「实际状态 vs 排班表」判当前状态，供界面徽章使用。

    优先级：停用 / 待排班 / 异常 / 熔断 → 状态未知 → 换班或恢复中 →
    故障转移或手动换班（整段班次都算）→ 正常排班中。
    下次正常换班会开新班次（新的 run），手动 / 故障转移的标记随之清零。
    """
    if not group.get("enabled"):
        return "disabled"
    if not picked or len(members) < 2:
        return "idle"

    phase = str(run.get("phase") or "")
    if phase == PHASE_ERROR:
        return "error"
    if phase == PHASE_BREAKER:
        return "breaker"
    # 超限停机不等于熔断：熔断是全组都没法接、全部停掉；这里只是当班自己超了阈值。
    # 分开报，否则界面说「已熔断」、事件说「当班流量超限停机」，两个结论打架。
    if phase == PHASE_LIMIT_STOP:
        return "limit_stop"
    if phase == PHASE_DRAINING:
        return "draining"
    if phase == PHASE_PREWARMING:
        return "prewarming"

    duty_id = int(picked[0]["server_id"])
    duty = servers.get(duty_id) or {}
    duty_status = str(duty.get("instance_status") or "")
    if not duty_status:
        return "unknown"

    # 覆盖来源：故障转移 / 手动换班 / 回滚会在整段班次里换掉当班，颜色据此走
    override = (
        "failover"
        if run.get("failover")
        else ("rolled_back" if phase == PHASE_ROLLED_BACK else ("manual" if run.get("manual") else ""))
    )

    if duty_status in TRANSIENT_STATUS:
        return override or "switching"
    if duty_status != "Running":
        # 该跑却没跑：被抢占或被手动关机，引擎正拉起
        return "recovering"
    prewarm_id = int(run.get("prewarm_server_id") or 0)
    unknown_member = False
    for member in members:
        other_id = int(member["server_id"])
        if other_id == duty_id:
            continue
        other = servers.get(other_id) or {}
        other_status = str(other.get("instance_status") or "")
        if other_id == prewarm_id and (other_status == "Running" or other_status in TRANSIENT_STATUS):
            return "prewarming"
        if other_status == "Running" or other_status in TRANSIENT_STATUS:
            # 非当班还有在跑或正在停：换班还没到位
            return override or "switching"
        if not other_status:
            unknown_member = True
    if unknown_member:
        # 有成员状态还没读到：不知道它停没停，不能报「正常排班中」
        return "unknown"
    return override or "scheduled"


# 配置变更事件里给人看的字段名，避免把 ddns_cf_token 这种内部键直接甩到界面上
SETTING_LABELS = {
    "guard_preset": "护盾模式",
    "timezone": "时区",
    "traffic_threshold_pct": "流量阈值",
    "traffic_warn_pct": "流量预警线",
    "force_stop_on_limit": "超限强制停机",
    "balance_warn_cny": "低余额预警(CNY)",
    "balance_warn_usd": "低余额预警(USD)",
    "cost_warn_cny": "账单预算预警(CNY)",
    "cost_warn_usd": "账单预算预警(USD)",
    "reconcile_interval": "同步间隔",
    "reconcile_offset": "巡检起始秒",
    "daily_report_enabled": "每日汇总",
    "daily_report_time": "汇总时间",
    "notify_on_shift": "联合换班通知",
    "notify_on_balance": "流量均衡通知",
    "notify_on_balance_error": "流量均衡异常通知",
    "notify_on_failover": "故障转移通知",
    "notify_on_recovery": "抢占恢复通知",
    "notify_on_breaker": "全局熔断通知（全部成员）",
    "notify_on_limit_stop": "超限停机通知（单台）",
    "notify_on_error": "异常通知",
    "notify_on_keepalive": "保活通知",
    "notify_on_warn": "预警通知",
    "ddns_enabled": "DDNS 开关",
    "ddns_provider": "DDNS 服务商",
    "ddns_cf_auth_mode": "DDNS 认证方式",
    "ddns_cf_email": "DDNS 账号",
    "ddns_cf_token": "DDNS Token",
    "ddns_cf_key": "DDNS Global Key",
    "ddns_ali_ak": "阿里云 DNS AK",
    "ddns_ali_sk": "阿里云 DNS SK",
    "ddns_auto_create": "DDNS 自动创建记录",
    "ddns_zone_id": "Zone ID",
    "ddns_record": "默认域名",
    "ddns_records": "DDNS 记录名",
    "ddns_ttl": "TTL",
    "ddns_proxied": "CDN 代理",
    "billing_enabled": "费用查询",
    "billing_interval": "费用查询间隔",
    "notify_tg_enabled": "Telegram 开关",
    "notify_tg_token": "Telegram Token",
    "notify_tg_chat_id": "Telegram Chat",
    "notify_tg_proxy": "Telegram 代理",
    "notify_tg_api_base": "Telegram 反代地址",
    "notify_wh_enabled": "Webhook 开关",
    "notify_wh_url": "Webhook 地址",
    "notify_wh_method": "Webhook 方法",
    "notify_wh_body": "Webhook 请求体",
    "notify_wh_headers": "Webhook 请求头",
    "notify_bark_enabled": "Bark 开关",
    "notify_bark_server": "Bark 服务端",
    "notify_bark_key": "Bark Device Key",
    "notify_bark_group": "Bark 分组",
    "notify_bark_sound": "Bark 铃声",
    "notify_bark_level": "Bark 通知级别",
    "notify_bark_icon": "Bark 图标",
    "probe_enabled": "Monitor 探针开关",
    "probe_url": "Monitor Hub 地址",
    "probe_auth_mode": "探针认证方式",
    "probe_password": "探针应急密码",
    "probe_cookie": "探针会话 Cookie",
    "probe_headers": "探针自定义请求头",
    "probe_poll_interval": "探针轮询间隔",
    "probe_auto_match": "探针自动匹配",
    "probe_burst_mbps": "突发带宽告警阈值",
    "probe_burst_seconds": "突发带宽持续秒数",
    "probe_assist_stop": "探针辅助预停机",
    "probe_adaptive_poll": "动态变频校准 CDT",
    "probe_ping_hours": "延迟色块窗口",
    "admin_username": "用户名",
    "admin_password": "登录密码",
}

# 内部状态键不算「本次改动」，别让它们出现在事件摘要里
SETTING_LABELS_SKIP = {"session_epoch", "initialized"}


def _setting_labels(keys: list[str]) -> str:
    keys = [key for key in keys if key not in SETTING_LABELS_SKIP]
    names = [SETTING_LABELS.get(key, key) for key in sorted(keys)]
    if len(names) > 8:
        return "、".join(names[:8]) + f" 等 {len(names)} 项"
    return "、".join(names)


def _config_from_draft(payload: dict[str, Any]) -> dict[str, str]:
    """把前端设置表单草稿转成 config dict，供「测试连接」使用。

    测试要用当前表单里填的值，而不是已保存的旧配置；但敏感字段（token / key /
    密码）在表单里留空表示「不修改」，这时回退到已保存的真实值，否则测试会误报未配置。
    """
    saved = repo.get_settings()
    cfg: dict[str, str] = dict(saved)

    def put(key: str, value: Any) -> None:
        if value is not None:
            cfg[key] = str(value)

    def put_bool(key: str, value: Any) -> None:
        if value is not None:
            cfg[key] = "1" if value else "0"

    put("timezone", payload.get("timezone"))
    put("traffic_threshold_pct", payload.get("traffic_threshold_pct"))
    put("reconcile_interval", payload.get("reconcile_interval"))
    put_bool("billing_enabled", payload.get("billing_enabled"))
    put_bool("daily_report_enabled", payload.get("daily_report_enabled"))
    put("daily_report_time", payload.get("daily_report_time"))
    for key in (
        "notify_on_shift",
        "notify_on_failover",
        "notify_on_balance",
        "notify_on_recovery",
        "notify_on_breaker",
        "notify_on_limit_stop",
        "notify_on_error",
        "notify_on_keepalive",
    ):
        put_bool(key, payload.get(key))

    ddns = payload.get("ddns") or {}
    if ddns:
        put_bool("ddns_enabled", ddns.get("enabled"))
        put("ddns_provider", ddns.get("provider"))
        put("ddns_cf_auth_mode", ddns.get("cf_auth_mode"))
        put("ddns_cf_email", ddns.get("cf_email"))
        put("ddns_zone_id", ddns.get("zone_id"))
        put("ddns_ali_ak", ddns.get("ali_ak"))
        put_bool("ddns_auto_create", ddns.get("auto_create"))
        put("ddns_ttl", ddns.get("ttl"))
        put_bool("ddns_proxied", ddns.get("proxied"))
        # 敏感字段：草稿有值就用草稿，留空回退已保存值
        if ddns.get("cf_token"):
            cfg["ddns_cf_token"] = str(ddns["cf_token"])
        if ddns.get("cf_key"):
            cfg["ddns_cf_key"] = str(ddns["cf_key"])
        if ddns.get("ali_sk"):
            cfg["ddns_ali_sk"] = str(ddns["ali_sk"])

    tg = payload.get("telegram") or {}
    if tg:
        put_bool("notify_tg_enabled", tg.get("enabled"))
        put("notify_tg_chat_id", tg.get("chat_id"))
        put("notify_tg_proxy", tg.get("proxy"))
        put("notify_tg_api_base", tg.get("api_base"))
        if tg.get("token"):
            cfg["notify_tg_token"] = str(tg["token"])

    wh = payload.get("webhook") or {}
    if wh:
        put_bool("notify_wh_enabled", wh.get("enabled"))
        put("notify_wh_url", wh.get("url"))
        put("notify_wh_method", wh.get("method"))
        put("notify_wh_body", wh.get("body"))
        if wh.get("headers"):
            cfg["notify_wh_headers"] = str(wh["headers"])

    bark = payload.get("bark") or {}
    if bark:
        put_bool("notify_bark_enabled", bark.get("enabled"))
        put("notify_bark_server", bark.get("server"))
        put("notify_bark_group", bark.get("group"))
        put("notify_bark_sound", bark.get("sound"))
        put("notify_bark_level", bark.get("level"))
        put("notify_bark_icon", bark.get("icon"))
        if bark.get("key"):
            cfg["notify_bark_key"] = str(bark["key"])

    pr = payload.get("probe") or {}
    if pr:
        put_bool("probe_enabled", pr.get("enabled"))
        put("probe_url", pr.get("url"))
        put("probe_auth_mode", pr.get("auth_mode"))
        put("probe_poll_interval", pr.get("poll_interval"))
        put_bool("probe_auto_match", pr.get("auto_match"))
        put("probe_burst_mbps", pr.get("burst_mbps"))
        put("probe_burst_seconds", pr.get("burst_seconds"))
        put_bool("probe_assist_stop", pr.get("assist_stop"))
        put_bool("probe_adaptive_poll", pr.get("adaptive_poll"))
        put("probe_ping_hours", pr.get("ping_hours"))
        if pr.get("password"):
            cfg["probe_password"] = str(pr["password"])
        if pr.get("cookie"):
            cfg["probe_cookie"] = str(pr["cookie"])
        if pr.get("headers"):
            cfg["probe_headers"] = str(pr["headers"])

    return cfg

_login_failures: dict[str, list[float]] = {}
_login_lock = threading.Lock()
LOGIN_WINDOW = 300
LOGIN_MAX_FAILURES = 8
# 副桶（X-Forwarded-For 那一把）的阈值倍数：伪造来源 IP 的人只能打满自己编的桶，
# 共用的网关桶要累积到 8×8 次才锁，足够挡住爆破又不至于误伤同一出口的正常用户。
_LOGIN_BACKUP_FACTOR = 8

# 概览页的事件窗口：一次最多给这么多条。前端先露 8 条，
# 剩下的点「显示更多事件」再展开，不用每次翻页都重新请求。
OVERVIEW_EVENT_LIMIT = 20


# --------------------------------------------------------------------------
# 鉴权
# --------------------------------------------------------------------------

def _is_initialized() -> bool:
    return repo.get_setting("initialized") == "1"


def _session_epoch() -> int:
    try:
        return int(repo.get_setting("session_epoch") or 0)
    except Exception:
        return 0


def _current_user(request: Request) -> str | None:
    token = request.cookies.get(settings.SESSION_COOKIE, "")
    user = security.read_session(token, _session_epoch())
    if not user:
        return None
    # 退出登录过的那张票据即使被翻出来也不认：会话本身无状态，光删 cookie
    # 吊销不了，票据在 14 天有效期内仍然能用。
    try:
        if repo.is_session_revoked(security.session_id(token)):
            return None
    except Exception:  # noqa: BLE001
        # 黑名单查不到就保守拒绝（fail-closed）。签名本身虽然验过了，但「查不到
        # 吊销名单」意味着无法排除这是一张已注销/被盗的票据 —— 放行等于让退出登录
        # 在这段时间里形同虚设。库真锁住了，其它接口本来也用不了，让人重登一次
        # 比静默放行安全。
        log.warning("会话黑名单查询失败，本次请求按未登录处理", exc_info=True)
        return None
    return user


def _bearer_token(request: Request) -> str:
    auth = request.headers.get("authorization", "").strip()
    if auth.lower().startswith("bearer "):
        return auth[7:].strip()
    return ""


def _auth_context(request: Request) -> tuple[str | None, str, bool]:
    """解析当前请求身份，返回 (user, scope, is_api_token)。"""
    user = _current_user(request)
    if user:
        return user, "admin", False
    bearer = _bearer_token(request)
    if bearer and repo.verify_fuse_token(bearer):
        return "fuse:readonly", "readonly", True
    return None, "", False


def require_admin(request: Request) -> str:
    user, scope, is_token = _auth_context(request)
    if not user:
        raise HTTPException(status_code=401, detail="未登录")
    if is_token and scope == "readonly" and request.method not in ("GET", "HEAD", "OPTIONS"):
        raise HTTPException(status_code=403, detail="只读 Token 无权执行修改操作")
    return user


def require_full_admin(request: Request) -> str:
    """高危接口（保险丝 Token 轮换与脚本生成）强制要求管理员会话，拒绝只读 Token。"""
    user, scope, _ = _auth_context(request)
    if not user:
        raise HTTPException(status_code=401, detail="未登录")
    if scope != "admin":
        raise HTTPException(status_code=403, detail="需要管理员权限")
    return user


def require_csrf(request: Request) -> None:
    if request.method in ("GET", "HEAD", "OPTIONS"):
        return
    # 使用 Bearer API Token 认证时不存在浏览器自动携带 Cookie 的 CSRF 风险
    if _bearer_token(request) and not request.cookies.get(settings.SESSION_COOKIE):
        return
    cookie = request.cookies.get(settings.CSRF_COOKIE, "")
    header = request.headers.get("x-cdt-csrf", "")
    if not cookie or cookie != header:
        raise HTTPException(status_code=403, detail="CSRF 校验失败")


def _error(status: int, code: str, message: str) -> JSONResponse:
    return JSONResponse(status_code=status, content={"error": {"code": code, "message": message}})


# --------------------------------------------------------------------------
# 序列化
# --------------------------------------------------------------------------

def _as_int(value: Any, label: str) -> int:
    """把前端传来的值转整数，转不动就报一句人话。

    直接 int() 时用户看到的是 `invalid literal for int() with base 10: 'abc'`，
    这种 Python 原文不该出现在界面提示里。
    """
    try:
        return int(value)
    except (TypeError, ValueError):
        raise ValueError(f"{label}应为整数") from None


def _fmt_minute(minute: int) -> str:
    return "24:00" if minute >= 1440 else f"{minute // 60:02d}:{minute % 60:02d}"


def _member_labels(members: list[dict[str, Any]]) -> dict[int, str]:
    labels: dict[int, str] = {}
    for member in members:
        server_id = int(member.get("server_id") or 0)
        if not server_id or server_id in labels:
            continue
        server = repo.get_server(server_id)
        labels[server_id] = str((server or {}).get("label") or f"#{server_id}")
    return labels


def _validate_timetable_coverage(members: list[dict[str, Any]]) -> None:
    """时刻表必须把一天盖满，且任何一分钟只归一台。

    引擎是「按成员登记顺序取第一个命中」：重叠时后写的那段被静默吃掉，空档时
    兜底给第一台 —— 界面上画的表和引擎实际跑的表不是一回事，还一声不吭。这类
    配置错误只能靠保存时拦住，宁可不保存，也不让它悄悄跑一台不相干的机器。
    """
    spans: list[tuple[int, int]] = []
    for member in members:
        start = _hhmm_to_minutes(member.get("start_time"))
        end = _hhmm_to_minutes(member.get("end_time"))
        if start < 0 or end < 0:
            return  # 格式非法，交给 repo.upsert_group 统一报「格式应为 HH:MM」
        spans.append((start, end))

    labels = _member_labels(members)
    texts = [
        (labels.get(int(m.get("server_id") or 0), ""), str(m.get("start_time") or ""), str(m.get("end_time") or ""))
        for m in members
    ]

    owner = [-1] * 1440
    for index, (start, end) in enumerate(spans):
        if start == end:
            raise ValueError(f"「{texts[index][0]}」的起止时刻不能相同")
        # 排班表就是一天 0–24 点之内切分，不支持跨天：结束 00:00 是「到午夜」，
        # 其余「结束早于开始」的写法（18:00–06:00）一律拒绝，免得同一份配置
        # 在面板、通知、引擎三处含义不一致。
        if end < start and end != 0:
            raise ValueError(
                f"「{texts[index][0]}」{texts[index][1]}–{texts[index][2]} 的结束时刻早于"
                "开始时刻；排班按一天 0–24 点分，到午夜请把结束填成 24:00"
            )
        ranges = [(start, 1440), (0, end)] if end < start else [(start, end)]
        for lo, hi in ranges:
            for minute in range(lo, hi):
                if owner[minute] >= 0:
                    other = owner[minute]
                    raise ValueError(
                        f"「{texts[index][0]}」{texts[index][1]}–{texts[index][2]} 与"
                        f"「{texts[other][0]}」{texts[other][1]}–{texts[other][2]}"
                        f" 在 {_fmt_minute(minute)} 重叠，同一时刻只能有一台当班"
                    )
                owner[minute] = index

    minute = 0
    while minute < 1440:
        if owner[minute] >= 0:
            minute += 1
            continue
        begin = minute
        while minute < 1440 and owner[minute] < 0:
            minute += 1
        raise ValueError(
            f"排班表在 {_fmt_minute(begin)}–{_fmt_minute(minute)} 没有安排当班，"
            "一天 24 小时要刚好分完"
        )


def _validate_group_timetable(payload: dict[str, Any]) -> None:
    """时刻表只有「全组都填」和「全组都不填」两种合法状态，填了就必须能盖满一天。

    只填一部分时引擎的 _is_timetable_group 会判定「没用时刻表」，静默退回
    按小时轮换，界面上却还显示着时刻 —— 宁可拒绝保存，也不让它悄悄降级。
    """
    all_members = [m for m in (payload.get("members") or []) if isinstance(m, dict)]
    # 24:00 是「到午夜」的自然写法，等价于 00:00（跨天区间的终点）。
    # 在建校验之前就归一化掉，引擎和仓储那边只认 00:00 一种写法。
    for member in all_members:
        if str(member.get("end_time") or "").strip() == "24:00":
            member["end_time"] = "00:00"
    members = [m for m in all_members if m.get("enabled", True)]
    filled = [
        m
        for m in members
        if str(m.get("start_time") or "").strip() and str(m.get("end_time") or "").strip()
    ]
    if filled and len(filled) != len(members):
        raise ValueError("要么每台成员都填起止时刻，要么全部留空（按班次时长轮换）")
    if filled:
        _validate_timetable_coverage(members)


def _keepalive_window(payload: dict[str, Any]) -> tuple[str, str, int, int]:
    """解析并校验单机保活的运行窗口，返回 (start_time, end_time, start_day, end_day)。

    两个维度都只允许「全空（不限）」或「成对」：

    - 时段在 24 小时循环上理解：结束晚于开始 = 当天内；结束早于开始 = 跨天到次日
      （「20:00–06:00」即今天 20 点跑到次日 6 点）；结束填 00:00 且开始非零按老
      习惯表示「到当天 24:00」；起止相同 = 正好 24 小时整，等于不限（前端会提示）。
    - 日期必须在同一个月内（1 ≤ start ≤ end ≤ 31，不跨月）：每个月天数不同，
      跨月边界没法用两个固定数字表达。

    只填一半（比如只填开始时刻）当错误处理，不做静默兜底 —— 静默兜底的结果是
    界面显示着时段、引擎却当没配，这种「表里不一」最难排查。
    """
    start_raw = str(payload.get("start_time") or "").strip()
    end_raw = str(payload.get("end_time") or "").strip()
    if end_raw == "24:00":
        end_raw = "00:00"
    if bool(start_raw) != bool(end_raw):
        raise ValueError("运行时段的起止时刻要成对填写，或都留空（全天）")
    if start_raw:
        if not repo.is_hhmm(start_raw) or not repo.is_hhmm(end_raw):
            raise ValueError("运行时段要用 HH:MM 格式，例如 08:00")

    try:
        start_day = int(payload.get("start_day") or 0)
        end_day = int(payload.get("end_day") or 0)
    except (TypeError, ValueError):
        raise ValueError("运行日期必须是 1–31 的数字") from None
    if bool(start_day) != bool(end_day):
        raise ValueError("运行日期的起止日要成对填写，或都留空（全月）")
    if start_day:
        if not (1 <= start_day <= 31 and 1 <= end_day <= 31):
            raise ValueError("运行日期必须在 1–31 之间")
        if end_day < start_day:
            raise ValueError("运行日期的结束日不能早于开始日（不支持跨月）")

    return start_raw, end_raw, start_day, end_day


def _resolve_anchor_time(anchor_time: str, tz_name: str, now_ts: float | None = None) -> int:
    """将 24 小时制整点对齐时刻（HH:MM）折算成最近一个不晚于当前的锚点时间戳。

    这样无论 24h、48h 还是 72h 轮换，都会严格对齐到每天的该整点切班，
    同时确保新建后第 1 位成员立即开始当班，不会因为锚点落在未来而偏移。
    """
    raw = anchor_time.strip()
    if raw == "24:00":
        raw = "00:00"
    if not repo.is_hhmm(raw):
        raise ValueError("切班基准时刻格式应为 24 小时制 HH:MM（如 00:00、04:00）")
    hour, minute = (int(part) for part in raw.split(":"))
    tz = _timezone(tz_name)
    now = dt.datetime.fromtimestamp(now_ts, tz) if now_ts is not None else dt.datetime.now(tz)
    candidate = now.replace(hour=hour, minute=minute, second=0, microsecond=0)
    if candidate > now:
        candidate -= dt.timedelta(days=1)
    return int(candidate.timestamp())


def _managed_map() -> dict[int, dict[str, Any]]:
    """哪台服务器被哪个自动化流程接管。

    单机保活 / 联合换班 / 流量均衡三者互斥，判定统一放在 owners 里，
    界面和入组校验读的是同一份结果。
    """
    return owners.managed_map()


def _server_labels() -> dict[int, str]:
    return {int(s["id"]): str(s.get("label") or f"#{s['id']}") for s in repo.list_servers()}


def _check_ddns(kind: str, target_id: int, record: Any) -> str:
    """只校验不改库：写组配置之前先把记录占用冲突挡掉。"""
    name = str(record or "").strip()
    if not name:
        return ""
    row = repo.get_dns_record(name)
    if row is None:
        raise ValueError(f"{name} 还没在 DNS 页登记，先去 DNS 页添加")
    owner_kind = str(row.get("target_kind") or "")
    owner_id = int(row.get("target_id") or 0)
    if owner_kind and not (owner_kind == kind and owner_id == int(target_id)):
        raise ValueError(f"{name} 已被其他目标绑定，先解绑再选它")
    return name


def _bind_ddns(kind: str, target_id: int, record: Any) -> None:
    """把组绑到一条记录上（组设置里的下拉）。

    只接受「还没被别的目标占用的记录」：一条域名同时归两个组，两边每轮都会
    把解析改成自己的当班机，来回抢，界面上看不出谁是对的。当前组自己已经
    占着的那条要放行，否则编辑已有组会一直报错。
    """
    name = _check_ddns(kind, target_id, record)
    for current in repo.dns_records_of(kind, target_id):
        if current != name:
            repo.unbind_dns_record(current)
    if name:
        repo.bind_dns_record(name, kind, target_id)


def _finite_gb(value: Any, fallback: float = 0.0) -> float:
    """老库里可能已经有 inf / nan（1.3.6 之前写入没拦），展示时兜成有限值。

    JSON 不接受 Infinity / NaN，一条脏数据就能让整个服务器页和仪表盘返回 400；
    兜底后页面还能打开，用户也能进编辑框把数值改回来。
    """
    try:
        number = float(value)
    except (TypeError, ValueError):
        return fallback
    return number if math.isfinite(number) else fallback


def server_summary(
    server: dict[str, Any],
    managed: dict[int, dict[str, Any]] | None = None,
    dns_map: dict[int, list[str]] | None = None,
    probe_map: dict[int, dict[str, Any]] | None = None,
) -> dict[str, Any]:
    used = server.get("traffic_used")
    quota_raw = server.get("quota_gb")
    quota = _finite_gb(quota_raw) or 1
    sid = int(server.get("id") or 0)
    owner = (managed or {}).get(sid)
    return {
        "id": server.get("id"),
        "label": server.get("label") or "",
        "access_key_masked": server.get("access_key_masked") or "",
        "region_id": server.get("region_id") or "",
        "site": repo.normalize_site(server.get("site")),
        "instance_id": server.get("instance_id") or "",
        "quota_gb": _finite_gb(quota_raw),
        "threshold_gb": _finite_gb(server.get("threshold_gb")),
        "remark": server.get("remark") or "",
        "traffic_used": used,
        "traffic_percent": round((used or 0) / quota * 100, 2) if used is not None else None,
        "instance_status": server.get("instance_status") or "Unknown",
        "stop_mode": repo.normalize_stop_mode(server.get("stop_mode")),
        "force_stop": bool(server.get("force_stop")),
        "stopped_mode": server.get("stopped_mode") or "",
        "public_ip": server.get("public_ip") or "",
        "public_ipv6": server.get("public_ipv6") or "",
        "traffic_checked_at": server.get("traffic_checked_at") or 0,
        "status_checked_at": server.get("status_checked_at") or 0,
        "secret_configured": server.get("secret_configured", False),
        "monitor_node_id": int(server.get("monitor_node_id") or 0),
        "probe": (probe_map or {}).get(sid),
        # None 表示闲散机器：没编进任何自动化流程，可以随时手动开关机
        "managed": owner,
        # 本月账单 + 账户余额快照（慢数据，后台定时刷新，读库不出网）
        "billing": billing.summary_of(server),
        # 绑定的 DNS 域名（可能有多条，用顿号连起来）；空串表示这台机器没占任何记录
        "dns_record": "、".join((dns_map or {}).get(sid, [])),
    }


def _group_payload(
    group: dict[str, Any],
    config: dict[str, str],
    now_ts: float,
    managed: dict[int, dict[str, Any]] | None = None,
    books: dict[str, dict[int, list[str]]] | None = None,
    servers_map: dict[int, dict[str, Any]] | None = None,
) -> dict[str, Any]:
    members = active_members(group)
    picked = actual_duty(group, now_ts)
    duty_id = int(picked[0]["server_id"]) if picked else 0
    shift_start = picked[1] if picked else 0
    slot_key = str(shift_start)
    run = repo.get_run(int(group["id"]), slot_key) or {} if picked else {}
    nxt = next_switch_at(group, now_ts)
    servers = servers_map if servers_map is not None else {int(s["id"]): s for s in repo.list_servers()}

    member_payload = []
    for member in group.get("members") or []:
        server = servers.get(int(member["server_id"]))
        member_payload.append(
            {
                "id": member["id"],
                "server_id": member["server_id"],
                "position": member["position"],
                "hours": member["hours"],
                "days": member.get("days") or 0,
                # 这一班在人眼里的写法：月模式「1–15 日」、时刻表「08:00–20:00」，
                # 空串表示走老的小时累加模式，界面自己退回「N 小时」
                "span_label": member_span_label(group, member, now_ts),
                "slot_name": member.get("slot_name") or "",
                "start_time": member.get("start_time") or "",
                "end_time": member.get("end_time") or "",
                "enabled": bool(member["enabled"]),
                "is_duty": int(member["server_id"]) == duty_id,
                "server": server_summary(server, managed, (books or {}).get("servers"))
                if server
                else None,
            }
        )

    state = group_state(group, run, picked, members, servers)

    draining_id = int(run.get("draining_server_id") or 0)
    drain_until = int(run.get("drain_until") or 0)
    prev_duty_id = int(run.get("prev_duty_id") or 0)
    return {
        "id": group["id"],
        "name": group.get("name") or "",
        "enabled": bool(group.get("enabled")),
        "failover_enabled": bool(group.get("failover_enabled")),
        "cycle": str(group.get("cycle") or "day"),
        "pipeline_mode": str(group.get("pipeline_mode") or "legacy"),
        "prewarm_sec": int(group.get("prewarm_sec") if group.get("prewarm_sec") is not None else 180),
        "drain_sec": int(group.get("drain_sec") if group.get("drain_sec") is not None else 120),
        "health_check": readiness.parse_config(group.get("health_check_json")),
        "canary_domain": str(group.get("canary_domain") or ""),
        # 绑定关系在 DNS 页维护，这里只是读出来显示（可能有多条，顿号连接）
        "ddns_record": "、".join((books or {}).get("groups", {}).get(int(group["id"]), [])),
        "anchor_at": group.get("anchor_at") or 0,
        "cycle_hours": round(sum(float(m["hours"]) for m in members), 2),
        "members": member_payload,
        "duty_server_id": duty_id,
        "shift_started_at": shift_start,
        "next_switch_at": int(nxt) if nxt else 0,
        "phase": run.get("phase") or "pending",
        "stage": run.get("stage") or "",
        "phase_label": PHASE_LABELS.get(run.get("phase") or "pending", "待执行"),
        "state": state,
        "state_label": GROUP_STATES.get(state, "状态未知"),
        "draining_server_id": draining_id,
        "drain_until": drain_until,
        "prev_duty_id": prev_duty_id,
        "can_rollback": bool(
            len(members) >= 2
            and (
                (draining_id > 0 and draining_id != duty_id)
                or (prev_duty_id > 0 and prev_duty_id != duty_id)
            )
        ),
        "note": run.get("note") or "",
        "updated_at": run.get("updated_at") or 0,
        "current_index": current_member_index(group, now_ts),
    }


# --------------------------------------------------------------------------
# 路由注册
# --------------------------------------------------------------------------

def register(app: FastAPI) -> None:
    @app.exception_handler(ValueError)
    def _value_error(_request: Request, exc: ValueError):  # noqa: ANN202
        return _error(400, "invalid_request", str(exc))

    @app.exception_handler(HTTPException)
    def _http_error(_request: Request, exc: HTTPException):  # noqa: ANN202
        code = "unauthorized" if exc.status_code == 401 else "request_failed"
        return _error(exc.status_code, code, str(exc.detail))

    @app.exception_handler(aliyun.AliyunError)
    def _aliyun_error(_request: Request, exc: aliyun.AliyunError):  # noqa: ANN202
        # AliyunError 文案已由 aliyun._clean_error 脱敏，直接作为 502 返回给前端提示具体原因
        return _error(502, "aliyun_error", str(exc))

    @app.exception_handler(Exception)
    def _unhandled(_request: Request, exc: Exception):  # noqa: ANN202
        # 兜住所有没被上面 handler 接住的异常（阿里云调用、SQLite 锁、出网失败等），
        # 别把 Python 栈和内部路径直接甩给前端，也别让请求变成一句无信息的 500。
        log.exception("未处理异常")
        return _error(500, "internal_error", "服务器内部错误，请查看日志")

    # -- 系统 -----------------------------------------------------------
    @app.get("/api/health")
    def health():  # noqa: ANN202
        return {"status": "ok", "version": settings.VERSION}

    @app.get("/api/v1/system/init-status")
    def init_status():  # noqa: ANN202
        return {
            "initialized": _is_initialized(),
            "brand": settings.BRAND,
            "version": settings.VERSION,
            "repo": settings.REPO,
        }

    @app.post("/api/v1/setup")
    def setup(request: Request, payload: dict[str, Any]):  # noqa: ANN202
        if _is_initialized():
            raise HTTPException(status_code=409, detail="系统已初始化")
        username = str(payload.get("username") or "").strip()
        password = str(payload.get("password") or "")
        if len(username) < 3:
            raise ValueError("用户名至少 3 个字符")
        if len(password) < 10:
            raise ValueError("密码至少 10 个字符")
        repo.set_settings(
            {
                "admin_username": username,
                "admin_password": security.hash_password(password),
                "initialized": "1",
            }
        )
        repo.add_event("system", messages.ev("系统初始化完成"), f"已初始化 / 管理员 {username}")
        response = JSONResponse({"ok": True})
        _attach_session(response, username, request=request)
        return response

    # -- 登录 -----------------------------------------------------------
    @app.post("/api/v1/auth/login")
    def login(request: Request, payload: dict[str, Any]):  # noqa: ANN202
        keys = _client_keys(request)
        if _rate_limited(keys):
            raise HTTPException(status_code=429, detail="尝试过于频繁，请 5 分钟后再试")

        username = str(payload.get("username") or "").strip()
        password = str(payload.get("password") or "")
        stored_user = repo.get_setting("admin_username")
        stored_hash = repo.get_setting("admin_password")

        if username != stored_user or not security.verify_password(password, stored_hash):
            _record_failure(keys)
            raise HTTPException(status_code=401, detail="用户名或密码不正确")

        _reset_failures(keys)
        response = JSONResponse({"ok": True, "username": username})
        _attach_session(response, username, request=request)
        return response

    @app.post("/api/v1/auth/logout")
    def logout(request: Request, user: str = Depends(require_admin)):  # noqa: ANN202, ARG001
        require_csrf(request)
        # 把这张票据拉黑到它自己过期为止：只删 cookie 的话，票据在有效期内
        # 依然能用（复制出来的副本照样放行）。只吊销当前这张，别把手机/平板
        # 上的登录一起踢掉 —— 那是改密码才该发生的事。
        token = request.cookies.get(settings.SESSION_COOKIE, "")
        repo.revoke_session(
            security.session_id(token), int(time.time()) + settings.SESSION_TTL_SECONDS
        )
        response = JSONResponse({"ok": True})
        response.delete_cookie(settings.SESSION_COOKIE, path="/")
        response.delete_cookie(settings.CSRF_COOKIE, path="/")
        return response

    @app.get("/api/v1/auth/me")
    def me(user: str = Depends(require_admin)):  # noqa: ANN202
        return {"username": user}

    # -- 总览 -----------------------------------------------------------
    @app.get("/api/v1/overview")
    def overview(user: str = Depends(require_admin)):  # noqa: ANN202, ARG001
        config = repo.get_settings()
        tz = _timezone(config.get("timezone") or "Asia/Shanghai")
        now = dt.datetime.now(tz)
        channels = notify.enabled_channels(config)
        all_servers = repo.list_servers()
        servers_map = {int(s["id"]): s for s in all_servers}
        keepalives = repo.list_keepalives()
        managed = _managed_map()
        books = dns.record_books()
        # 卡片上的域名框：本机自己绑的 + 它所在换班组「当班时」的域名
        cards = dns.books_for_cards(now.timestamp(), books)
        probe_summary, probe_overlays = probe.overview_snapshot(all_servers, config)

        return {
            "now": now.isoformat(),
            "now_ts": int(now.timestamp()),
            "now_label": now.strftime("%Y-%m-%d %H:%M"),
            "today": now.date().isoformat(),
            "month_days": calendar.monthrange(now.year, now.month)[1],
            "timezone": config.get("timezone"),
            "version": settings.VERSION,
            "brand": settings.BRAND,
            "repo": settings.REPO,
            "servers": [
                server_summary(s, managed, cards, probe_overlays) for s in all_servers
            ],
            "probe": probe_summary,
            "keepalives": [
                {
                    **item,
                    "in_window": keepalive_window(item, now)[0],
                    "dns_record": "、".join(books.get("servers", {}).get(int(item["server_id"]), [])),
                }
                for item in keepalives
            ],
            "groups": [
                _group_payload(g, config, now.timestamp(), managed, books, servers_map)
                for g in repo.list_groups()
            ],
            "balances": balance.snapshot(),
            "dns": dns.snapshot(config, now.timestamp()),
            "traffic_trend": repo.traffic_trend(
                all_servers, hours=24, points=24, now_ts=int(now.timestamp())
            ),
            "notifications": {
                "channels": channels,
                "telegram": "telegram" in channels,
                "webhook": "webhook" in channels,
                "bark": "bark" in channels,
            },
            # 概览页的事件窗口，最近 20 条；要翻更早的走 /api/v1/events（可传 limit）
            "events": repo.list_events(limit=OVERVIEW_EVENT_LIMIT),
        }

    @app.post("/api/v1/reconcile")
    def reconcile(request: Request, user: str = Depends(require_admin)):  # noqa: ANN202, ARG001
        require_csrf(request)
        results = engine.reconcile_all()
        if results is None:
            # 上一轮还没跑完（后台正忙）：这轮根本没执行，别让前端提示「已触发」。
            return {"results": [], "busy": True, "dns": []}
        # 流量均衡是另一套引擎，手动这轮也要过一遍：否则用户点了「立即对账」，
        # 均衡组还得等下一次定时巡检才动（间隔可到几十分钟），看起来像按钮没生效。
        # 单独 try 住：均衡出错不能把换班结果和下面的 DNS 对账一起挡掉。
        try:
            balance.reconcile_all(repo.get_settings())
        except Exception:  # noqa: BLE001
            log.exception("手动对账时流量均衡失败")
        # 手动对账时顺手把 DNS 也过一遍，免得「点了立即对账但域名没跟上」
        return {"results": results, "busy": False, "dns": dns.reconcile(repo.get_settings())}

    # -- 服务器 ---------------------------------------------------------
    @app.get("/api/v1/servers")
    def servers(user: str = Depends(require_admin)):  # noqa: ANN202, ARG001
        managed = _managed_map()
        # 与 overview 一致：换班组绑定的域名只挂在「此刻当班」那台的卡片上
        cards = dns.books_for_cards()
        return {"items": [server_summary(s, managed, cards) for s in repo.list_servers()]}

    @app.post("/api/v1/servers")
    def save_server(request: Request, payload: dict[str, Any], user: str = Depends(require_admin)):  # noqa: ANN202, ARG001
        require_csrf(request)
        return {"id": repo.upsert_server(payload)}

    @app.post("/api/v1/servers/reorder")
    def reorder_servers(request: Request, payload: dict[str, Any], user: str = Depends(require_admin)):  # noqa: ANN202, ARG001
        """手动排序：前端拖拽后把完整的有序 id 列表传回来持久化。"""
        require_csrf(request)
        ids = payload.get("ids")
        if not isinstance(ids, list) or not ids:
            raise HTTPException(status_code=400, detail="ids 必须是非空的有序数组")
        try:
            ordered = [int(i) for i in ids]
        except (TypeError, ValueError):
            raise HTTPException(status_code=400, detail="ids 里的元素必须是数字") from None
        repo.reorder_servers(ordered)
        return {"ok": True}

    @app.delete("/api/v1/servers/{server_id}")
    def remove_server(request: Request, server_id: int, user: str = Depends(require_admin)):  # noqa: ANN202, ARG001
        require_csrf(request)
        repo.delete_server(server_id)
        return {"ok": True}

    @app.post("/api/v1/servers/{server_id}/refresh")
    def refresh_server(request: Request, server_id: int, user: str = Depends(require_admin)):  # noqa: ANN202, ARG001
        require_csrf(request)
        return engine.refresh(server_id)

    @app.post("/api/v1/servers/{server_id}/billing")
    def refresh_billing(request: Request, server_id: int, user: str = Depends(require_admin)):  # noqa: ANN202, ARG001
        require_csrf(request)
        snapshot = billing.refresh_server(server_id, force=True)
        if snapshot is None:
            raise HTTPException(status_code=400, detail="费用查询已关闭，或实例不存在")
        if snapshot.get("error") and snapshot.get("monthly_cost") is None:
            # 两个接口都失败才算这次刷新失败，让前端把原因吐出来
            raise HTTPException(status_code=502, detail=snapshot["error"])
        return snapshot

    @app.post("/api/v1/servers/{server_id}/actions/{action}")
    def server_action(request: Request, server_id: int, action: str, user: str = Depends(require_admin)):  # noqa: ANN202, ARG001
        require_csrf(request)
        if action == "start":
            # 人工显式开机拥有最高决策权，立即释放底座预停机临时锁
            guard.clear_hold(server_id)
        return engine.manual_action(server_id, action)

    @app.get("/api/v1/servers/{server_id}/samples")
    def server_samples(
        server_id: int,
        hours: int = 168,
        range: str = "",  # noqa: A002
        include_items: int | None = None,
        user: str = Depends(require_admin),  # noqa: ANN202, ARG001
    ):
        clamped = max(1, min(hours, 2160))
        rkey = (range or "").strip().lower()
        if rkey not in ("", "24h", "7d", "month", "30d", "90d"):
            raise ValueError("不支持的时间范围，可选 24h / 7d / month / 30d / 90d")
        list_hours = {"24h": 24, "7d": 168, "month": 744, "30d": 720, "90d": 2160}.get(rkey, clamped)
        want_items = (include_items == 1) or (include_items is None and rkey == "")
        items = repo.list_samples(server_id, list_hours) if want_items else []
        srv = repo.get_server(server_id)
        if srv is None:
            return {"items": items, "summary": None}
        config = repo.get_settings()
        tz = _timezone(config.get("timezone") or "Asia/Shanghai")
        now_dt = dt.datetime.now(tz)
        offset = int((now_dt.utcoffset() or dt.timedelta(hours=8)).total_seconds())
        summary = repo.server_traffic_history(
            srv,
            hours=clamped,
            tz_offset_seconds=offset,
            now_ts=int(now_dt.timestamp()),
            range_key=rkey,
            retain_days=settings.SAMPLE_RETAIN_DAYS,
        )
        overlay = None
        if config.get("probe_enabled") == "1" and (config.get("probe_url") or "").strip():
            pool_key = probe._server_pool_key(srv)  # noqa: SLF001
            peer_servers = [s for s in repo.list_servers() if probe._server_pool_key(s) == pool_key]  # noqa: SLF001
            _, overlays = probe.overview_snapshot(peer_servers or [srv], config, now_ts=float(now_dt.timestamp()))
            overlay = overlays.get(int(srv["id"]))
        summary = probe.enrich_traffic_summary(summary, srv, overlay, now_ts=int(now_dt.timestamp()))
        return {"items": items, "summary": summary, "probe": overlay}

    @app.get("/api/v1/probe/nodes")
    def probe_nodes(refresh: int = 0, user: str = Depends(require_admin)):  # noqa: ANN202, ARG001
        config = repo.get_settings()
        enabled = config.get("probe_enabled") == "1" and bool((config.get("probe_url") or "").strip())
        if not enabled:
            return {"enabled": False, "nodes": []}
        nodes = probe.list_cached_nodes()
        if refresh or (not nodes and not probe.should_skip_sync_poll()):
            nodes = probe.poll_once(config) or nodes
        return {
            "enabled": True,
            "nodes": [
                {
                    "id": n["id"],
                    "name": n["name"],
                    "online": n["online"],
                    "country": n["country"],
                    "group": n["group"],
                    "ip": n["ip"],
                    "os": n["os"],
                    "cpu_cores": n["cpu_cores"],
                }
                for n in nodes
            ],
        }

    @app.get("/api/v1/servers/{server_id}/probe-history")
    def server_probe_history(
        server_id: int,
        hours: int = 1,
        user: str = Depends(require_admin),  # noqa: ANN202, ARG001
    ):
        config = repo.get_settings()
        if config.get("probe_enabled") != "1" or not (config.get("probe_url") or "").strip():
            return {"enabled": False, "bound": False, "hours": hours, "metrics": [], "pings": []}
        srv = repo.get_server(server_id)
        if srv is None:
            raise HTTPException(status_code=404, detail="实例不存在")
        nodes = probe.list_cached_nodes()
        auto_match = config.get("probe_auto_match", "1") == "1"
        node, mode = probe.match_server_node(srv, nodes, auto_match=auto_match)
        if node is None:
            return {"enabled": True, "bound": False, "match_mode": mode, "hours": hours, "metrics": [], "pings": []}
        try:
            hist = probe.fetch_node_history(config, int(node["id"]), hours=hours)
        except Exception as exc:  # noqa: BLE001
            raise HTTPException(status_code=502, detail=notify.safe_error(exc, config)) from None
        overlay = probe.build_server_probe_overlay(srv, nodes, auto_match=auto_match)
        return {
            "enabled": True,
            "bound": True,
            "match_mode": mode,
            "probe": overlay,
            **hist,
        }

    @app.post("/api/v1/servers/{server_id}/probe-calibrate")
    def server_probe_calibrate(
        server_id: int,
        request: Request,
        user: str = Depends(require_admin),  # noqa: ANN202, ARG001
    ):
        """手工一键将指定实例的探针校准偏置对齐至当前官方 CDT 读数（同时清理虚高在途增量）。"""
        require_csrf(request)
        config = repo.get_settings()
        if config.get("probe_enabled") != "1" or not (config.get("probe_url") or "").strip():
            raise HTTPException(status_code=400, detail="尚未启用 Monitor 探针")
        srv = repo.get_server(server_id)
        if srv is None:
            raise HTTPException(status_code=404, detail="实例不存在")
        try:
            result = probe.align_server_calibration(srv, config)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from None
        nodes = probe.list_cached_nodes()
        auto_match = config.get("probe_auto_match", "1") == "1"
        overlay = probe.build_server_probe_overlay(srv, nodes, auto_match=auto_match)
        return {**result, "probe": overlay}

    # -- 单机保活 -------------------------------------------------------
    @app.get("/api/v1/keepalives")
    def keepalives(user: str = Depends(require_admin)):  # noqa: ANN202, ARG001
        # in_window 给界面用：窗口外机器是停着的，卡片还写「保活运行中」会让人
        # 以为它该在跑。按后端时区算，和巡检用的是同一条判定。
        config = repo.get_settings()
        now = dt.datetime.now(_timezone(config.get("timezone") or "Asia/Shanghai"))
        items = repo.list_keepalives()
        for item in items:
            in_window, _ = keepalive_window(item, now)
            item["in_window"] = in_window
        return {"items": items}

    @app.post("/api/v1/keepalives")
    def add_keepalive(request: Request, payload: dict[str, Any], user: str = Depends(require_admin)):  # noqa: ANN202, ARG001
        require_csrf(request)
        server_id = int(payload.get("server_id") or 0)
        if not server_id:
            raise ValueError("请选择实例")
        # 三选一：已在换班组 / 均衡组里的机器不能再加单机保活。
        # 反方向（换班组、均衡组入组时）各自也有 ensure_free，这里补齐才闭环。
        owners.ensure_free([server_id], owners.KEEPALIVE, labels=_server_labels())
        start_time, end_time, start_day, end_day = _keepalive_window(payload)
        return {
            "id": repo.add_keepalive(
                server_id,
                bool(payload.get("enabled", True)),
                start_time=start_time,
                end_time=end_time,
                start_day=start_day,
                end_day=end_day,
            )
        }

    @app.post("/api/v1/keepalives/{keepalive_id}")
    def update_keepalive(request: Request, keepalive_id: int, payload: dict[str, Any], user: str = Depends(require_admin)):  # noqa: ANN202, ARG001
        require_csrf(request)
        if repo.get_keepalive(keepalive_id) is None:
            raise ValueError("保活任务不存在")
        start_time, end_time, start_day, end_day = _keepalive_window(payload)
        repo.update_keepalive(
            keepalive_id,
            enabled=bool(payload.get("enabled", True)),
            start_time=start_time,
            end_time=end_time,
            start_day=start_day,
            end_day=end_day,
        )
        # 改了窗口**不清** keepalive_rest：留着它，下一轮巡检看到「已在窗口内」会走
        # _keepalive_resume_note（安静的窗口恢复）。清掉的话会落到「Stopped 就拉起」，
        # 被当成抢占恢复，推一条「实例疑被抢占」——那只是用户刚调了时间。
        # 再打一个 resume_pending 兜住「rest 本来就不存在」的情况（窗口外没停过机）：
        # 首次拉起同样按窗口恢复处理；实例已是 Running 时巡检会立刻把它清掉。
        item = repo.get_keepalive(keepalive_id) or {}
        server_id = int(item.get("server_id") or 0)
        if server_id:
            repo.set_flag(f"keepalive_resume_pending:{server_id}")
        return {"ok": True}

    @app.post("/api/v1/keepalives/{keepalive_id}/toggle")
    def toggle_keepalive(request: Request, keepalive_id: int, payload: dict[str, Any], user: str = Depends(require_admin)):  # noqa: ANN202, ARG001
        require_csrf(request)
        repo.set_keepalive_enabled(keepalive_id, bool(payload.get("enabled", True)))
        return {"ok": True}

    @app.delete("/api/v1/keepalives/{keepalive_id}")
    def remove_keepalive(request: Request, keepalive_id: int, user: str = Depends(require_admin)):  # noqa: ANN202, ARG001
        require_csrf(request)
        repo.delete_keepalive(keepalive_id)
        return {"ok": True}

    # -- 换班组 ---------------------------------------------------------
    @app.get("/api/v1/groups")
    def groups(user: str = Depends(require_admin)):  # noqa: ANN202, ARG001
        config = repo.get_settings()
        now_ts = dt.datetime.now(_timezone(config.get("timezone") or "Asia/Shanghai")).timestamp()
        books = dns.record_books()
        servers_map = {int(s["id"]): s for s in repo.list_servers()}
        return {
            "items": [_group_payload(g, config, now_ts, None, books, servers_map) for g in repo.list_groups()]
        }

    @app.post("/api/v1/groups")
    def save_group(request: Request, payload: dict[str, Any], user: str = Depends(require_admin)):  # noqa: ANN202, ARG001
        require_csrf(request)
        group_id = int(payload.get("id") or 0)
        # 一月一轮按天排，没有小时边界，时刻表校验（盖满一天）不适用
        if str(payload.get("cycle") or "day") != "month":
            _validate_group_timetable(payload)
            anchor_time = str(payload.get("anchor_time") or "").strip()
            if anchor_time:
                config = repo.get_settings()
                tz_name = config.get("timezone") or "Asia/Shanghai"
                keep_old = False
                if group_id > 0:
                    existing = repo.get_group(group_id)
                    old_anchor = int((existing or {}).get("anchor_at") or 0)
                    if old_anchor > 0:
                        old_hhmm = dt.datetime.fromtimestamp(old_anchor, _timezone(tz_name)).strftime("%H:%M")
                        if anchor_time == old_hhmm:
                            payload = {**payload, "anchor_at": old_anchor}
                            keep_old = True
                if not keep_old:
                    payload = {**payload, "anchor_at": _resolve_anchor_time(anchor_time, tz_name)}
        member_ids = [
            int(item.get("server_id") or 0)
            for item in payload.get("members") or []
            if int(item.get("server_id") or 0)
        ]
        # 一台实例只能归一个流程：已在保活或均衡组里的机器不许再进换班组
        owners.ensure_free(member_ids, owners.SHIFT, group_id, _server_labels())
        _check_ddns(dns.TARGET_GROUP, group_id, payload.get("ddns_record"))
        is_new = not group_id
        group_id = repo.upsert_group(payload)
        _bind_ddns(dns.TARGET_GROUP, group_id, payload.get("ddns_record"))
        if not is_new:
            engine.cleanup_superseded_group(group_id, reason="换班配置已更新，旧流程中止")
        engine._wake_shift()
        if not is_new:
            return {"id": group_id}
        # 新建后立刻按排班表对一次组员状态：该当班的开机、该休班的节省停机，
        # 全部到位再同步 DDNS。失败不影响组本身已经存好，只把原因带回去。
        try:
            result = engine.bootstrap_group(group_id)
        except Exception as exc:  # noqa: BLE001
            log.exception("新建换班组后校正组员状态失败")
            result = {"error": str(exc)}
        return {"id": group_id, "bootstrap": result}

    @app.delete("/api/v1/groups/{group_id}")
    def remove_group(request: Request, group_id: int, user: str = Depends(require_admin)):  # noqa: ANN202, ARG001
        require_csrf(request)
        # 解散只删配置：组员保持当前状态回到闲散手动，不给实例下发任何启停指令
        if repo.get_group(group_id) is None:
            raise HTTPException(status_code=404, detail="换班组不存在")
        return engine.dissolve_group(group_id)

    @app.post("/api/v1/groups/{group_id}/switch")
    def switch_group(
        request: Request,
        group_id: int,
        payload: dict[str, Any] | None = None,
        user: str = Depends(require_admin),  # noqa: ANN001, ARG001
    ):  # noqa: ANN202
        require_csrf(request)
        target_id = int((payload or {}).get("target_server_id") or 0) or None
        return {"result": engine.manual_switch(group_id, target_server_id=target_id)}

    @app.post("/api/v1/groups/{group_id}/rollback")
    def rollback_group(
        request: Request,
        group_id: int,
        payload: dict[str, Any] | None = None,
        user: str = Depends(require_admin),  # noqa: ANN001, ARG001
    ):  # noqa: ANN202
        require_csrf(request)
        body = payload or {}
        target_id = int(body.get("target_server_id") or 0) or None
        q_mins = int(body.get("quarantine_minutes") if body.get("quarantine_minutes") is not None else 120)
        keep_failed = bool(body.get("keep_failed_running", False))
        reason = str(body.get("reason") or "manual_rollback").strip()[:120]
        return {
            "result": engine.rollback_group(
                group_id,
                target_server_id=target_id,
                quarantine_minutes=q_mins,
                keep_failed_running=keep_failed,
                reason=reason,
            )
        }

    # -- 流量均衡组 -----------------------------------------------------
    @app.get("/api/v1/balances")
    def balances(user: str = Depends(require_admin)):  # noqa: ANN202, ARG001
        return {"items": balance.snapshot()}

    @app.post("/api/v1/balances")
    def save_balance(request: Request, payload: dict[str, Any], user: str = Depends(require_admin)):  # noqa: ANN202, ARG001
        require_csrf(request)
        group_id = int(payload.get("id") or 0)
        member_ids = [
            int(item.get("server_id") or 0)
            for item in payload.get("members") or []
            if int(item.get("server_id") or 0)
        ]
        owners.ensure_free(member_ids, owners.BALANCE, group_id, _server_labels())
        _check_ddns(dns.TARGET_BALANCE, group_id, payload.get("ddns_record"))
        is_new = not group_id
        group_id = repo.upsert_balance_group(payload)
        _bind_ddns(dns.TARGET_BALANCE, group_id, payload.get("ddns_record"))
        result: dict[str, Any] = {}
        if is_new:
            # 新建后立刻指一次：选流量最少的，在跑就直接切换，没跑就等它开机
            try:
                result = balance.bootstrap_group(group_id)
            except Exception as exc:  # noqa: BLE001 - 组已经存好，不因首次指派失败丢配置
                log.exception("新建均衡组后首次指派失败")
                result = {"error": str(exc)}
        return {"id": group_id, "bootstrap": result}

    @app.delete("/api/v1/balances/{group_id}")
    def remove_balance(request: Request, group_id: int, user: str = Depends(require_admin)):  # noqa: ANN202, ARG001
        require_csrf(request)
        if repo.get_balance_group(group_id) is None:
            raise HTTPException(status_code=404, detail="均衡组不存在")
        return balance.dissolve_group(group_id)

    @app.post("/api/v1/balances/{group_id}/switch")
    def switch_balance(request: Request, group_id: int, user: str = Depends(require_admin)):  # noqa: ANN202, ARG001
        require_csrf(request)
        return {"result": balance.manual_switch(group_id)}

    @app.get("/api/v1/dns/options")
    def dns_options(
        kind: str = "",
        target_id: int = 0,
        user: str = Depends(require_admin),  # noqa: ANN001, ARG001
    ):
        """组设置下拉：还没被占用的记录 + 本组自己已绑的那条。"""
        items: list[str] = []
        for row in repo.list_dns_records():
            owner = str(row.get("target_kind") or "")
            if not owner or (owner == kind and int(row.get("target_id") or 0) == int(target_id)):
                items.append(str(row["record"]))
        return {"items": items}

    # -- DNS -----------------------------------------------------------
    @app.get("/api/v1/dns")
    def get_dns(user: str = Depends(require_admin)):  # noqa: ANN202, ARG001
        return dns.snapshot(repo.get_settings())

    @app.post("/api/v1/dns/reorder")
    def reorder_dns(request: Request, payload: dict[str, Any], user: str = Depends(require_admin)):  # noqa: ANN202, ARG001
        """手动排序：前端拖拽后把完整的有序记录名列表传回来持久化。"""
        require_csrf(request)
        records = payload.get("records")
        if not isinstance(records, list) or not records:
            raise HTTPException(status_code=400, detail="records 必须是非空的有序数组")
        if not all(isinstance(item, str) for item in records):
            raise HTTPException(status_code=400, detail="records 里的元素必须是记录名")
        repo.reorder_dns_records(records)
        return {"ok": True}

    @app.post("/api/v1/dns/records")
    def add_dns_record(request: Request, payload: dict[str, Any], user: str = Depends(require_admin)):  # noqa: ANN202, ARG001
        require_csrf(request)
        rtype = ddns.normalize_record_type(payload.get("record_type"))
        name = dns.add_record(str(payload.get("record") or ""), repo.get_settings(), record_type=rtype)
        repo.add_event(
            "dns",
            messages.ev("DNS 记录已添加", messages.obj_server(name)),
            f"已添加 / {name}（{rtype}）",
        )
        return {"record": name, "record_type": rtype}

    @app.put("/api/v1/dns/records/{record}/type")
    def update_dns_record_type(request: Request, record: str, payload: dict[str, Any], user: str = Depends(require_admin)):  # noqa: ANN202, ARG001
        require_csrf(request)
        if repo.get_dns_record(record) is None:
            raise HTTPException(status_code=404, detail="记录不存在")
        rtype = ddns.normalize_record_type(payload.get("record_type"))
        repo.set_dns_record_type(record, rtype)
        return {"record": record, "record_type": rtype}

    @app.delete("/api/v1/dns/records/{record}")
    def remove_dns_record(request: Request, record: str, user: str = Depends(require_admin)):  # noqa: ANN202, ARG001
        require_csrf(request)
        row = repo.get_dns_record(record)
        if row is None:
            raise HTTPException(status_code=404, detail="记录不存在")
        dns.remove_record(record, repo.get_settings())
        repo.add_event(
            "dns", messages.ev("DNS 记录已删除", messages.obj_server(record)),
            f"已删除 / {record}（绑定已一并解除）" if row.get("target_kind") else f"已删除 / {record}",
        )
        return {"ok": True}

    @app.post("/api/v1/dns/records/{record}/bind")
    def bind_dns(request: Request, record: str, payload: dict[str, Any], user: str = Depends(require_admin)):  # noqa: ANN202, ARG001
        require_csrf(request)
        kind = str(payload.get("kind") or "")
        target_id = int(payload.get("id") or 0)
        if kind and not target_id:
            raise ValueError("请选择绑定目标")
        config = repo.get_settings()
        dns.sync_registry(config)
        # 绑定完立刻同步一次：用户刚把域名指过去，不该等下一轮巡检才生效
        return dns.bind(record, kind, target_id, config)

    @app.post("/api/v1/dns/records/{record}/sync")
    def sync_dns(request: Request, record: str, user: str = Depends(require_admin)):  # noqa: ANN202, ARG001
        require_csrf(request)
        config = repo.get_settings()
        if config.get("ddns_enabled") != "1":
            raise HTTPException(status_code=400, detail="DDNS 未启用，请先在设置里打开")
        result = dns.sync_record(record, config, force=True)
        return {"record": record, "status": result.status, "detail": result.detail, "ip": result.ip}

    @app.post("/api/v1/dns/sync")
    def sync_all_dns(request: Request, user: str = Depends(require_admin)):  # noqa: ANN202, ARG001
        require_csrf(request)
        config = repo.get_settings()
        if config.get("ddns_enabled") != "1":
            raise HTTPException(status_code=400, detail="DDNS 未启用，请先在设置里打开")
        return {"items": dns.reconcile(config, force=True)}

    # -- 设置 -----------------------------------------------------------
    @app.get("/api/v1/settings")
    def get_settings(user: str = Depends(require_admin)):  # noqa: ANN202, ARG001
        config = repo.get_settings()
        return {
            "admin_username": config.get("admin_username") or "",
            # 外观：light / dark / system，实测值存在 settings 表里。
            # 未配置（老版本升级上来的库）默认「跟随系统」，不再写死浅色
            "theme": config.get("theme") or "system",
            # 统一墨池 · Claude 单套主题（保留 classic 兼容旧版备份与接口契约）
            "skin": "classic",
            "guard_preset": config.get("guard_preset") or "balanced",
            "timezone": config.get("timezone"),
            "traffic_threshold_pct": config.get("traffic_threshold_pct"),
            "traffic_warn_pct": config.get("traffic_warn_pct") or "0",
            "force_stop_on_limit": config.get("force_stop_on_limit", "1") == "1",
            "balance_warn_cny": config.get("balance_warn_cny") or "0",
            "balance_warn_usd": config.get("balance_warn_usd") or "0",
            "cost_warn_cny": config.get("cost_warn_cny") or "0",
            "cost_warn_usd": config.get("cost_warn_usd") or "0",
            "reconcile_interval": config.get("reconcile_interval"),
            "reconcile_offset": config.get("reconcile_offset") or "0",
            "billing_enabled": config.get("billing_enabled", "1") == "1",
            "billing_interval": config.get("billing_interval") or "600",
            "daily_report_enabled": config.get("daily_report_enabled") == "1",
            "daily_report_time": config.get("daily_report_time"),
            "notify_on_shift": config.get("notify_on_shift") == "1",
            "notify_on_balance": config.get("notify_on_balance") == "1",
            "notify_on_balance_error": config.get("notify_on_balance_error") == "1",
            "notify_on_failover": config.get("notify_on_failover") == "1",
            "notify_on_recovery": config.get("notify_on_recovery") == "1",
            "notify_on_breaker": config.get("notify_on_breaker") == "1",
            "notify_on_limit_stop": config.get("notify_on_limit_stop") == "1",
            "notify_on_error": config.get("notify_on_error") == "1",
            "notify_on_keepalive": config.get("notify_on_keepalive") == "1",
            "notify_on_warn": config.get("notify_on_warn", "1") == "1",
            "ddns": {
                "enabled": config.get("ddns_enabled") == "1",
                "provider": config.get("ddns_provider") or "cloudflare",
                "cf_auth_mode": config.get("ddns_cf_auth_mode") or "token",
                "cf_token_configured": bool(config.get("ddns_cf_token")),
                "cf_email": config.get("ddns_cf_email") or "",
                "cf_key_configured": bool(config.get("ddns_cf_key")),
                "ali_ak": config.get("ddns_ali_ak") or "",
                "ali_sk_configured": bool(config.get("ddns_ali_sk")),
                "auto_create": config.get("ddns_auto_create") == "1",
                "zone_id": config.get("ddns_zone_id") or "",
                "record": ddns.default_record(config),
                "records": ddns.records(config),
                "ttl": config.get("ddns_ttl"),
                "proxied": config.get("ddns_proxied") == "1",
                "last_ip": config.get("ddns_last_ip") or "",
                "last_status": config.get("ddns_last_status") or "",
            },
            "telegram": {
                "enabled": config.get("notify_tg_enabled") == "1",
                "token_configured": bool(config.get("notify_tg_token")),
                "chat_id": config.get("notify_tg_chat_id") or "",
                "proxy": config.get("notify_tg_proxy") or "",
                "api_base": config.get("notify_tg_api_base") or "",
            },
            "webhook": {
                "enabled": config.get("notify_wh_enabled") == "1",
                "url": config.get("notify_wh_url") or "",
                "method": config.get("notify_wh_method") or "POST",
                "headers_configured": bool(config.get("notify_wh_headers")),
                "body": config.get("notify_wh_body") or "",
            },
            "bark": {
                "enabled": config.get("notify_bark_enabled") == "1",
                "server": config.get("notify_bark_server") or "https://api.day.app",
                "key_configured": bool(config.get("notify_bark_key")),
                "group": config.get("notify_bark_group") or settings.BRAND,
                "sound": config.get("notify_bark_sound") or "",
                "level": config.get("notify_bark_level") or "auto",
                "icon": config.get("notify_bark_icon") or "",
            },
            "probe": {
                "enabled": config.get("probe_enabled") == "1",
                "url": config.get("probe_url") or "",
                "auth_mode": config.get("probe_auth_mode") or "none",
                "password_configured": bool(config.get("probe_password")),
                "cookie_configured": bool(config.get("probe_cookie")),
                "headers_configured": bool(config.get("probe_headers")),
                "poll_interval": config.get("probe_poll_interval") or "5",
                "auto_match": config.get("probe_auto_match", "1") == "1",
                "burst_mbps": config.get("probe_burst_mbps") or "0",
                "burst_seconds": config.get("probe_burst_seconds") or "60",
                "assist_stop": config.get("probe_assist_stop") == "1",
                "adaptive_poll": config.get("probe_adaptive_poll") == "1",
                "ping_hours": config.get("probe_ping_hours") or "6",
            },
            "channels": notify.enabled_channels(config),
            "sdk_ready": aliyun.sdk_ready(),
            "dry_run": settings.DRY_RUN,
            "repo": settings.REPO,
            "version": settings.VERSION,
        }

    @app.post("/api/v1/settings")
    def save_settings(request: Request, payload: dict[str, Any], user: str = Depends(require_admin)):  # noqa: ANN202, ARG001
        require_csrf(request)
        updates: dict[str, str] = {}

        def put_str(key: str, value: Any) -> None:
            if value is not None:
                updates[key] = str(value)

        def put_bool(key: str, value: Any) -> None:
            if value is not None:
                updates[key] = "1" if value else "0"

        put_str("timezone", payload.get("timezone"))
        # 外观：只有这三档。存进别的值会让前端 resolveTheme 落到默认浅色，
        # 设置页却显示成空 —— 在入口挡掉更诚实
        theme = payload.get("theme")
        if theme is not None:
            text = str(theme).strip()
            if text not in ("light", "dark", "system"):
                raise ValueError("外观只能是 light / dark / system")
            updates["theme"] = text
        # 兼容旧版客户端传入的 skin 字段，统一落回默认墨池主题
        if payload.get("skin") is not None:
            updates["skin"] = "classic"
        preset = payload.get("guard_preset")
        if preset is not None:
            preset_str = str(preset).strip()
            if preset_str not in ("balanced", "max"):
                raise ValueError("护盾模式只能是 balanced 或 max")
            updates["guard_preset"] = preset_str
        if payload.get("traffic_threshold_pct") is not None:
            percent = _as_int(payload["traffic_threshold_pct"], "流量阈值百分比")
            if not 50 <= percent <= 100:
                raise ValueError("流量阈值百分比应在 50–100 之间")
            updates["traffic_threshold_pct"] = str(percent)
        if payload.get("traffic_warn_pct") is not None:
            warn_pct = _as_int(payload["traffic_warn_pct"], "流量预警百分比")
            if not 0 <= warn_pct <= 99:
                raise ValueError("流量预警百分比应在 0–99 之间（0 表示关闭）")
            updates["traffic_warn_pct"] = str(warn_pct)
        put_bool("force_stop_on_limit", payload.get("force_stop_on_limit"))
        for warn_key, warn_label in (
            ("balance_warn_cny", "低余额预警(CNY)"),
            ("balance_warn_usd", "低余额预警(USD)"),
            ("cost_warn_cny", "账单预算预警(CNY)"),
            ("cost_warn_usd", "账单预算预警(USD)"),
        ):
            if payload.get(warn_key) is not None:
                try:
                    val = float(payload[warn_key] or 0)
                except (TypeError, ValueError):
                    raise ValueError(f"{warn_label}必须是数字") from None
                if not math.isfinite(val) or val < 0:
                    raise ValueError(f"{warn_label}不能为负数")
                updates[warn_key] = f"{val:g}"
        if payload.get("reconcile_interval") is not None:
            interval = _as_int(payload["reconcile_interval"], "同步间隔")
            if not 30 <= interval <= 3600:
                raise ValueError("同步间隔应在 30–3600 秒之间")
            updates["reconcile_interval"] = str(interval)
        if payload.get("reconcile_offset") is not None:
            offset = _as_int(payload["reconcile_offset"], "巡检起始秒")
            if not 0 <= offset <= 59:
                raise ValueError("巡检起始秒应在 0–59 之间")
            updates["reconcile_offset"] = str(offset)

        put_bool("billing_enabled", payload.get("billing_enabled"))
        if payload.get("billing_interval") is not None:
            interval = _as_int(payload["billing_interval"], "费用查询间隔")
            if not 60 <= interval <= 86400:
                raise ValueError("费用查询间隔应在 60–86400 秒之间")
            updates["billing_interval"] = str(interval)

        put_bool("daily_report_enabled", payload.get("daily_report_enabled"))
        report_time = payload.get("daily_report_time")
        if report_time is not None:
            text = str(report_time).strip()
            if text:
                # 存进越界值（如 25:00）会让调度线程每轮 now.replace() 抛异常，
                # 日报从此再也不发 —— 这种值必须在入口挡掉。
                if not repo.is_hhmm(text):
                    raise ValueError("日报时间格式应为 HH:MM（00:00–23:59）")
                hour, minute = (int(part) for part in text.split(":"))
                text = f"{hour:02d}:{minute:02d}"
            updates["daily_report_time"] = text
        for key in (
            "notify_on_shift",
            "notify_on_balance",
            "notify_on_balance_error",
            "notify_on_failover",
            "notify_on_recovery",
            "notify_on_breaker",
            "notify_on_limit_stop",
            "notify_on_error",
            "notify_on_keepalive",
            "notify_on_warn",
        ):
            put_bool(key, payload.get(key))

        ddns_payload = payload.get("ddns") or {}
        if ddns_payload:
            put_bool("ddns_enabled", ddns_payload.get("enabled"))
            put_str("ddns_provider", ddns_payload.get("provider"))
            put_str("ddns_cf_auth_mode", ddns_payload.get("cf_auth_mode"))
            put_str("ddns_cf_email", ddns_payload.get("cf_email"))
            put_str("ddns_zone_id", ddns_payload.get("zone_id"))
            put_str("ddns_ali_ak", ddns_payload.get("ali_ak"))
            put_bool("ddns_auto_create", ddns_payload.get("auto_create"))
            records_payload = ddns_payload.get("records")
            if records_payload is not None:
                if not isinstance(records_payload, list):
                    raise ValueError("DDNS 记录名需要是列表")
                cleaned: list[str] = []
                seen: set[str] = set()
                for item in records_payload:
                    name = str(item or "").strip()
                    if not name or name.lower() in seen:
                        continue
                    # 和解析层用同一把尺子：不带点的值存进去，ddns.records() 会当它
                    # 不存在，界面显示「未配置」、DDNS 也静默不动，只在日志里留一句。
                    if not ddns.is_valid_record(name):
                        raise ValueError(
                            f"DDNS 记录名要是完整域名（至少一层点、不带空格）：{name}"
                        )
                    seen.add(name.lower())
                    cleaned.append(name)
                updates["ddns_records"] = json.dumps(cleaned, ensure_ascii=False)
                # 兼容单记录时代的字段：默认域名永远等于第一条
                updates["ddns_record"] = cleaned[0] if cleaned else ""
            else:
                put_str("ddns_record", ddns_payload.get("record"))
            put_str("ddns_ttl", ddns_payload.get("ttl"))
            put_bool("ddns_proxied", ddns_payload.get("proxied"))
            if ddns_payload.get("cf_token"):
                updates["ddns_cf_token"] = str(ddns_payload["cf_token"])
            if ddns_payload.get("cf_key"):
                updates["ddns_cf_key"] = str(ddns_payload["cf_key"])
            if ddns_payload.get("ali_sk"):
                updates["ddns_ali_sk"] = str(ddns_payload["ali_sk"])

        tg = payload.get("telegram") or {}
        if tg:
            put_bool("notify_tg_enabled", tg.get("enabled"))
            put_str("notify_tg_chat_id", tg.get("chat_id"))
            put_str("notify_tg_proxy", tg.get("proxy"))
            if tg.get("api_base") is not None:
                base_val = str(tg.get("api_base") or "").strip().rstrip("/")
                if base_val and not base_val.startswith(("http://", "https://")):
                    raise ValueError("Telegram 反代地址必须以 http:// 或 https:// 开头")
                updates["notify_tg_api_base"] = base_val
            if tg.get("token"):
                updates["notify_tg_token"] = str(tg["token"])

        wh = payload.get("webhook") or {}
        if wh:
            put_bool("notify_wh_enabled", wh.get("enabled"))
            put_str("notify_wh_url", wh.get("url"))
            put_str("notify_wh_method", wh.get("method"))
            put_str("notify_wh_body", wh.get("body"))
            if wh.get("headers"):
                updates["notify_wh_headers"] = str(wh["headers"])

        bark = payload.get("bark") or {}
        if bark:
            put_bool("notify_bark_enabled", bark.get("enabled"))
            if bark.get("server") is not None:
                srv_val = str(bark.get("server") or "").strip().rstrip("/")
                if srv_val and not srv_val.startswith(("http://", "https://")):
                    raise ValueError("Bark 服务端地址必须以 http:// 或 https:// 开头")
                updates["notify_bark_server"] = srv_val or "https://api.day.app"
            put_str("notify_bark_group", bark.get("group"))
            put_str("notify_bark_sound", bark.get("sound"))
            if bark.get("level") is not None:
                lvl = str(bark.get("level") or "auto").strip()
                if lvl not in ("active", "timeSensitive", "passive", "critical", "auto"):
                    raise ValueError("Bark 通知级别不支持")
                updates["notify_bark_level"] = lvl
            if bark.get("icon") is not None:
                icon_val = str(bark.get("icon") or "").strip()
                if icon_val and not icon_val.startswith(("http://", "https://")):
                    raise ValueError("Bark 图标地址必须以 http:// 或 https:// 开头")
                updates["notify_bark_icon"] = icon_val
            if bark.get("key"):
                srv_parsed, key_parsed = notify.parse_bark_target(
                    updates.get("notify_bark_server") or str(bark.get("server") or ""),
                    str(bark["key"]),
                )
                if not key_parsed:
                    raise ValueError("Bark Device Key 格式不正确")
                updates["notify_bark_key"] = key_parsed
                if str(bark["key"]).strip().startswith(("http://", "https://")):
                    updates["notify_bark_server"] = srv_parsed

        probe_changed = False
        pr = payload.get("probe") or {}
        if pr:
            pr_enabled = bool(pr.get("enabled"))
            put_bool("probe_enabled", pr_enabled)
            if pr.get("url") is not None:
                raw_url = str(pr.get("url") or "").strip()
                if raw_url:
                    updates["probe_url"] = probe.validate_hub_url(raw_url)
                elif pr_enabled:
                    raise ValueError("启用 Monitor 探针时必须填写 Hub 地址")
                else:
                    updates["probe_url"] = ""
            if pr.get("auth_mode") is not None:
                am = str(pr.get("auth_mode") or "none").strip().lower()
                if am not in ("none", "password", "cookie"):
                    raise ValueError("探针认证方式只能是 none / password / cookie")
                updates["probe_auth_mode"] = am
            if pr.get("password"):
                updates["probe_password"] = str(pr["password"]).strip()
            if pr.get("cookie"):
                updates["probe_cookie"] = str(pr["cookie"]).strip()
            if pr.get("headers") is not None and str(pr.get("headers") or "").strip():
                hdr_raw = str(pr["headers"]).strip()
                probe.parse_custom_headers(hdr_raw)
                updates["probe_headers"] = hdr_raw
            if pr.get("clear_headers"):
                updates["probe_headers"] = ""
            if pr.get("poll_interval") is not None:
                pi = _as_int(pr["poll_interval"], "探针轮询间隔")
                if not 3 <= pi <= 60:
                    raise ValueError("探针轮询间隔应在 3–60 秒之间")
                updates["probe_poll_interval"] = str(pi)
            put_bool("probe_auto_match", pr.get("auto_match"))
            if pr.get("burst_mbps") is not None:
                try:
                    bm = float(pr["burst_mbps"] or 0)
                except (TypeError, ValueError):
                    raise ValueError("突发带宽告警阈值必须是数字") from None
                if not math.isfinite(bm) or bm < 0:
                    raise ValueError("突发带宽告警阈值不能为负数")
                updates["probe_burst_mbps"] = "0" if bm == 0 else f"{bm:g}"
            if pr.get("burst_seconds") is not None:
                bs = _as_int(pr["burst_seconds"], "突发持续秒数")
                if not 15 <= bs <= 600:
                    raise ValueError("突发持续秒数应在 15–600 秒之间")
                updates["probe_burst_seconds"] = str(bs)
            put_bool("probe_assist_stop", pr.get("assist_stop"))
            put_bool("probe_adaptive_poll", pr.get("adaptive_poll"))
            if pr.get("ping_hours") is not None:
                ph = _as_int(pr["ping_hours"], "延迟色块窗口")
                if ph not in (1, 6, 24, 168):
                    ph = max(1, min(168, ph))
                updates["probe_ping_hours"] = str(ph)
            probe_changed = True

        bumped_epoch: int | None = None
        new_session_user: str | None = None
        new_username = str(payload.get("new_username") or "").strip()
        new_password = payload.get("new_password")

        # 改用户名 / 改密码都会让所有旧票据失效，别让别的浏览器继续挂着；
        # 当前浏览器在最后重新签一张新票据。
        if new_username:
            if len(new_username) < 3:
                raise ValueError("用户名至少 3 个字符")
            if new_username != repo.get_setting("admin_username"):
                updates["admin_username"] = new_username
                bumped_epoch = int(time.time())
                updates["session_epoch"] = str(bumped_epoch)
                new_session_user = new_username

        if new_password:
            if len(str(new_password)) < 10:
                raise ValueError("新密码至少 10 个字符")
            updates["admin_password"] = security.hash_password(str(new_password))
            bumped_epoch = int(time.time())
            updates["session_epoch"] = str(bumped_epoch)

        if updates:
            # 前端每次保存都会把整张表单发上来，直接按 updates 记事件会写成「等 33 项」。
            # 只把值真的变了的字段记进去，事件里才是本次操作做了什么。
            before = repo.get_settings()
            changed = [
                key
                for key, value in updates.items()
                if str(before.get(key, "")) != str(value) and key not in SETTING_LABELS_SKIP
            ]
            repo.set_settings(updates)
            if "ddns_records" in updates:
                # 记录名列表变了，把表里的行同步一遍（增的补上、删的连绑定一起清掉）
                dns.sync_registry(repo.get_settings())
            if probe_changed:
                if any(k in changed for k in ("probe_url", "probe_auth_mode", "probe_password", "probe_cookie", "probe_enabled")):
                    probe.reset_runtime_state()
                from . import scheduler as _sched
                _sched.wake_probe()
            if changed:
                repo.add_event("system", messages.ev("配置已更新"), f"已保存 / {_setting_labels(changed)}")

        if bumped_epoch is not None:
            # 改用户名 / 改密码的这个浏览器要留住，给它发一张新票据；
            # 改了用户名就用新名字签，否则沿用票据里的 user
            response = JSONResponse({"ok": True, "username": new_session_user or user})
            _attach_session(response, new_session_user or user, bumped_epoch, request=request)
            return response
        return {"ok": True}

    # -- 测试 -----------------------------------------------------------
    @app.post("/api/v1/settings/test/{channel}")
    def test_channel(request: Request, channel: str, payload: dict[str, Any] | None = None, user: str = Depends(require_admin)):  # noqa: ANN202, ARG001
        require_csrf(request)
        # 用前端此刻表单里的草稿来测，而不是已保存的旧配置：
        # 这样改完 token / 主机地址不用先保存就能直接点「测试」。
        config = _config_from_draft(payload or {})
        if channel == "ddns":
            rtypes = {
                str(r["record"]): str(r.get("record_type") or "A")
                for r in repo.list_dns_records()
            }
            result = ddns.test(config, record_types=rtypes)
            return {
                "ok": result.status.startswith("✅"),
                "status": result.status,
                "detail": notify.safe_error(result.detail, config),
            }

        if channel == "probe":
            try:
                return probe.test_connection(config, servers=repo.list_servers())
            except Exception as exc:  # noqa: BLE001
                return {
                    "ok": False,
                    "status": "❌ 连接失败",
                    "detail": notify.safe_error(exc, config),
                }

        if channel not in ("telegram", "webhook", "bark"):
            raise ValueError("未知渠道")
        now_str = dt.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        body_html = (
            "通知渠道连接正常，已做好巡检告警推送准备。\n"
            f"{messages.SEP}\n"
            f"  渠道  <code>{channel}</code>\n"
            f"  时间  <code>{now_str}</code>\n"
            f"  版本  <code>v{settings.VERSION}</code>"
        )
        message = notify.Message(
            kind="test",
            title=f"{settings.BRAND} 通知通道测试",
            html=f"◆ <b>{settings.BRAND} 通知通道测试</b>\n\n{body_html}",
            text=f"通知渠道 {channel} 工作正常（{now_str}）",
            fields={
                "tone": "info",
                "badge": "通道测试",
                "summary": "通知渠道连接正常",
                "body_html": body_html,
                "body_text": f"通知渠道连接正常。\n渠道：{channel}\n时间：{now_str}\n版本：v{settings.VERSION}",
            },
        )
        try:
            notify.send(config, channel, message)
        except Exception as exc:  # noqa: BLE001
            return {"ok": False, "detail": notify.safe_error(exc, config)}
        return {"ok": True, "detail": "已发送"}

    # -- ECS 失联自保保险丝（Dead-Man Local Fuse） -----------------------
    @app.get("/api/v1/fuse/token")
    def get_fuse_token(user: str = Depends(require_full_admin)):  # noqa: ANN202, ARG001
        """返回或自动签发唯一只读保险丝 Token，仅允许访问 GET 接口。"""
        tok = repo.ensure_fuse_token()
        return {"token": tok, "prefix": tok[:14] + "…"}

    @app.post("/api/v1/fuse/token/rotate")
    def rotate_fuse_token(request: Request, user: str = Depends(require_full_admin)):  # noqa: ANN202, ARG001
        require_csrf(request)
        tok = repo.rotate_fuse_token()
        repo.add_event("system", messages.ev("已轮换保险丝只读 Token"), f"新前缀：{tok[:14]}…")
        return {"token": tok, "prefix": tok[:14] + "…"}

    @app.get("/api/v1/fuse/heartbeat/{server_id}")
    def fuse_heartbeat(server_id: int, user: str = Depends(require_admin)):  # noqa: ANN202, ARG001
        """供被控 ECS 定时心跳（支持只读保险丝 Token），返回权威官方 CDT、持久化水位与停机阈值。"""
        snap = guard.snapshot(server_id)
        if snap is None:
            raise HTTPException(status_code=404, detail="实例不存在")
        sid = int(snap["server_id"])
        official = float(snap["official_cdt_gb"])
        est = official

        # 1) 优先叠入 SQLite 持久化的 24h 探针校准水位：即使 Monitor Hub 暂时离线或刚重启，仍保留未入账估算
        try:
            cal = repo.get_probe_calibration(sid)
            if cal is not None:
                cur_month = guard._month_key(int(snap["server_time"]))
                saved_cdt = float(cal.get("last_cdt_gb") or 0.0)
                if str(cal.get("month_key") or "") == cur_month and official >= saved_cdt - 1.0:
                    est = max(est, float(cal.get("watermark_gb") or 0.0))
        except Exception:  # noqa: BLE001
            pass

        # 2) 若 Monitor 探针在线且已匹配，进一步叠加实时在途估算（5s 内存快照缓存，避免并发心跳重算风暴）
        config = repo.get_settings()
        if config.get("probe_enabled") == "1" and (config.get("probe_url") or "").strip():
            try:
                now_f = time.time()
                overlays: dict[int, dict[str, Any]]
                with _FUSE_OV_CACHE_LOCK:
                    if now_f - float(_FUSE_OV_CACHE.get("ts") or 0.0) < 5.0:
                        overlays = dict(_FUSE_OV_CACHE.get("overlays") or {})
                    else:
                        _, overlays = probe.overview_snapshot(repo.list_servers(), config)
                        _FUSE_OV_CACHE["ts"] = now_f
                        _FUSE_OV_CACHE["overlays"] = overlays
                ov = overlays.get(sid)
                if ov and float(ov.get("estimated_total_gb") or 0.0) > 0:
                    est = max(est, float(ov.get("estimated_total_gb") or 0.0))
            except Exception:  # noqa: BLE001
                pass

        # 3) 附带当前换班角色、代际号与安全解封标志，消除开机 1 分钟内旧班次残留自锁
        role_info = owners.active_shift_role(sid, now_ts=float(snap["server_time"]))
        thr_val = float(snap.get("threshold_gb") or 0.0)
        allow_untrap = bool(
            (thr_val <= 0 or official < thr_val)
            and int(snap.get("hold_remaining") or 0) == 0
            and role_info.get("role") in ("duty", "prewarm")
        )
        snap["estimated_total_gb"] = round(est, 3)
        snap["shift_role"] = role_info.get("role", "idle")
        snap["shift_epoch"] = int(role_info.get("epoch") or 0)
        snap["allow_untrap"] = allow_untrap
        return snap

    @app.post("/api/v1/fuse/script")
    def fuse_script(
        request: Request,
        payload: dict[str, Any],
        user: str = Depends(require_full_admin),  # noqa: ANN202, ARG001
    ):
        require_csrf(request)
        try:
            sid = int(payload.get("server_id") or 0)
        except (TypeError, ValueError):
            raise ValueError("请选择目标实例") from None
        srv = repo.get_server(sid)
        if srv is None:
            raise HTTPException(status_code=404, detail="实例不存在")
        raw_tok = str(payload.get("api_token") or "").strip() or repo.ensure_fuse_token()
        return fuse.build_fuse_script(
            srv,
            guard_url=str(payload.get("guard_url") or ""),
            api_token=raw_tok,
            action=str(payload.get("action") or "block_outbound"),
            trigger_mode=str(payload.get("trigger_mode") or "threshold"),
            grace_minutes=int(payload.get("grace_minutes") or 15),
            ssh_port=int(payload.get("ssh_port") or 22),
            rate_mbps=float(payload.get("rate_mbps") or 1.0),
        )

    @app.get("/api/v1/fuse/install/{server_id}")
    def fuse_install_script(
        request: Request,
        server_id: int,
        action: str = "block_outbound",
        trigger_mode: str = "threshold",
        grace_minutes: int = 15,
        ssh_port: int = 22,
        rate_mbps: float = 1.0,
        guard_url: str = "",
        user: str = Depends(require_admin),  # noqa: ANN202, ARG001
    ):
        """输出可直接 `curl ... | sh` 执行的失联自保安装脚本（支持只读 Bearer Token，适配 VNC 短命令粘贴）。"""
        srv = repo.get_server(int(server_id))
        if srv is None:
            raise HTTPException(status_code=404, detail="实例不存在")
        resolved_url = str(guard_url or "").strip()
        if not resolved_url:
            proto = request.headers.get("x-forwarded-proto", "").split(",")[0].strip().lower()
            if proto not in ("http", "https"):
                proto = request.url.scheme or "http"
            host = request.headers.get("x-forwarded-host", "").split(",")[0].strip() or request.headers.get("host", "").strip()
            resolved_url = f"{proto}://{host}" if host else str(request.base_url).rstrip("/")
        raw_tok = _bearer_token(request) or repo.ensure_fuse_token()
        built = fuse.build_fuse_script(
            srv,
            guard_url=resolved_url,
            api_token=raw_tok,
            action=action,
            trigger_mode=trigger_mode,
            grace_minutes=grace_minutes,
            ssh_port=ssh_port,
            rate_mbps=rate_mbps,
        )
        return PlainTextResponse(
            built["installer_script"],
            media_type="text/x-shellscript; charset=utf-8",
            headers={"Cache-Control": "no-store"},
        )

    # -- 事件 -----------------------------------------------------------
    @app.get("/api/v1/events")
    def events(limit: int = 100, kind: str = "", level: str = "", user: str = Depends(require_admin)):  # noqa: ANN202, ARG001
        return {"items": repo.list_events(limit=max(1, min(limit, 500)), kind=kind, level=level)}


# --------------------------------------------------------------------------
# 会话 cookie
# --------------------------------------------------------------------------

def _is_secure_request(request: Request | None) -> bool:
    mode = settings.SECURE_COOKIE
    if mode in ("1", "true", "yes", "on"):
        return True
    if mode in ("0", "false", "no", "off"):
        return False
    if request is None:
        return False
    proto = request.headers.get("x-forwarded-proto", "").split(",")[0].strip().lower()
    if proto == "https":
        return True
    return request.url.scheme == "https"


def _attach_session(
    response: JSONResponse,
    username: str,
    epoch: int | None = None,
    request: Request | None = None,
) -> None:
    token = security.issue_session(username, _session_epoch() if epoch is None else epoch)
    secure = _is_secure_request(request)
    response.set_cookie(
        settings.SESSION_COOKIE,
        token,
        max_age=settings.SESSION_TTL_SECONDS,
        httponly=True,
        secure=secure,
        samesite="lax",
        path="/",
    )
    response.set_cookie(
        settings.CSRF_COOKIE,
        security.new_csrf_token(),
        max_age=settings.SESSION_TTL_SECONDS,
        httponly=False,
        secure=secure,
        samesite="lax",
        path="/",
    )


# --------------------------------------------------------------------------
# 登录限速
# --------------------------------------------------------------------------

def _client_keys(request: Request) -> list[str]:
    """登录限速用的桶：主桶（直连对端）严格，副桶（合法 XFF）放宽。

    只信 X-Forwarded-For 会被「每次伪造一个头就是一个新桶」绕过；只信直连对端
    又会在反向代理后面把所有人塞进同一个桶（Docker 端口映射下 peer 恒为 172.x
    网关），别人连错 8 次、管理员跟着被锁 5 分钟。

    所以两把都记：peer 一把，合法的 XFF 再一把。主桶按正常阈值判，副桶放宽
    `_LOGIN_BACKUP_FACTOR` 倍 —— 伪造 XFF 的攻击者只能把自己编的假桶打满，共用
    的那把网关桶迟早会到顶；正常用户也不会因为邻居手滑就立刻被牵连。
    """
    peer = (request.client.host if request.client else "") or "unknown"
    keys = [peer]
    forwarded = request.headers.get("x-forwarded-for", "").split(",")[0].strip()
    if forwarded and forwarded != peer:
        try:
            ipaddress.ip_address(forwarded)
        except ValueError:
            pass
        else:
            keys.append(forwarded)
    return keys


def _over_limit(client: str, limit: int, now: float) -> bool:
    """清掉窗口外的记录，再判断这个桶是否到顶。调用方必须已持有 _login_lock。"""
    attempts = [t for t in _login_failures.get(client, []) if now - t < LOGIN_WINDOW]
    if attempts:
        _login_failures[client] = attempts
    else:
        _login_failures.pop(client, None)
    return len(attempts) >= limit


def _rate_limited(keys: list[str]) -> bool:
    now = time.time()
    with _login_lock:
        # 顺手清掉过期条目：只清理当前 key 的话，字典会跟着来访 IP 一直长
        if len(_login_failures) > 256:
            for key in [
                k for k, v in _login_failures.items() if not v or now - v[-1] >= LOGIN_WINDOW
            ]:
                _login_failures.pop(key, None)
        if _over_limit(keys[0], LOGIN_MAX_FAILURES, now):
            return True
        return any(
            _over_limit(key, LOGIN_MAX_FAILURES * _LOGIN_BACKUP_FACTOR, now)
            for key in keys[1:]
        )


def _record_failure(keys: list[str]) -> None:
    now = time.time()
    with _login_lock:
        for key in keys:
            _login_failures.setdefault(key, []).append(now)


def _reset_failures(keys: list[str]) -> None:
    with _login_lock:
        for key in keys:
            _login_failures.pop(key, None)
