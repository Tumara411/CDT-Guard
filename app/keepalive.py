"""单机保活编排器（Layer 2）。

只依赖 Layer 0（aliyun / messages / owners / repo）与 Layer 1（guard），
与联合换班（shift）、流量均衡（balance）、探针（probe）、DDNS 零直接耦合。
"""

from __future__ import annotations

import calendar
import datetime as dt
from typing import Any, Callable

from . import aliyun, guard, messages, owners, repo

# 保活重试的里程碑：一台机器一天都起不来时，事件只有一条（可以横跨一整天），
# 进度里只在这几个「已尝试次数」上补一行，其余轮次只改事件概要那句。
_KEEPALIVE_RETRY_MARK = "仍未运行（"
_KEEPALIVE_MILESTONES = (3, 10, 30, 100, 300, 1000, 3000)


def keepalive_window(item: dict[str, Any], now: dt.datetime) -> tuple[bool, str]:
    """单机保活的运行窗口：(此刻能不能跑, 人话摘要)。

    两个维度取交集：时段（每天几点到几点，可跨天）与日期（每月几号到几号，不跨月）。
    都为空 = 全天全月，等价于没设窗口。
    """
    start_raw = str(item.get("start_time") or "").strip()
    end_raw = str(item.get("end_time") or "").strip()
    start = owners._hhmm_to_minutes(start_raw) if start_raw else -1
    end = owners._hhmm_to_minutes(end_raw) if end_raw else -1
    timed = start >= 0 and end >= 0 and start != end

    try:
        day_start = int(item.get("start_day") or 0)
        day_end = int(item.get("end_day") or 0)
    except (TypeError, ValueError):
        day_start = day_end = 0
    dated = 1 <= day_start <= day_end <= 31

    parts: list[str] = []
    if timed:
        if end > start:
            end_label = end_raw
        elif end == 0:
            end_label = "24:00"
        else:
            end_label = f"次日 {end_raw}"
        parts.append(f"每天 {start_raw}–{end_label}")
    if dated:
        parts.append(f"{day_start}–{day_end} 日")
    summary = " · ".join(parts)

    if timed:
        minute = now.hour * 60 + now.minute
        if end > start:
            if not (start <= minute < end):
                return False, summary
        else:
            if not (minute >= start or minute < end):
                return False, summary
    if dated:
        month_days = calendar.monthrange(now.year, now.month)[1]
        if not (min(day_start, month_days) <= now.day <= min(day_end, month_days)):
            return False, summary
    return True, summary


def _window_bracket(window_text: str) -> str:
    return f"（{window_text}）" if window_text else ""


def _keepalive_retry_note(
    *,
    server_id: int,
    label: str,
    state_label: str,
    pending: dict[str, Any] | None,
    error: str = "",
    quiet: bool = False,
) -> int:
    tries_key = f"keepalive_tries:{server_id}"
    if pending:
        event_id = int(pending["id"])
        tries = repo.bump_flag(tries_key)
        detail = f"等待开机到位（已尝试 {tries} 次）"
        if error:
            detail += f"；启动指令失败：{error}"
        repo.update_event(event_id, detail=detail)
    else:
        repo.clear_flag(tries_key)
        tries = repo.bump_flag(tries_key)
        detail = f"等待开机到位（已尝试 {tries} 次）"
        if error:
            detail += f"；启动指令失败：{error}"
        event_id = repo.add_event(
            "keepalive_quiet" if quiet else "start",
            messages.ev(
                "单机保活窗口恢复中" if quiet else "单机保活抢占恢复中",
                messages.obj_server(label),
            ),
            detail,
            level="warning",
            server_id=server_id,
            status="running",
            pending_status="Running",
            pending_kind="keepalive",
        )
        repo.add_event_progress(
            event_id,
            f"启动指令失败：{error}" if error else f"已下发开机指令（原状态 {state_label}）",
        )

    if tries in _KEEPALIVE_MILESTONES:
        repo.add_event_progress(
            event_id,
            f"{_KEEPALIVE_RETRY_MARK}{state_label}），已尝试拉起 {tries} 次",
        )
    return event_id


