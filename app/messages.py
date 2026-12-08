"""通知文案与事件标题：统一「墨池 · Claude」极简编辑风排版。

设计原则（与 WebUI 保持 100% 术语与视觉一致）：
  1. 术语统一：面向用户一律称「实例」（当班实例 / 停机实例 / 接替实例 / 超限实例 / 离线实例 / 待机实例），
     状态统一译为中文（运行中 / 已停机（节省停机） / 已停机（普通停机））。
  2. 克制留白：告别逐行堆砌 emoji 与粗重横线，标题仅保留一枚语义标记（● 正常 / ▲ 预警 / ■ 紧急 / ◆ 简报），
     正文采用细线分隔（───────────────）与双字对齐键值行，实例 ID 与公网地址使用 <code> 等宽呈现。
  3. 视觉锚点：保留最关键的一眼辨识图标——🟢 当班运行中、🔵 非当班保持运行、⚪ 已停机。
  4. 多端适配：同步写入结构化 fields（tone / badge / summary / body_lines），供 Telegram HTML、
     Bark iOS 锁屏精简正文、暖宣纸 HTML 邮件卡片与 Webhook JSON 各自渲染最佳形态。

本模块只做纯文案拼装，不查库、不调接口。
"""

from __future__ import annotations

import html as html_lib
import re
from typing import Any

from . import aliyun, notify

SEP = "───────────────"

# 阿里云 StoppedMode 统一中文口径（Not-applicable 表示实例不支持节省停机，语义等同普通停机）
MODE_LABELS = {
    "StopCharging": "节省停机",
    "KeepCharging": "普通停机",
    "Stop": "普通停机",
    "Not-applicable": "普通停机",
}

STATUS_LABELS = {
    "Running": "运行中",
    "Stopped": "已停机",
    "Starting": "启动中",
    "Stopping": "停止中",
    "Pending": "等待中",
}

_TAG_RE = re.compile(r"<[^>]+>")
_DDNS_PREFIX_RE = re.compile(r"^[✅⏸❌⚠️🔄🟢⚪\s]+")

# 语义级别 → 标题前缀符号（克制几何符号，与墨池编辑风一致）
TONE_MARK = {
    "ok": "●",
    "warn": "▲",
    "danger": "■",
    "info": "◆",
}


def mode_label(mode: str | None) -> str:
    """StopCharging → 节省停机；KeepCharging / Not-applicable → 普通停机；空值返回空串。"""
    mode = str(mode or "").strip()
    return MODE_LABELS.get(mode, mode) if mode else ""


def stop_phrase(mode: str | None, prefix: str = "已") -> str:
    """「已节省停机 / 已普通停机」，模式未知时退回「已停机」。"""
    label = mode_label(mode)
    return f"{prefix}{label}" if label else f"{prefix}停机"


def status_suffix(status: str | None, stopped_mode: str | None) -> str:
    """事件进度文案括号后缀：Running → （运行中），Stopped → （节省停机 / 普通停机）。"""
    status = str(status or "").strip()
    if not status:
        return ""
    if status == "Running":
        return "（运行中）"
    if status == "Stopped":
        label = mode_label(stopped_mode)
        return f"（{label}）" if label else "（已停机）"
    label = STATUS_LABELS.get(status)
    return f"（{label}）" if label else ""


def result_label(status: str | None, stopped_mode: str | None) -> str:
    """事件概览首段的结果短语。"""
    status = str(status or "").strip()
    if not status:
        return "已完成"
    if status == "Running":
        return "运行中"
    if status == "Stopped":
        label = mode_label(stopped_mode)
        return f"已停止（{label}）" if label else "已停止"
    return STATUS_LABELS.get(status) or status


def stop_tail(servers: list[dict[str, Any]]) -> str:
    """一句话说明整批实例的真实停机模式。"""
    modes = {_mode(s) for s in servers}
    if "-" in modes or "" in modes:
        return "均已停机"
    if modes == {"StopCharging"}:
        return "均已节省停机"
    if len(modes) == 1:
        return f"均已{mode_label(next(iter(modes)))}"
    return "均已停机"


# --------------------------------------------------------------------------
# 字段取值
# --------------------------------------------------------------------------

def _label(server: dict[str, Any]) -> str:
    return html_lib.escape(str(server.get("label") or ""))


def _instance(server: dict[str, Any]) -> str:
    return html_lib.escape(str(server.get("instance_id") or ""))


def _ip(server: dict[str, Any]) -> str:
    ip = str(server.get("public_ip") or "").strip()
    return html_lib.escape(ip) if ip else "—"


