"""实例归属与只读排班解析（Layer 0 基础原语）。

单机保活 / 联合换班 / 流量均衡三者互斥。
同时收口只读的换班当班判定（duty_at / actual_duty）与在途组查询，
让 dns.py / guard.py 无需反向 import shift.py 或 balance.py，彻底消除循环依赖。
"""

from __future__ import annotations

import calendar
import datetime as dt
import logging
import time
from typing import Any, Callable

from . import repo

log = logging.getLogger("cdt-guard.owners")

KEEPALIVE = "keepalive"
# 换班组的 kind 走线上一贯口径 "group"（和 DNS 目标类型同名），不是 "shift"。
# 前端 owners.ts / ServerPicker / ServersView 都按 "group" 判断。
SHIFT = "group"
BALANCE = "balance"

LABELS = {
    KEEPALIVE: "单机保活",
    SHIFT: "联合换班",
    BALANCE: "流量均衡",
}

# 进行中的编排事件类型（供 dns.py 判定切换期间是否由结算步骤接管 DDNS）
SHIFT_RUNNING_EVENT_KINDS = ("shift_done", "manual", "group_new", "failover", "shift_failover")
BALANCE_RUNNING_EVENT_KINDS = ("balance_switch", "balance_new", "balance_recover")

_TZ_WARNED = False
_TZ_CACHE: dict[str, Any] = {"at": 0.0, "name": ""}


def _timezone(name: str) -> dt.tzinfo:
    """时区名 → tzinfo。取不到就回落 +08:00，并大声警告一次。"""
    global _TZ_WARNED
    try:
        from zoneinfo import ZoneInfo

        return ZoneInfo(name)
    except Exception:
        if not _TZ_WARNED:
            _TZ_WARNED = True
            log.warning("时区 %s 不可用（缺 tzdata？），临时按 UTC+08:00 计算", name)
        return dt.timezone(dt.timedelta(hours=8))


def timezone_name() -> str:
    """系统设置里的时区。duty_at 被界面 / DNS / 手动换班频繁调用，做 5 秒缓存。"""
    now = time.time()
    if _TZ_CACHE["name"] and now - float(_TZ_CACHE["at"]) < 5:
        return str(_TZ_CACHE["name"])
    try:
        name = str(repo.get_setting("timezone") or "").strip() or "Asia/Shanghai"
    except Exception:  # noqa: BLE001
        name = "Asia/Shanghai"
    _TZ_CACHE["at"] = now
    _TZ_CACHE["name"] = name
    return name


def _group_timezone(group: dict[str, Any]) -> str:
    return str(group.get("_timezone") or "").strip() or timezone_name()


def _hhmm_to_minutes(value: str) -> int:
    """'06:00' → 360。非法输入返回 -1。"""
    parts = str(value or "").strip().split(":")
    if len(parts) != 2:
        return -1
    try:
        hour, minute = int(parts[0]), int(parts[1])
    except ValueError:
        return -1
    if not (0 <= hour <= 23 and 0 <= minute <= 59):
        return -1
    return hour * 60 + minute


def is_month_cycle(group: dict[str, Any]) -> bool:
    """排班周期是不是「一月一轮」（组员按天轮换）。"""
    return str(group.get("cycle") or "day") == "month"


def active_members(group: dict[str, Any]) -> list[dict[str, Any]]:
    """启用的成员，按登记顺序。"""
    month = is_month_cycle(group)
    members = [
        member
        for member in group.get("members") or []
        if member.get("enabled")
        and (float(member.get("days") or 0) > 0 if month else float(member.get("hours") or 0) > 0)
    ]
    return sorted(members, key=lambda item: int(item.get("position") or 0))


def _month_layout(
    group: dict[str, Any], year: int, month: int
) -> list[tuple[dict[str, Any], int, int]]:
    """当月排班表：[(成员, 起始日, 结束日)]，日号从 1 开始、含首尾。"""
    members = active_members(group)
    days_in_month = calendar.monthrange(year, month)[1]
    layout: list[tuple[dict[str, Any], int, int]] = []
    cursor = 1
    for index, member in enumerate(members):
        remaining = days_in_month - cursor + 1
        if remaining <= 0:
            break
        span = remaining if index == len(members) - 1 else int(member.get("days") or 0)
        span = min(max(span, 0), remaining)
        if span <= 0:
            continue
        layout.append((member, cursor, cursor + span - 1))
        cursor += span
    return layout


def _is_timetable_group(group: dict[str, Any]) -> bool:
    """组内所有启用成员都填了合法起止时刻，才走「固定时刻表」模式。"""
    members = [m for m in group.get("members") or [] if m.get("enabled")]
    if len(members) < 2:
        return False
    return all(
        _hhmm_to_minutes(m.get("start_time")) >= 0 and _hhmm_to_minutes(m.get("end_time")) >= 0
        for m in members
    )