def _close_keepalive_event(server_id: int, label: str, note: str) -> None:
    event = repo.pending_event(server_id, "keepalive")
    repo.clear_flag(f"keepalive_tries:{server_id}")
    if event is None:
        return
    eid = int(event["id"])
    repo.add_event_progress(eid, note)
    repo.update_event(
        eid,
        title=messages.ev("单机保活暂停", messages.obj_server(label)),
        level="info",
        kind="keepalive_pause",
    )
    repo.finish_event(eid, "done", detail=note)


def _keepalive_one_shot(
    server_id: int,
    kind: str,
    title: str,
    summary: str,
    steps: list[str],
    *,
    level: str = "info",
) -> int:
    event_id = repo.add_event(kind, title, "", level=level, server_id=server_id, status="running")
    for text in steps:
        repo.add_event_progress(event_id, text)
    repo.finish_event(event_id, "done", detail=summary)
    return event_id


def _keepalive_pause_note(
    server_id: int,
    label: str,
    window_text: str,
    summary: str,
    steps: list[str],
    *,
    await_stop: bool = False,
) -> None:
    repo.clear_flag(f"keepalive_tries:{server_id}")
    paused = repo.pending_event(server_id, "keepalive_stop")
    if paused is not None:
        for text in steps:
            repo.add_event_progress(int(paused["id"]), text)
        return
    event = repo.pending_event(server_id, "keepalive")
    head = f"已离开运行窗口{_window_bracket(window_text)}，窗口外不再自动拉起"
    if event is not None:
        eid = int(event["id"])
        repo.update_event(eid, title=messages.ev("单机保活窗口暂停", messages.obj_server(label)), level="info")
        if await_stop:
            repo.update_event(eid, kind="keepalive_pause", detail="等待停机到位")
        repo.add_event_progress(eid, head)
        for text in steps:
            repo.add_event_progress(eid, text)
        if await_stop:
            repo.retarget_event(eid, "Stopped", "keepalive_stop")
            return
        repo.finish_event(eid, "done", detail=summary)
        return
    title = messages.ev("单机保活窗口暂停", messages.obj_server(label))
    if await_stop:
        eid = repo.add_event(
            "keepalive_pause",
            title,
            "等待停机到位",
            server_id=server_id,
            status="running",
            pending_status="Stopped",
            pending_kind="keepalive_stop",
        )
        repo.add_event_progress(eid, head)
        for text in steps:
            repo.add_event_progress(eid, text)
        return
    _keepalive_one_shot(
        server_id,
        "keepalive_pause",
        title,
        summary,
        [head, *steps],
    )


def _keepalive_pause_progress(server_id: int, mode: str, *, issued: bool = True) -> None:
    event = repo.latest_server_event(server_id, ("keepalive_pause",), max_age=600)
    if event is None:
        return
    label = messages.mode_label(mode) or "停机"
    done_text = f"已暂停（{label}）"
    if str(event.get("detail") or "") == done_text and str(event.get("status")) == "done":
        return
    step_text = (
        f"已下发停机指令（{label}）" if issued else f"实例已是停机状态（{label}），未重复下发指令"
    )
    repo.add_event_progress(int(event["id"]), step_text)
    if str(event.get("status")) == "running":
        repo.update_event(int(event["id"]), detail=f"等待停机到位（{label}）")
        return
    repo.finish_event(int(event["id"]), "done", detail=done_text)


def _keepalive_rest_recovered(server_id: int, mode: str) -> None:
    event = repo.latest_server_event(server_id, ("keepalive_rest_error",), max_age=3600)
    if event is None:
        return
    label = messages.mode_label(mode) or "停机"
    done_text = f"重试成功，已停机（{label}）"
    if str(event.get("detail") or "") == done_text:
        return
    eid = int(event["id"])
    repo.add_event_progress(eid, done_text)
    repo.update_event(eid, detail=done_text)


def _keepalive_rest_fail_note(server_id: int, label: str, error: str) -> int:
    return repo.add_event(
        "keepalive_rest_error",
        messages.ev("单机保活停机失败", messages.obj_server(label)),
        f"停机指令失败：{error}",
        level="warning",
        server_id=server_id,
    )