def _mode(server: dict[str, Any]) -> str:
    mode = str(server.get("stopped_mode") or "-")
    return "KeepCharging" if mode == "Not-applicable" else mode


def _status(server: dict[str, Any]) -> str:
    """通知正文里的中文实例状态：与 WebUI 口径完全一致。"""
    status = str(server.get("instance_status") or "").strip()
    if not status:
        return "未知"
    if status == "Running":
        return "运行中"
    if status == "Stopped":
        label = mode_label(_mode(server))
        return f"已停机（{label}）" if label and label != "-" else "已停机"
    return STATUS_LABELS.get(status, status)


def _state_icon(server: dict[str, Any]) -> str:
    """运行中 🟢，其余 ⚪。"""
    return "🟢" if str(server.get("instance_status") or "") == "Running" else "⚪"


def standby_icon(server: dict[str, Any]) -> str:
    """非当班成员：保持运行用 🔵，停机用 ⚪，确保 🟢 永远只属于当班实例。"""
    return "🔵" if str(server.get("instance_status") or "") == "Running" else "⚪"


def _used(server: dict[str, Any]) -> float:
    return float(server.get("traffic_used") or 0)


def _clean_ddns(ddns_status: str) -> str:
    raw = str(ddns_status or "").strip()
    cleaned = _DDNS_PREFIX_RE.sub("", raw).strip()
    return html_lib.escape(cleaned or raw or "—")


def _threshold_text(server: dict[str, Any]) -> str:
    try:
        value = float(server.get("threshold_gb") or 0)
    except (TypeError, ValueError):
        return ""
    if value <= 0:
        return ""
    return f"{value:.2f}".rstrip("0").rstrip(".")


def _used_line(server: dict[str, Any]) -> str:
    """超限 / 熔断块里的用量行：附带该实例自己的停机阈值。"""
    line = f"  已用  {_used(server):.2f} GB"
    threshold = _threshold_text(server)
    return f"{line}（阈值 {threshold} GB）" if threshold else line


def traffic_line(server: dict[str, Any]) -> str:
    """常规实例块里的流量行，固定位于「状态」上一行；未采集时显示「—」。"""
    raw = server.get("traffic_used")
    if raw is None or raw == "":
        used = "—"
    else:
        try:
            used = f"{float(raw):.2f} GB"
        except (TypeError, ValueError):
            used = "—"
    return f"  流量  {used}"


# --------------------------------------------------------------------------
# 标题：CDT {事件} · {范围}
# --------------------------------------------------------------------------

SCOPE_GROUP = "换班组"
SCOPE_BALANCE = "均衡组"
SCOPE_KEEPALIVE = "单机保活"
SCOPE_IDLE = "闲散手动"


def scope_tag(group_name: str = "", scope: str = SCOPE_GROUP, note: str = "") -> str:
    """标题后缀范围标注，精炼易扫读（适合 iOS Bark 锁屏与 Telegram 列表）。"""
    label = SCOPE_GROUP if scope in ("", SCOPE_KEEPALIVE, SCOPE_IDLE) else scope
    inner = f"{label}：{group_name}" if group_name else (scope or SCOPE_GROUP)
    if note:
        inner = f"{inner} · {note}"
    return inner


def title_of(
    event: str,
    group_name: str = "",
    scope: str = SCOPE_GROUP,
    note: str = "",
) -> str:
    return f"CDT {event} · {scope_tag(group_name, scope, note)}"


# --------------------------------------------------------------------------
# 事件标题：{结论}（{对象}）
# --------------------------------------------------------------------------

def ev(conclusion: str, obj: str = "") -> str:
    """事件标题。obj 为空时归入「（系统）」。"""
    return f"{conclusion}（{obj or '系统'}）"


def obj_server(label: str) -> str:
    return str(label or "—")


def obj_group(name: str) -> str:
    return f"{SCOPE_GROUP}：{name or '—'}"


def obj_balance(name: str) -> str:
    return f"{SCOPE_BALANCE}：{name or '—'}"


def obj_duty(name: str, label: str) -> str:
    return f"{SCOPE_GROUP}：{name or '—'}，当班 {label or '—'}"


def obj_member(name: str, label: str) -> str:
    return f"{SCOPE_GROUP}：{name or '—'}，成员 {label or '—'}"


def obj_balance_duty(name: str, label: str) -> str:
    return f"{SCOPE_BALANCE}：{name or '—'}，当班 {label or '—'}"


def obj_balance_member(name: str, label: str) -> str:
    return f"{SCOPE_BALANCE}：{name or '—'}，成员 {label or '—'}"