def _shift_start_ts(now: dt.datetime, start_minutes: int) -> int:
    start_minutes = max(0, start_minutes)
    today_start = now.replace(hour=0, minute=0, second=0, microsecond=0)
    candidate = today_start + dt.timedelta(minutes=start_minutes)
    if candidate > now:
        candidate -= dt.timedelta(days=1)
    return int(candidate.timestamp())


def _duty_at_timetable(group: dict[str, Any], now_ts: float) -> tuple[dict[str, Any], int]:
    members = active_members(group)
    tz_name = _group_timezone(group)
    now = dt.datetime.fromtimestamp(now_ts, _timezone(tz_name))
    minute_of_day = now.hour * 60 + now.minute

    for member in members:
        start = _hhmm_to_minutes(member.get("start_time"))
        end = _hhmm_to_minutes(member.get("end_time"))
        if start < 0 or end < 0:
            continue
        if end > start:
            if start <= minute_of_day < end:
                return member, _shift_start_ts(now, start)
        else:
            if minute_of_day >= start or minute_of_day < end:
                return member, _shift_start_ts(now, start)

    first = members[0]
    return first, _shift_start_ts(now, _hhmm_to_minutes(first.get("start_time")))


def _duty_at_month(group: dict[str, Any], now_ts: float) -> tuple[dict[str, Any], int] | None:
    members = active_members(group)
    if not members:
        return None
    now = dt.datetime.fromtimestamp(now_ts, _timezone(_group_timezone(group)))
    layout = _month_layout(group, now.year, now.month)
    month_start = now.replace(day=1, hour=0, minute=0, second=0, microsecond=0)
    for member, start_day, end_day in layout:
        if start_day <= now.day <= end_day:
            return member, int((month_start + dt.timedelta(days=start_day - 1)).timestamp())
    if not layout:
        return None
    member, start_day, _ = layout[0]
    return member, int((month_start + dt.timedelta(days=start_day - 1)).timestamp())