def _keepalive_resume_note(server: dict[str, Any], window_text: str, status: str) -> int:
    server_id = int(server["id"])
    label = str(server.get("label") or f"#{server_id}")
    title = messages.ev("单机保活窗口恢复中", messages.obj_server(label))
    done_title = messages.ev("单机保活窗口恢复", messages.obj_server(label))
    head = f"已进入运行窗口{_window_bracket(window_text)}，恢复自动拉起"
    resume_flag = f"keepalive_resume_pending:{server_id}"
    if status == "Stopped":
        try:
            aliyun.start_instance(server)
        except Exception as exc:  # noqa: BLE001
            repo.set_flag(resume_flag)
            return _keepalive_one_shot(
                server_id,
                "keepalive_resume",
                messages.ev("单机保活窗口恢复失败", messages.obj_server(label)),
                "启动指令失败，下一轮重试",
                [head, f"启动指令失败：{guard._brief_exc(exc)}"],
                level="warning",
            )
        repo.clear_flag(resume_flag)
        event_id = repo.add_event(
            "keepalive_quiet",
            title,
            "等待开机到位",
            server_id=server_id,
            status="running",
            pending_status="Running",
            pending_kind="keepalive",
        )
        repo.add_event_progress(event_id, head)
        repo.add_event_progress(event_id, "已下发开机指令（原状态 已停机）")
        repo.clear_flag(f"keepalive_tries:{server_id}")
        repo.bump_flag(f"keepalive_tries:{server_id}")
        return event_id
    if status == "Running":
        repo.clear_flag(resume_flag)
        return _keepalive_one_shot(
            server_id,
            "keepalive_resume",
            done_title,
            "运行中",
            [head, "实例已在运行，无需指令"],
        )
    repo.set_flag(resume_flag)
    return 0


def _keepalive_rest(server: dict[str, Any], window_text: str) -> None:
    """运行窗口外：主动停机，只落事件、不发通知。"""
    server_id = int(server["id"])
    label = str(server.get("label") or f"#{server_id}")
    rest_flag = f"keepalive_rest:{server_id}"
    fail_flag = f"keepalive_rest_fail:{server_id}"
    logged = bool(repo.get_flag(rest_flag))
    was_failed = bool(repo.get_flag(fail_flag))

    if guard._is_stopped_any_mode(server):
        if logged:
            _keepalive_pause_progress(
                server_id, str(server.get("stopped_mode") or ""), issued=False
            )
            return
        repo.set_flag(rest_flag)
        repo.clear_flag(fail_flag)
        mode = str(server.get("stopped_mode") or "")
        if was_failed:
            _keepalive_rest_recovered(server_id, mode)
        _keepalive_pause_note(
            server_id,
            label,
            window_text,
            f"已暂停（{messages.mode_label(mode) or '停机'}）",
            [f"实例已是停机状态（{messages.mode_label(mode) or '已停机'}），未重复下发指令"],
        )
        return

    if str(server.get("instance_status") or "") == "Stopping":
        return

    try:
        mode = guard.stop_server_by_pref(server)
    except Exception as exc:  # noqa: BLE001
        error = guard._brief_exc(exc)
        if not logged and not repo.get_flag(fail_flag):
            repo.set_flag(fail_flag)
            _keepalive_rest_fail_note(server_id, label, error)
        return

    repo.clear_flag(fail_flag)
    if was_failed:
        _keepalive_rest_recovered(server_id, mode)
    if logged:
        _keepalive_pause_progress(server_id, mode)
        return
    repo.set_flag(rest_flag)
    _keepalive_pause_note(
        server_id,
        label,
        window_text,
        "等待停机到位",
        [f"已下发停机指令（{messages.mode_label(mode)}）"],
        await_stop=True,
    )