def _build_message(
    kind: str,
    tone: str,
    title: str,
    body_html: str,
    summary: str = "",
    badge: str = "",
) -> notify.Message:
    mark = TONE_MARK.get(tone, "◆")
    title_html = f"{mark} <b>{html_lib.escape(title)}</b>"
    full_html = f"{title_html}\n\n{body_html}"
    plain_body = _TAG_RE.sub("", body_html)
    plain_full = f"{mark} {title}\n\n{plain_body}"
    return notify.Message(
        kind=kind,
        title=title,
        html=full_html,
        text=plain_full,
        fields={
            "tone": tone,
            "badge": badge or title.split(" · ", 1)[0].replace("CDT ", ""),
            "summary": _TAG_RE.sub("", summary).strip(),
            "body_html": body_html,
            "body_text": plain_body,
        },
    )


# --------------------------------------------------------------------------
# 地域中文映射（与前端 web/src/regions.ts 同步）
# --------------------------------------------------------------------------

REGION_LABELS = {
    # -- 中国内地 --
    "cn-qingdao": "华北 1（青岛）",
    "cn-beijing": "华北 2（北京）",
    "cn-zhangjiakou": "华北 3（张家口）",
    "cn-huhehaote": "华北 5（呼和浩特）",
    "cn-wulanchabu": "华北 6（乌兰察布）",
    "cn-hangzhou": "华东 1（杭州）",
    "cn-shanghai": "华东 2（上海）",
    "cn-nanjing": "华东 5（南京-本地地域）",
    "cn-fuzhou": "华东 6（福州-本地地域）",
    "cn-shenzhen": "华南 1（深圳）",
    "cn-heyuan": "华南 2（河源）",
    "cn-guangzhou": "华南 3（广州）",
    "cn-chengdu": "西南 1（成都）",
    "cn-wuhan-lr": "华中 1（武汉-本地地域）",
    # -- 中国港澳台 --
    "cn-hongkong": "中国香港",
    "cn-macau": "中国澳门",
    # -- 亚太 --
    "ap-southeast-1": "新加坡",
    "ap-southeast-2": "澳大利亚（悉尼）",
    "ap-southeast-3": "马来西亚（吉隆坡）",
    "ap-southeast-5": "印度尼西亚（雅加达）",
    "ap-southeast-6": "菲律宾（马尼拉）",
    "ap-southeast-7": "泰国（曼谷）",
    "ap-southeast-8": "马来西亚（柔佛）",
    "ap-northeast-1": "日本（东京）",
    "ap-northeast-2": "韩国（首尔）",
    "ap-south-1": "印度（孟买）",
    # -- 欧洲 --
    "eu-central-1": "德国（法兰克福）",
    "eu-west-1": "英国（伦敦）",
    # -- 美洲 --
    "us-west-1": "美国（硅谷）",
    "us-east-1": "美国（弗吉尼亚）",
    "na-south-1": "墨西哥",
    "sa-east-1": "巴西（圣保罗）",
    # -- 中东 --
    "me-east-1": "阿联酋（迪拜）",
    "me-central-1": "沙特阿拉伯（利雅得）",
}


def _region(server: dict[str, Any]) -> str:
    raw = str(server.get("region_id") or "").strip()
    if not raw:
        return "—"
    return REGION_LABELS.get(raw, raw)


# --------------------------------------------------------------------------
# 实例信息块（统一字段顺序：实例 → 地址 → [解析] → 地域 → 流量/已用 → 状态）
# --------------------------------------------------------------------------

def running_block(
    heading: str,
    server: dict[str, Any],
    ddns_status: str,
    status_text: str | None = None,
    icon: str = "🟢",
) -> str:
    """当班 / 接替实例块。解析行紧贴地址行下方，流量行位于状态行上方。"""
    st = status_text if status_text is not None else "运行中"
    return "\n".join(
        [
            f"{icon} <b>{heading}</b>  {_label(server)}",
            f"  实例  <code>{_instance(server)}</code>",
            f"  地址  <code>{_ip(server)}</code>",
            f"  解析  {_clean_ddns(ddns_status)}",
            f"  地域  {_region(server)}",
            traffic_line(server),
            f"  状态  {st}",
        ]
    )


def stopped_block(
    heading: str, server: dict[str, Any], status_text: str, icon: str = "⚪"
) -> str:
    """停机 / 待机 / 超限 / 离线实例块。"""
    return "\n".join(
        [
            f"{icon} <b>{heading}</b>  {_label(server)}",
            f"  实例  <code>{_instance(server)}</code>",
            f"  地址  <code>{_ip(server)}</code>",
            f"  地域  {_region(server)}",
            traffic_line(server),
            f"  状态  {status_text}",
        ]
    )