def duty_at(group: dict[str, Any], now_ts: float) -> tuple[dict[str, Any], int] | None:
    """返回 (当班成员, 该班次开始时间戳)。按 position 顺序循环轮换。"""
    members = active_members(group)
    if len(members) < 2:
        return None

    if is_month_cycle(group):
        return _duty_at_month(group, now_ts)

    if _is_timetable_group(group):
        return _duty_at_timetable(group, now_ts)

    total = sum(float(m["hours"]) for m in members) * 3600
    anchor = float(group.get("anchor_at") or group.get("created_at") or now_ts)
    elapsed = max(0.0, now_ts - anchor)
    cycle_index = int(elapsed // total)
    offset = elapsed - cycle_index * total

    accumulated = 0.0
    for member in members:
        span = float(member["hours"]) * 3600
        if offset < accumulated + span:
            return member, int(anchor + cycle_index * total + accumulated)
        accumulated += span
    last = members[-1]
    return last, int(anchor + cycle_index * total + accumulated - float(last["hours"]) * 3600)


def actual_duty(group: dict[str, Any], now_ts: float) -> tuple[dict[str, Any], int] | None:
    """此刻真正当班的是谁：返回 (当班成员, 该班次开始时间戳)，覆盖故障转移、手动换班与回滚。"""
    picked = duty_at(group, now_ts)
    if picked is None:
        return None
    member, shift_start = picked
    run = repo.get_run(int(group["id"]), str(shift_start)) or {}
    if not (
        run.get("failover")
        or run.get("manual")
        or str(run.get("phase") or "") == "rolled_back"
        or int(run.get("rollback_count") or 0) > 0
    ):
        return member, shift_start
    override = int(run.get("duty_server_id") or 0)
    if not override:
        return member, shift_start
    for candidate in active_members(group):
        if int(candidate["server_id"]) == override:
            return candidate, shift_start
    return member, shift_start


def _next_switch_month(group: dict[str, Any], now_ts: float) -> float:
    """一月一轮：下一班开始 = 当前这段的最后一天结束（次日 0 点）。"""
    tz_name = _group_timezone(group)
    now = dt.datetime.fromtimestamp(now_ts, _timezone(tz_name))
    layout = _month_layout(group, now.year, now.month)
    month_start = now.replace(day=1, hour=0, minute=0, second=0, microsecond=0)
    for _member, start_day, end_day in layout:
        if start_day <= now.day <= end_day:
            return int((month_start + dt.timedelta(days=end_day)).timestamp())
    return int(
        (month_start + dt.timedelta(days=calendar.monthrange(now.year, now.month)[1])).timestamp()
    )


def _next_switch_timetable(group: dict[str, Any], now_ts: float) -> float:
    """固定时刻表模式：下一班开始时刻 = 当前班次的结束时刻。"""
    members = active_members(group)
    tz_name = _group_timezone(group)
    now = dt.datetime.fromtimestamp(now_ts, _timezone(tz_name))
    minute_of_day = now.hour * 60 + now.minute

    for member in members:
        start = _hhmm_to_minutes(member.get("start_time"))
        end = _hhmm_to_minutes(member.get("end_time"))
        if start < 0 or end < 0:
            continue
        if end > start:
            if start <= minute_of_day < end:
                today_start = now.replace(hour=0, minute=0, second=0, microsecond=0)
                return int((today_start + dt.timedelta(minutes=end)).timestamp())
        else:
            if minute_of_day >= start or minute_of_day < end:
                today_start = now.replace(hour=0, minute=0, second=0, microsecond=0)
                candidate = today_start + dt.timedelta(minutes=end)
                if candidate <= now:
                    candidate += dt.timedelta(days=1)
                return int(candidate.timestamp())
    return now_ts + 3600


def next_switch_at(group: dict[str, Any], now_ts: float) -> float | None:
    """下一次计划换班的时间戳（Layer 0 只读原语，供 Pre-Warm 闹钟与前端倒计时共用）。"""
    members = active_members(group)
    if len(members) < 2:
        return None
    if is_month_cycle(group):
        return _next_switch_month(group, now_ts)
    if _is_timetable_group(group):
        return _next_switch_timetable(group, now_ts)

    total = sum(float(m["hours"]) for m in members) * 3600
    anchor = float(group.get("anchor_at") or group.get("created_at") or now_ts)
    elapsed = max(0.0, now_ts - anchor)
    cycle_index = int(elapsed // total)
    offset = elapsed - cycle_index * total
    accumulated = 0.0
    for member in members:
        accumulated += float(member["hours"]) * 3600
        if offset < accumulated:
            return anchor + cycle_index * total + accumulated
    return anchor + (cycle_index + 1) * total


def upcoming_shift(
    group: dict[str, Any], now_ts: float, lead_sec: int
) -> tuple[dict[str, Any], int, int] | None:
    """判断当前是否已进入换班组 Pre-Warm 提前预热窗口。

    返回 `(next_member, next_slot_ts, seconds_until_switch)`；未到预热窗或下一班是同一台则返回 None。
    """
    if lead_sec <= 0 or not group.get("enabled"):
        return None
    nxt = next_switch_at(group, now_ts)
    if nxt is None:
        return None
    remaining = nxt - now_ts
    if not (0.0 < remaining <= float(lead_sec)):
        return None
    cur = actual_duty(group, now_ts)
    upcoming = duty_at(group, nxt + 1.0)
    if upcoming is None:
        return None
    next_member, next_slot_start = upcoming
    if cur is not None and int(cur[0]["server_id"]) == int(next_member["server_id"]):
        return None
    # slot_ts 以 next_slot_start 为准，保证与到点后 duty_at(group, now_ts) 算出的 slot_key 完全一致
    return next_member, int(next_slot_start), int(max(1, round(remaining)))


def active_shift_role(server_id: int, now_ts: float | None = None) -> dict[str, Any]:
    """查询实例在换班组中的实时角色与代际号（供失联自保心跳防误锁使用）。"""
    sid = int(server_id)
    ts = float(now_ts if now_ts is not None else time.time())
    for group in repo.list_groups():
        if not group.get("enabled"):
            continue
        member_ids = {int(m["server_id"]) for m in active_members(group)}
        if sid not in member_ids:
            continue
        gid = int(group["id"])
        picked = actual_duty(group, ts)
        if picked is None:
            continue
        duty_id = int(picked[0]["server_id"])
        run = repo.get_run(gid, str(picked[1])) or {}
        epoch = int(run.get("epoch") or 0)
        if sid == duty_id:
            return {"role": "duty", "epoch": epoch, "group_id": gid}
        if int(run.get("draining_server_id") or 0) == sid and int(run.get("drain_until") or 0) > ts:
            return {"role": "draining", "epoch": epoch, "group_id": gid}
        if int(run.get("prewarm_server_id") or 0) == sid:
            return {"role": "prewarm", "epoch": epoch, "group_id": gid}
        # 下一班的预热 run 可能已单独建行
        lead = int(group.get("prewarm_sec") or 0)
        if str(group.get("pipeline_mode") or "legacy") == "zero_downtime" and lead > 0:
            up = upcoming_shift(group, ts, lead + 60)
            if up is not None:
                next_run = repo.get_run(gid, str(up[1])) or {}
                if (
                    str(next_run.get("phase") or "") == "prewarming"
                    and int(next_run.get("prewarm_server_id") or next_run.get("duty_server_id") or 0) == sid
                ):
                    return {
                        "role": "prewarm",
                        "epoch": int(next_run.get("epoch") or epoch),
                        "group_id": gid,
                    }
        return {"role": "standby", "epoch": epoch, "group_id": gid}
    return {"role": "idle", "epoch": 0, "group_id": 0}


def shift_groups_of_server(server_id: int) -> list[int]:
    """这台机器被哪些启用中的换班组收着。"""
    groups: list[int] = []
    for group in repo.list_groups():
        if not group.get("enabled"):
            continue
        for member in group.get("members") or []:
            if member.get("enabled") and int(member.get("server_id") or 0) == int(server_id):
                groups.append(int(group["id"]))
                break
    return groups


def balance_groups_of_server(server_id: int) -> list[int]:
    """这台机器被哪些启用中的流量均衡组收着。"""
    ids: list[int] = []
    for group in repo.list_balance_groups():
        if not group.get("enabled"):
            continue
        for member in group.get("members") or []:
            if member.get("enabled") and int(member.get("server_id") or 0) == int(server_id):
                ids.append(int(group["id"]))
                break
    return ids


def has_group_standby(
    owner: dict[str, Any] | None,
    server_id: int,
    is_over_limit_fn: Callable[[dict[str, Any]], bool],
) -> bool:
    """判断换班组 / 均衡组是否开启故障转移且存在可接班的健康备用成员。"""
    if not owner or not owner.get("active"):
        return False
    kind = owner.get("kind")
    gid = int(owner.get("group_id") or 0)
    if not gid:
        return False
    if kind == SHIFT:
        group = repo.get_group(gid)
    elif kind == BALANCE:
        group = repo.get_balance_group(gid)
    else:
        return False
    if not group or not group.get("enabled") or not group.get("failover_enabled"):
        return False
    for m in group.get("members") or []:
        mid = int(m.get("server_id") or 0)
        if mid == int(server_id) or not m.get("enabled"):
            continue
        srv = repo.get_server(mid)
        if not srv:
            continue
        if is_over_limit_fn(srv):
            continue
        return True
    return False


def managed_map() -> dict[int, dict[str, Any]]:
    """server_id -> {kind, id, name, active}。顺序决定优先级：换班 > 均衡 > 保活。"""
    managed: dict[int, dict[str, Any]] = {}
    for group in repo.list_balance_groups():
        duty_id = int((repo.get_balance_state(int(group["id"])) or {}).get("duty_server_id") or 0)
        for member in group.get("members") or []:
            if not member.get("enabled"):
                continue
            managed[int(member["server_id"])] = {
                "kind": BALANCE,
                "group_id": int(group["id"]),
                "name": group.get("name") or "",
                "active": bool(group.get("enabled")),
                "duty": int(member["server_id"]) == duty_id,
            }
    for group in repo.list_groups():
        for member in group.get("members") or []:
            if not member.get("enabled"):
                continue
            managed[int(member["server_id"])] = {
                "kind": SHIFT,
                "group_id": int(group["id"]),
                "name": group.get("name") or "",
                "active": bool(group.get("enabled")),
            }
    for item in repo.list_keepalives():
        server_id = int(item["server_id"])
        if server_id in managed:
            continue
        managed[server_id] = {
            "kind": KEEPALIVE,
            "keepalive_id": int(item["id"]),
            "name": item.get("label") or "",
            "active": bool(item.get("enabled")),
        }
    return managed


def conflict_of(
    server_id: int,
    kind: str,
    target_id: int = 0,
    managed: dict[int, dict[str, Any]] | None = None,
) -> str:
    """这台机器是否已被别的流程占用。空串表示可用。"""
    owner = (managed or managed_map()).get(int(server_id))
    if owner is None:
        return ""
    if owner["kind"] == kind and int(owner.get("group_id") or 0) == int(target_id or 0):
        return ""
    return LABELS.get(owner["kind"], owner["kind"])


def ensure_free(
    server_ids: list[int],
    kind: str,
    target_id: int = 0,
    labels: dict[int, str] | None = None,
) -> None:
    """入组前校验。有冲突就抛 ValueError，文案直接给用户看。"""
    managed = managed_map()
    for server_id in server_ids:
        taken = conflict_of(int(server_id), kind, target_id, managed)
        if not taken:
            continue
        name = (labels or {}).get(int(server_id)) or f"#{server_id}"
        raise ValueError(f"{name} 已加入{taken}，一台实例只能归一个流程管，先移出后再添加")