def reconcile_keepalives(
    config: dict[str, str],
    now: dt.datetime,
    grouped: set[int],
    *,
    refresh_fn: Callable[[list[dict[str, Any]], bool], dict[int, Exception | None]] | None = None,
) -> list[dict[str, Any]]:
    """执行全部启用中的单机保活对账。"""
    results: list[dict[str, Any]] = []
    active_pairs: list[tuple[dict[str, Any], dict[str, Any]]] = []
    for item in repo.list_keepalives():
        server_id = int(item["server_id"])
        if not item.get("enabled"):
            continue
        if server_id in grouped:
            _close_keepalive_event(
                server_id,
                str(item.get("label") or f"#{server_id}"),
                "已由换班组接管，停止保活拉起",
            )
            repo.clear_flag(f"keepalive_resume_pending:{server_id}")
            flag = f"keepalive_conflict:{server_id}"
            if not repo.get_flag(flag):
                repo.set_flag(flag)
                repo.add_event(
                    "warning",
                    messages.ev("单机保活已停用", messages.obj_server(str(item.get("label") or ""))),
                    "已停用：由换班组接管，避免两边互相拉扯",
                    level="warning",
                    server_id=server_id,
                )
            continue

        repo.clear_flag(f"keepalive_conflict:{server_id}")
        server = repo.get_server(server_id, decrypt_secret=True)
        if server is None:
            continue
        active_pairs.append((item, server))

    refresher = refresh_fn or guard.parallel_refresh
    refresh_errors = refresher([srv for _, srv in active_pairs], True)
    tz_name = config.get("timezone") or "Asia/Shanghai"
    for item, server in active_pairs:
        server_id = int(item["server_id"])
        label = str(server.get("label") or f"#{server_id}")
        exc = refresh_errors.get(server_id)
        if exc is not None:
            guard._read_error(
                server_id=server_id,
                title=messages.ev("状态巡检异常", messages.obj_server(label)),
                exc=exc,
                tz_name=tz_name,
            )
            results.append({"keepalive": server_id, "error": str(exc)})
            continue
        guard._read_recovered(
            server_id=server_id,
            title=messages.ev("状态巡检已恢复", messages.obj_server(label)),
            tz_name=tz_name,
        )

        in_window, window_text = keepalive_window(item, now)
        rest_flag = f"keepalive_rest:{server_id}"
        if not in_window:
            _keepalive_rest(server, window_text)
            results.append(
                {
                    "keepalive": server_id,
                    "label": server.get("label"),
                    "status": server.get("instance_status"),
                    "resting": True,
                }
            )
            continue

        # 官方 CDT 超限 → 清理任何预停机临时锁并立即执行强停止损
        if guard._over_threshold(server):
            guard.clear_hold(server_id)
            if guard.limit_stop_server(server_id, server, config, messages.SCOPE_KEEPALIVE):
                results.append({"keepalive": server_id, "over_limit": True})
            _close_keepalive_event(server_id, label, "流量超限，已停机并暂停保活")
            continue

        # 底座通用临时锁（由外部插件如 Monitor 探针触发预停机时写入 servers.hold_until）
        if guard.is_held(server_id):
            _close_keepalive_event(server_id, label, "临时锁生效中，暂缓拉起待官方账单核验")
            results.append({"keepalive": server_id, "probe_held": True})
            continue

        if repo.get_flag(f"limit_stop:{messages.SCOPE_KEEPALIVE}:{server_id}"):
            repo.clear_flag(f"limit_stop:{messages.SCOPE_KEEPALIVE}:{server_id}")

        status = str(server.get("instance_status") or "")
        planned = False
        if repo.get_flag(rest_flag):
            repo.clear_flag(rest_flag)
            repo.clear_flag(f"keepalive_rest_fail:{server_id}")
            _keepalive_resume_note(server, window_text, status)
            planned = True

        if status == "Stopped" and not planned:
            resume_pending = bool(repo.get_flag(f"keepalive_resume_pending:{server_id}"))
            repo.clear_flag(f"keepalive_resume_pending:{server_id}")
            state_label = messages.STATUS_LABELS.get(status, status or "未知")
            pending = repo.pending_event(server_id, "keepalive")
            try:
                aliyun.start_instance(server)
                _keepalive_retry_note(
                    server_id=server_id,
                    label=label,
                    state_label=state_label,
                    pending=pending,
                    quiet=resume_pending,
                )
                if repo.get_flag(f"keepalive_fail:{server_id}"):
                    repo.clear_flag(f"keepalive_fail:{server_id}")
            except Exception as exc:  # noqa: BLE001
                _keepalive_retry_note(
                    server_id=server_id,
                    label=label,
                    state_label=state_label,
                    pending=pending,
                    error=guard._brief_exc(exc),
                    quiet=resume_pending,
                )
        elif status == "Running":
            repo.clear_flag(f"keepalive_tries:{server_id}")
            repo.clear_flag(f"keepalive_resume_pending:{server_id}")
        results.append(
            {
                "keepalive": server_id,
                "label": server.get("label"),
                "status": server.get("instance_status"),
                "traffic": server.get("traffic_used"),
            }
        )
    return results