def _breaker_block(server: dict[str, Any]) -> str:
    """超限 / 熔断实例块：流量行展示该实例专属阈值。"""
    return "\n".join(
        [
            f"{_state_icon(server)} <b>{_label(server)}</b>",
            f"  实例  <code>{_instance(server)}</code>",
            f"  地址  <code>{_ip(server)}</code>",
            f"  地域  {_region(server)}",
            _used_line(server),
            f"  状态  {_status(server)}",
        ]
    )


def _join_blocks(parts: list[str]) -> str:
    return f"\n{SEP}\n".join(parts)


# --------------------------------------------------------------------------
# 各类通知报告
# --------------------------------------------------------------------------

def shift_done(
    duty: dict[str, Any],
    stopped: list[dict[str, Any]],
    period: str,
    ddns_status: str,
    group_name: str = "",
    delayed: bool = False,
    manual: bool = False,
) -> notify.Message:
    """● 换班完成 / 手动换班完成 / 换班成功（延迟恢复）。"""
    lead = f"当前班次  <b>{html_lib.escape(period)}</b>"
    blocks = [running_block("当班实例", duty, ddns_status)] + [
        stopped_block("停机实例", s, _status(s)) for s in stopped
    ]
    body = f"{lead}\n{SEP}\n{_join_blocks(blocks)}"
    if delayed:
        title = title_of("换班成功", group_name, note="延迟恢复")
    else:
        title = title_of("手动换班完成" if manual else "换班完成", group_name)
    return _build_message("shift_done", "ok", title, body, summary=lead, badge="联合换班")


def shift_failover(
    duty: dict[str, Any],
    over: list[dict[str, Any]],
    standby: list[dict[str, Any]],
    ddns_status: str,
    group_name: str = "",
    reason: str = "traffic",
) -> notify.Message:
    """▲ 故障转移（流量超限或疑被抢占）。"""
    stall = reason == "stall"
    cause = "当班实例疑被抢占且保活超时" if stall else "当班实例流量已达停机阈值"
    taken_label = "离线实例" if stall else "超限实例"
    lead = f"{cause}，已平滑切换至备用实例。"
    parts = [running_block("接替实例", duty, ddns_status)]
    parts += [stopped_block(taken_label, s, _status(s)) for s in over]
    parts += [stopped_block("停机实例", s, _status(s)) for s in standby]
    body = f"{lead}\n{SEP}\n{_join_blocks(parts)}"
    return _build_message(
        "shift_failover", "warn", title_of("故障转移", group_name), body, summary=lead, badge="故障转移"
    )


def _member_id(server: dict[str, Any]) -> int:
    for key in ("server_id", "id"):
        try:
            value = int(server.get(key) or 0)
        except (TypeError, ValueError):
            continue
        if value:
            return value
    return 0


def balance_switch(
    duty: dict[str, Any],
    members: list[dict[str, Any]],
    ddns_status: str,
    group_name: str = "",
    prev: dict[str, Any] | None = None,
    manual: bool = False,
    reason: str = "",
) -> notify.Message:
    """● 流量均衡完成 / 手动均衡完成。"""
    parts = [running_block("当班实例", duty, ddns_status, _status(duty), _state_icon(duty))]
    seen = {_member_id(duty)}
    prev_id = _member_id(prev) if prev else 0
    for member in members:
        member_id = _member_id(member)
        if not member_id or member_id in seen:
            continue
        seen.add(member_id)
        row = prev if prev_id and member_id == prev_id else member
        parts.append(stopped_block("待机实例", row, _status(row), icon=standby_icon(row)))

    if manual:
        lead = "已按手动指令切换至当前累计用量最少的实例。"
    elif reason in ("first", "new"):
        lead = "首次指派完成，已指向累计用量最少的实例。"
    else:
        lead = "当班实例累计用量领先，已切换至用量最少的实例。"

    body = f"{lead}\n{SEP}\n{_join_blocks(parts)}"
    title = title_of("手动均衡完成" if manual else "均衡完成", group_name, scope=SCOPE_BALANCE)
    return _build_message("balance_switch", "ok", title, body, summary=lead, badge="流量均衡")


def balance_failover(
    duty: dict[str, Any],
    over: list[dict[str, Any]],
    members: list[dict[str, Any]],
    ddns_status: str,
    group_name: str = "",
    reason: str = "traffic",
) -> notify.Message:
    """▲ 均衡组故障转移。"""
    stall = reason == "stall"
    cause = "当班实例疑被抢占且多次拉起未果" if stall else "当班实例流量已达停机阈值"
    taken_label = "离线实例" if stall else "超限实例"
    lead = f"{cause}，已交由当前用量最少的实例接替。"

    parts = [running_block("当班实例", duty, ddns_status, _status(duty), _state_icon(duty))]
    seen = {_member_id(duty)}
    for server in over:
        server_id = _member_id(server)
        if server_id in seen:
            continue
        seen.add(server_id)
        parts.append(stopped_block(taken_label, server, _status(server), icon=standby_icon(server)))
    for member in members:
        member_id = _member_id(member)
        if member_id in seen:
            continue
        seen.add(member_id)
        parts.append(stopped_block("待机实例", member, _status(member), icon=standby_icon(member)))

    body = f"{lead}\n{SEP}\n{_join_blocks(parts)}"
    return _build_message(
        "balance_failover",
        "warn",
        title_of("故障转移", group_name, scope=SCOPE_BALANCE),
        body,
        summary=lead,
        badge="故障转移",
    )


def balance_error(
    duty: dict[str, Any] | None,
    minutes: int,
    group_name: str = "",
    reason: str = "",
) -> notify.Message:
    """▲ 均衡异常（超时未就绪）。"""
    lead = f"均衡切换已执行 {minutes} 分钟仍未就绪。"
    header = f"<b>{lead}</b>"
    if reason:
        header += f"\n原因：{html_lib.escape(reason)}"
    parts: list[str] = []
    if duty is not None:
        parts.append(
            "\n".join(
                [
                    f"{_state_icon(duty)} <b>应运行实例</b>  {_label(duty)}",
                    f"  实例  <code>{_instance(duty)}</code>",
                    f"  地址  <code>{_ip(duty)}</code>",
                    f"  地域  {_region(duty)}",
                    traffic_line(duty),
                    f"  状态  {_status(duty)}",
                ]
            )
        )
    body = f"{header}\n{SEP}\n{_join_blocks(parts)}" if parts else header
    return _build_message(
        "balance_error",
        "warn",
        title_of("均衡异常", group_name, scope=SCOPE_BALANCE),
        body,
        summary=lead,
        badge="均衡异常",
    )


def stop_claim(server: dict[str, Any], mode: str | None = None, prefix: str = "已") -> str:
    """仅在真实读回 Stopped 时声称已停机；过渡态如实写「已下发停机指令」。"""
    mode = mode if mode is not None else server.get("stopped_mode")
    if str(server.get("instance_status") or "") == "Stopped":
        return stop_phrase(server.get("stopped_mode") or mode, prefix)
    label = mode_label(mode)
    return f"已下发{label}指令" if label else "已下发停机指令"


def stop_summary(servers: list[dict[str, Any]]) -> str:
    """汇总整批实例的真实停机落位情况。"""
    if not servers:
        return "已下发停机指令"
    done = [s for s in servers if str(s.get("instance_status") or "") == "Stopped"]
    if len(done) == len(servers):
        return stop_tail(servers)
    rest = [s for s in servers if str(s.get("instance_status") or "") != "Stopped"]
    moving = all(
        str(s.get("instance_status") or "") in ("Stopping", "Pending", "Starting")
        for s in rest
    )
    if not done:
        return "已下发停机指令，等待停机到位" if moving else "停机未完成"
    return f"{len(done)} 台已停机，{len(rest)} 台{'停机中' if moving else '未停机'}"


def balance_exhausted(
    servers: list[dict[str, Any]], group_name: str = "", note: str = ""
) -> notify.Message:
    """■ 均衡组全局熔断。"""
    count = "双实例" if len(servers) == 2 else f"{len(servers)} 台实例"
    tail = stop_summary(servers)
    lead = (
        f"当班实例流量已达停机阈值，{note}，已触发全局熔断，{tail}。"
        if note
        else f"{count}流量均已达停机阈值，已触发全局熔断，{tail}。"
    )
    body = f"<b>{html_lib.escape(lead)}</b>\n{SEP}\n{_join_blocks([_breaker_block(s) for s in servers])}"
    return _build_message(
        "balance_breaker",
        "danger",
        title_of("全局熔断", group_name, scope=SCOPE_BALANCE),
        body,
        summary=lead,
        badge="全局熔断",
    )


def breaker(
    servers: list[dict[str, Any]], group_name: str = "", note: str = ""
) -> notify.Message:
    """■ 换班组全局熔断。"""
    count = "双实例" if len(servers) == 2 else f"{len(servers)} 台实例"
    tail = stop_summary(servers)
    lead = (
        f"当班实例流量已达停机阈值，{note}，已触发全局熔断，{tail}。"
        if note
        else f"{count}流量均已达停机阈值，已触发全局熔断，{tail}。"
    )
    body = f"<b>{html_lib.escape(lead)}</b>\n{SEP}\n{_join_blocks([_breaker_block(s) for s in servers])}"
    return _build_message(
        "breaker", "danger", title_of("全局熔断", group_name), body, summary=lead, badge="全局熔断"
    )


def limit_stop(
    server: dict[str, Any],
    group_name: str = "",
    mode: str | None = None,
    scope: str = SCOPE_GROUP,
) -> notify.Message:
    """■ 全局熔断（单台停机：组内未启用故障转移）。"""
    stopped = stop_claim(server, mode, "已强制")
    balance = scope == SCOPE_BALANCE
    who = "该均衡组" if balance else "该换班组"
    action = "立即均衡" if balance else "立即换班"
    lead = f"当班实例流量已达停机阈值，{who}未开启故障转移，{stopped}。"
    hint = f"如需继续服务，请开启故障转移或在面板手动点击「{action}」。"
    body = f"{lead}\n{hint}\n{SEP}\n{_breaker_block(server)}"
    return _build_message(
        "limit_stop",
        "danger",
        title_of("全局熔断", group_name, scope=scope),
        body,
        summary=lead,
        badge="超限熔断",
    )


def over_limit(server: dict[str, Any], scope: str, mode: str | None = None) -> notify.Message:
    """■ 超限停机（单机保活 / 闲散手动）。"""
    stopped = stop_claim(server, mode)
    paused = f"{stopped}并暂停保活" if scope == SCOPE_KEEPALIVE else stopped
    lead = f"流量已达停机阈值，{paused}，不再自动开机。"
    hint = "跨月流量包重置或调高阈值后将自动恢复。"
    body = f"{lead}\n{hint}\n{SEP}\n{_breaker_block(server)}"
    return _build_message(
        "limit_stop",
        "danger",
        title_of("超限停机", scope=scope),
        body,
        summary=lead,
        badge="超限停机",
    )


def recovery(
    server: dict[str, Any],
    ddns_status: str,
    headline: str = "当班实例疑被抢占，已自动恢复运行。",
    kind: str = "recovery",
    group_name: str = "",
    scope: str = SCOPE_GROUP,
) -> notify.Message:
    """● 抢占恢复（单机保活 / 换班组 / 均衡组共用同一版式）。"""
    if kind == "keepalive":
        title = title_of("抢占恢复", scope=SCOPE_KEEPALIVE)
    else:
        title = title_of("抢占恢复", group_name, scope)
    block = "\n".join(
        [
            f"🟢 <b>{_label(server)}</b>",
            f"  实例  <code>{_instance(server)}</code>",
            f"  地址  <code>{_ip(server)}</code>",
            f"  解析  {_clean_ddns(ddns_status)}",
            f"  地域  {_region(server)}",
            traffic_line(server),
            "  状态  运行中",
        ]
    )
    body = f"{html_lib.escape(headline)}\n{SEP}\n{block}"
    return _build_message(kind, "ok", title, body, summary=headline, badge="抢占恢复")


def shift_error(
    duty: dict[str, Any],
    stopped: list[dict[str, Any]],
    minutes: int,
    group_name: str = "",
    ddns_status: str = "",
) -> notify.Message:
    """▲ 换班异常（超时未就绪）。"""
    lead = f"换班指令已执行 {minutes} 分钟仍未就绪，请检查实例状态。"
    duty_lines = [
        f"{_state_icon(duty)} <b>应运行实例</b>  {_label(duty)}",
        f"  实例  <code>{_instance(duty)}</code>",
        f"  地址  <code>{_ip(duty)}</code>",
    ]
    if ddns_status:
        duty_lines.append(f"  解析  {_clean_ddns(ddns_status)}")
    duty_lines.append(f"  地域  {_region(duty)}")
    duty_lines.append(traffic_line(duty))
    duty_lines.append(f"  状态  {_status(duty)}")
    parts = ["\n".join(duty_lines)]

    for server in stopped:
        parts.append(
            "\n".join(
                [
                    f"{_state_icon(server)} <b>应停机实例</b>  {_label(server)}",
                    f"  实例  <code>{_instance(server)}</code>",
                    f"  地址  <code>{_ip(server)}</code>",
                    f"  地域  {_region(server)}",
                    traffic_line(server),
                    f"  状态  {_status(server)}",
                ]
            )
        )
    body = f"<b>{lead}</b>\n{SEP}\n{_join_blocks(parts)}"
    return _build_message(
        "shift_error", "warn", title_of("换班异常", group_name), body, summary=lead, badge="换班异常"
    )


CURRENCY_SIGNS = {
    "CNY": "¥",
    "USD": "$",
    "HKD": "HK$",
    "JPY": "JP¥",
    "EUR": "€",
    "GBP": "£",
}


def _currency_sign(currency: str | None) -> str:
    currency = str(currency or "").strip().upper()
    return CURRENCY_SIGNS.get(currency, f"{currency} " if currency else "")


def _money(value: Any, currency: str | None) -> str:
    if value is None:
        return "—"
    try:
        amount = float(value)
    except (TypeError, ValueError):
        return "—"
    return f"{_currency_sign(currency)}{amount:.2f}"


def _balance_text(server: dict[str, Any]) -> str:
    return _money(server.get("balance_amount"), server.get("billing_currency"))


def report_block(server: dict[str, Any]) -> str:
    """每日简报里的单实例卡片块。"""
    used = _used(server)
    quota = float(server.get("quota_gb") or 0) or aliyun.pool_quota_gb(server.get("region_id"))
    remain = max(0.0, quota - used)
    percent = used / quota * 100 if quota > 0 else 0.0
    level = "正常" if percent < 60 else ("注意" if percent < 90 else "临近阈值")
    dot = "🟢" if percent < 60 else ("🟡" if percent < 90 else "🔴")
    return "\n".join(
        [
            f"{_state_icon(server)} <b>{_label(server)}</b>",
            f"  实例  <code>{_instance(server)}</code>",
            f"  地址  <code>{_ip(server)}</code>",
            f"  地域  {_region(server)}",
            f"  账单  {_money(server.get('monthly_cost'), server.get('billing_currency'))}  ·  余额 {_balance_text(server)}",
            f"  流量  {used:.2f} / {quota:g} GB（余 {remain:.2f} GB）",
            f"  占比  {percent:.1f}%  {dot} {level}",
        ]
    )


def daily_report(servers: list[dict[str, Any]], timestamp: str) -> notify.Message:
    """◆ 每日运行简报。"""
    running = sum(1 for s in servers if str(s.get("instance_status") or "") == "Running")
    lead = f"共纳管 {len(servers)} 台实例（{running} 台运行中） · {timestamp}"
    blocks = _join_blocks([report_block(s) for s in servers])
    body = f"{lead}\n{SEP}\n{blocks}"
    return _build_message(
        "daily_report", "info", "CDT Guard 每日运行简报", body, summary=lead, badge="每日简报"
    )


def traffic_warn(server: dict[str, Any], warn_pct: float) -> notify.Message:
    """▲ 流量提前预警。"""
    used = _used(server)
    threshold = float(server.get("threshold_gb") or 0)
    pct_now = (used / threshold * 100.0) if threshold > 0 else 0.0
    lead = f"当月用量已达停机阈值的 {pct_now:.1f}%（预警线 {warn_pct:g}%），请关注余量。"
    block = "\n".join(
        [
            f"{_state_icon(server)} <b>{_label(server)}</b>",
            f"  实例  <code>{_instance(server)}</code>",
            f"  地址  <code>{_ip(server)}</code>",
            f"  地域  {_region(server)}",
            f"  已用  {used:.2f} GB（停机阈值 {threshold:g} GB）",
            f"  状态  {_status(server)}",
        ]
    )
    body = f"{lead}\n{SEP}\n{block}"
    return _build_message(
        "traffic_warn", "warn", f"CDT 流量预警 · {_label(server)}", body, summary=lead, badge="流量预警"
    )


def probe_burst(
    server: dict[str, Any],
    tx_mbps: float,
    threshold_mbps: float,
    sustained_sec: int,
    unbilled_gb: float = 0.0,
) -> notify.Message:
    """▲ Monitor 探针突发带宽告警（秒级发现异常跑量）。"""
    used = _used(server)
    threshold = float(server.get("threshold_gb") or 0)
    lead = (
        f"出向速率已连续 {sustained_sec}s 维持在 {tx_mbps:.2f} MB/s"
        f"（告警线 {threshold_mbps:g} MB/s），请核查是否存在异常跑量。"
    )
    est_line = f"{used:.2f} GB（探针未入账约 +{unbilled_gb:.2f} GB / 阈值 {threshold:g} GB）"
    block = "\n".join(
        [
            f"{_state_icon(server)} <b>{_label(server)}</b>",
            f"  实例  <code>{_instance(server)}</code>",
            f"  地址  <code>{_ip(server)}</code>",
            f"  出向  {tx_mbps:.2f} MB/s（持续 {sustained_sec}s）",
            f"  用量  {est_line}",
            f"  口径  Monitor 实时探针（仅作预警，计费以阿里云 CDT 为准）",
        ]
    )
    body = f"{lead}\n{SEP}\n{block}"
    return _build_message(
        "probe_burst",
        "warn",
        f"突发带宽告警 · {_label(server)}",
        body,
        summary=lead,
        badge="突发带宽",
    )


def probe_assist_stop(
    server: dict[str, Any],
    official_gb: float,
    unbilled_gb: float,
    estimated_gb: float,
    threshold_gb: float,
    *,
    force_stop: bool = False,
) -> notify.Message:
    """■ 探针辅助预停机护盾触发通知。"""
    lead = (
        f"官方 CDT（{official_gb:.2f} GB）+ 探针未入账估算（+{unbilled_gb:.2f} GB）"
        f"≈ {estimated_gb:.2f} GB，已触及停机阈值 {threshold_gb:g} GB，已提前下发停机指令。"
    )
    mode_text = "强制停机（ForceStop）" if force_stop else "常规停机"
    block = "\n".join(
        [
            f"{_state_icon(server)} <b>{_label(server)}</b>",
            f"  实例  <code>{_instance(server)}</code>",
            f"  地址  <code>{_ip(server)}</code>",
            f"  地域  {_region(server)}",
            f"  官方  {official_gb:.2f} GB（阿里云 CDT 最近同步）",
            f"  估算  {estimated_gb:.2f} GB（含探针 +{unbilled_gb:.2f} GB）",
            f"  动作  {mode_text} · 防止 CDT 延迟窗口超额扣费",
        ]
    )
    body = f"{lead}\n{SEP}\n{block}"
    return _build_message(
        "probe_assist_stop",
        "danger",
        f"探针辅助预停机 · {_label(server)}",
        body,
        summary=lead,
        badge="探针预停机",
    )


def balance_warn(
    server: dict[str, Any], balance: float, currency: str, threshold: float
) -> notify.Message:
    """▲ 账户低余额预警。"""
    lead = f"账户可用余额 {_money(balance, currency)} 低于预警线 {_money(threshold, currency)}，请及时充值。"
    block = "\n".join(
        [
            f"{_state_icon(server)} <b>{_label(server)}</b>",
            f"  实例  <code>{_instance(server)}</code>",
            f"  地域  {_region(server)}",
            f"  余额  {_money(balance, currency)}",
            f"  账单  {_money(server.get('monthly_cost'), currency)}",
        ]
    )
    body = f"{lead}\n{SEP}\n{block}"
    return _build_message(
        "balance_warn", "warn", f"CDT 低余额预警 · {_label(server)}", body, summary=lead, badge="低余额预警"
    )


def cost_warn(
    server: dict[str, Any], cost: float, currency: str, threshold: float, cycle: str
) -> notify.Message:
    """▲ 月账单预算预警。"""
    lead = f"账期 {cycle} 实例消费 {_money(cost, currency)} 已触及预算预警线 {_money(threshold, currency)}。"
    block = "\n".join(
        [
            f"{_state_icon(server)} <b>{_label(server)}</b>",
            f"  实例  <code>{_instance(server)}</code>",
            f"  地域  {_region(server)}",
            f"  账单  {_money(cost, currency)}",
            f"  余额  {_money(server.get('balance_amount'), currency)}",
        ]
    )
    body = f"{lead}\n{SEP}\n{block}"
    return _build_message(
        "cost_warn", "warn", f"CDT 预算预警 · {_label(server)}", body, summary=lead, badge="预算预警"
    )


def shift_period(
    slot_name: str,
    start: str,
    end: str,
) -> str:
    """班次时段文案：班次名称（HH:MM–HH:MM），结束 00:00 展示为 24:00。"""
    slot_name = (slot_name or "").strip()
    start = (start or "").strip()
    end = (end or "").strip()
    if not start and not end:
        return slot_name or "—"
    if not end:
        return f"{slot_name}（{start}）" if slot_name else start
    if end == "00:00" and start != "00:00":
        end = "24:00"
    span = f"{start}–{end}"
    return f"{slot_name}（{span}）" if slot_name else span
