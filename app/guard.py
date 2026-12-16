"""独立官方 CDT 流量护盾底座（Layer 1）。

设计原则：
- 对探针（probe）、失联保险丝（fuse）、DDNS、单机保活、联合换班、流量均衡完全无感知（零反向 import）。
- 唯一判停事实源：官方 CDT 账单读数 + 实例通用临时锁 `servers.hold_until`。
- 唯一带锁停机与预停机裁决入口：`stop_server_by_pref` / `limit_stop_server` / `request_prestop`。
- 提供所有编排器共用的阿里云并行刷新、读失败时间线与阈值预警原语。
"""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
import datetime as dt
import logging
import threading
import time
from typing import Any, Callable

from . import aliyun, messages, notify, owners, repo, settings

log = logging.getLogger("cdt-guard.guard")

HOLD_DEFAULT_SEC = 900

# 物理上已停机、可以不再下停机指令的 StoppedMode 取值。
_STOPPED_MODES = {"StopCharging", "KeepCharging", "Stop", "Not-applicable"}
TRANSIENT_STATUS = {"Starting", "Stopping", "Pending"}

# 计费月按阿里云账单口径算，固定 UTC+8（跟部署机器/界面时区设置无关）。
_BILL_TZ = dt.timezone(dt.timedelta(hours=8))

# 连续失败到这个次数才升格为 error；里程碑写入进度避免刷屏。
_READ_ERROR_ESCALATE = 3
_READ_ERROR_MILESTONES = (2, 5, 10, 30, 60)

# 按 server_id 维护细粒度互斥锁，消除探针线程与主巡检线程并发停同一台实例的竞态。
_SERVER_LOCKS_GUARD = threading.Lock()
_SERVER_LOCKS: dict[int, threading.Lock] = {}


def server_lock(server_id: int) -> threading.Lock:
    sid = int(server_id)
    with _SERVER_LOCKS_GUARD:
        lock = _SERVER_LOCKS.get(sid)
        if lock is None:
            lock = threading.Lock()
            _SERVER_LOCKS[sid] = lock
        return lock


# --------------------------------------------------------------------------
# 通用临时锁（持久化在 servers.hold_until，兼容历史 flags.probe_hold:{id}）
# --------------------------------------------------------------------------


def _legacy_hold_key(server_id: int) -> str:
    return f"probe_hold:{int(server_id)}"


def set_hold(
    server_id: int,
    *,
    seconds: int = HOLD_DEFAULT_SEC,
    reason: str = "probe_prestop",
    now_ts: float | None = None,
) -> int:
    """挂上实例防误拉起临时锁（持久化至 servers.hold_until + hold_reason）。返回解锁时间戳。"""
    ts = float(now_ts if now_ts is not None else time.time())
    expire_at = int(ts + max(60, int(seconds)))
    repo.set_server_hold(int(server_id), expire_at, reason=reason)
    # 清理任何历史 flags 旧键，避免双写分叉
    repo.clear_flag(_legacy_hold_key(server_id))
    return expire_at


def clear_soft_hold_if_safe(server: dict[str, Any], *, now_ts: float | None = None) -> bool:
    """在人工切换 / 紧急回滚前安全解除探针预停机软锁（官方 CDT 未超阈值才允许解）。"""
    sid = int(server.get("id") or 0)
    if sid <= 0:
        return False
    expire_at, reason = repo.get_server_hold_info(sid)
    if expire_at <= 0:
        return False
    if reason and reason not in ("probe_prestop",):
        return False
    if _over_threshold(server):
        return False
    clear_hold(sid)
    return True


def is_near_hard_limit(server: dict[str, Any], ratio: float = 0.98) -> bool:
    """判断实例官方 CDT 用量是否逼近停机阈值硬红线（默认 >= 98% 阈值，用于成本熔断覆写）。"""
    used = server.get("traffic_used")
    if used is None:
        return False
    threshold = float(server.get("threshold_gb") or 0)
    return threshold > 0 and float(used) >= threshold * ratio


def clear_hold(server_id: int) -> None:
    """清除实例临时锁（手动开机 / 跨月清零 / 官方反超阈值时调用）。"""
    repo.clear_server_hold(int(server_id))
    repo.clear_flag(_legacy_hold_key(server_id))


_legacy_hold_absent: bool | None = None


def hold_remaining(server_id: int, *, now_ts: float | None = None) -> int:
    """返回实例临时锁剩余秒数；到期自动清理并返回 0。"""
    global _legacy_hold_absent
    sid = int(server_id)
    expire_at = repo.get_server_hold_until(sid)
    used_legacy = False
    if expire_at <= 0:
        from . import db

        if _legacy_hold_absent is None:
            _legacy_hold_absent = (
                db.query_one(
                    "SELECT 1 FROM flags WHERE key >= 'probe_hold:' AND key < 'probe_hold:\uffff' LIMIT 1"
                )
                is None
            )
        if not _legacy_hold_absent:
            legacy_key = _legacy_hold_key(sid)
            row = db.query_one("SELECT created_at FROM flags WHERE key=?", (legacy_key,))
            if row:
                try:
                    expire_at = int(row["created_at"] or 0)
                    used_legacy = True
                except (TypeError, ValueError, KeyError):
                    repo.clear_flag(legacy_key)
                    return 0
    if expire_at <= 0:
        return 0
    ts = float(now_ts if now_ts is not None else time.time())
    rem = int(expire_at - ts)
    if rem <= 0:
        if used_legacy:
            repo.clear_flag(_legacy_hold_key(sid))
        else:
            repo.clear_server_hold(sid)
        return 0
    return rem


def is_held(server_id: int, *, now_ts: float | None = None) -> bool:
    """判断实例是否处于防误拉起临时锁期内。"""
    return hold_remaining(server_id, now_ts=now_ts) > 0


# --------------------------------------------------------------------------
# 时区、文案与状态判定原语（供 guard / keepalive / shift / balance 共用）
# --------------------------------------------------------------------------

_timezone = owners._timezone
timezone_name = owners.timezone_name


def _month_key(ts: int) -> str:
    return dt.datetime.fromtimestamp(ts, _BILL_TZ).strftime("%Y-%m")


def _hms(ts: float, tz_name: str = "Asia/Shanghai") -> str:
    return dt.datetime.fromtimestamp(
        ts, _timezone(tz_name or "Asia/Shanghai")
    ).strftime("%H:%M:%S")


def _retry_interval() -> int:
    try:
        return max(
            30,
            int(
                repo.get_setting(
                    "reconcile_interval", str(settings.RECONCILE_INTERVAL)
                )
            ),
        )
    except Exception:  # noqa: BLE001
        return settings.RECONCILE_INTERVAL


def _brief_exc(exc: Exception | str) -> str:
    if isinstance(exc, Exception):
        text = aliyun.brief_error(exc)
    else:
        text = str(exc).strip()[:140]
    for sep in ("失败：", "失败:", "异常：", "异常:"):
        idx = text.find(sep)
        if 0 <= idx <= 12:
            return text[idx + len(sep):].strip() or text
    return text


def _over_threshold(server: dict[str, Any]) -> bool:
    """仅按官方 CDT 读数判定是否触达停机阈值。"""
    used = server.get("traffic_used")
    if used is None:
        return False
    threshold = float(server.get("threshold_gb") or 0)
    return threshold > 0 and float(used) >= threshold


def is_over_limit(server: dict[str, Any], *, now_ts: float | None = None) -> bool:
    """底座唯一判停事实源：官方 CDT 达线 或 实例正处于未过期的预停机临时锁内。"""
    if _over_threshold(server):
        return True
    sid = int(server.get("id") or 0)
    if sid <= 0:
        return False
    return is_held(sid, now_ts=now_ts)


def _used_gb(server: dict[str, Any]) -> float:
    return float(server.get("traffic_used") or 0)


def _limit_usage(server: dict[str, Any]) -> str:
    return (
        f"已用 {_used_gb(server):.2f} GB"
        f"（阈值 {float(server.get('threshold_gb') or 0):g} GB）"
    )


def _is_stopped_any_mode(server: dict[str, Any]) -> bool:
    if str(server.get("instance_status") or "") != "Stopped":
        return False
    return str(server.get("stopped_mode") or "") in _STOPPED_MODES


def _all_stopped_any_mode(servers: list[dict[str, Any]]) -> bool:
    return all(_is_stopped_any_mode(server) for server in servers)


def stop_mode_of(server: dict[str, Any]) -> str:
    return repo.normalize_stop_mode(server.get("stop_mode"))


def stop_server_by_pref(
    server: dict[str, Any], *, urgent: bool = False, soft_graceful: bool = False
) -> str:
    """全项目统一停机执行器：按实例停机模式执行。

    - urgent=True：超限/熔断强停，按设置附带 ForceStop=True；
    - soft_graceful=True（且 urgent=False）：无损换班排空结束后的常规优雅软停，强制 ForceStop=False，
      避免硬断电制造 TCP/UDP 静默黑洞。
    """
    if urgent:
        force = bool(server.get("force_stop")) or (
            repo.get_setting("force_stop_on_limit", "1") == "1"
        )
    elif soft_graceful:
        force = False
    else:
        force = bool(server.get("force_stop"))
    if stop_mode_of(server) == "Stop":
        return aliyun.call_stop_instance(server, "Stop", fallback=False, force=force)
    return aliyun.call_stop_instance(server, "StopCharging", fallback=True, force=force)


# --------------------------------------------------------------------------
# 巡检异常时间线 & 流量预警
# --------------------------------------------------------------------------


def _resolve_empty_traffic(server: dict[str, Any]) -> float:
    server_id = int(server["id"])
    known = float(server.get("traffic_used") or 0)
    last_ts = repo.last_sample_ts(server_id)
    if known > 0 and last_ts and _month_key(last_ts) == _month_key(int(time.time())):
        flag = f"traffic_empty:{server_id}"
        if not repo.get_flag(flag):
            repo.set_flag(flag)
            repo.add_event(
                "warning",
                messages.ev("流量读数异常", messages.obj_server(str(server.get("label") or ""))),
                f"CDT 未返回流量明细，沿用上次读数 {known:.2f} GB 判定，不按 0 处理",
                level="warning",
                server_id=server_id,
            )
        return known
    return 0.0


def _read_error(
    *,
    server_id: int,
    title: str,
    exc: Exception | str,
    group_id: int = 0,
    tz_name: str = "Asia/Shanghai",
) -> None:
    now = int(time.time())
    brief = _brief_exc(exc)
    interval = _retry_interval()
    event = repo.pending_event(server_id, "read_error")
    key = f"read_err:{server_id}"
    if event is None:
        repo.clear_flag(key)
    count = repo.bump_flag(key)
    if event is None:
        eid = repo.add_event(
            "warning",
            title,
            f"{_hms(now, tz_name)} 巡检失败：{brief}；"
            f"每 {interval} 秒重试，恢复后自动更新",
            level="warning",
            group_id=group_id,
            server_id=server_id,
            status="running",
            pending_kind="read_error",
        )
        repo.add_event_progress(eid, f"第 1 次失败：{brief}")
        return

    eid = int(event["id"])
    repo.update_event(
        eid,
        title=title,
        detail=(
            f"{_hms(now, tz_name)} 仍失败（连续 {count} 次）：{brief}；"
            f"每 {interval} 秒重试"
        ),
    )
    if count in _READ_ERROR_MILESTONES or count == _READ_ERROR_ESCALATE:
        repo.add_event_progress(eid, f"第 {count} 次失败：{brief}")
    if count >= _READ_ERROR_ESCALATE:
        repo.update_event(eid, level="error")


def _read_recovered(
    *,
    server_id: int,
    title: str,
    tz_name: str = "Asia/Shanghai",
) -> None:
    key = f"read_err:{server_id}"
    age = repo.flag_age(key)
    if age < 0:
        return
    count = repo.flag_value(key)
    repo.clear_flag(key)
    event = repo.pending_event(server_id, "read_error")
    if event is None:
        return
    eid = int(event["id"])
    now = int(time.time())
    minutes = max(1, int(round(age / 60)))
    repo.add_event_progress(eid, "已恢复")
    repo.update_event(
        eid,
        title=title,
        detail=(
            f"{_hms(now, tz_name)} 已恢复"
            f"（此前连续失败 {count} 次，持续约 {minutes} 分钟）"
        ),
        level="info",
    )
    repo.finish_event(eid, "done")


def _close_orphan_read_errors(monitored: set[int]) -> None:
    for event in repo.running_pending_events("read_error"):
        server_id = int(event.get("server_id") or 0)
        if server_id and server_id in monitored:
            continue
        eid = int(event["id"])
        if server_id:
            repo.clear_flag(f"read_err:{server_id}")
        repo.update_event(eid, level="info")
        repo.finish_event(
            eid,
            "done",
            detail="对象已不在监控中，巡检告警自动收尾",
        )


def _check_traffic_warn(server: dict[str, Any]) -> None:
    try:
        config = repo.get_settings()
        warn_pct = float(config.get("traffic_warn_pct") or 0)
    except (TypeError, ValueError):
        return
    if not (0 < warn_pct < 100):
        return
    used = server.get("traffic_used")
    threshold = float(server.get("threshold_gb") or 0)
    if used is None or threshold <= 0:
        return
    used_f = float(used)
    server_id = int(server["id"])
    cycle = _month_key(int(time.time()))
    flag = f"traffic_warn:{server_id}:{cycle}"
    warn_gb = threshold * warn_pct / 100.0
    if warn_gb <= used_f < threshold:
        if not repo.get_flag(flag):
            repo.set_flag(flag)
            label = str(server.get("label") or f"#{server_id}")
            pct_now = used_f / threshold * 100.0
            event_id = repo.add_event(
                "traffic_warn",
                messages.ev("流量接近阈值预警", messages.obj_server(label)),
                f"已用 {used_f:.2f} GB / 阈值 {threshold:g} GB（{pct_now:.1f}%，预警线 {warn_pct:g}%）",
                level="warning",
                server_id=server_id,
            )
            if config.get("notify_on_warn", "1") == "1":
                results = notify.send_all(config, messages.traffic_warn(server, warn_pct))
                notify.note_notify(event_id, results)
    elif used_f < threshold * max(0.0, warn_pct - 5.0) / 100.0 and repo.get_flag(flag):
        repo.clear_flag(flag)


# --------------------------------------------------------------------------
# 并行刷新（同 AK 合并 CDT + 100 台/批预取 ECS）
# --------------------------------------------------------------------------


def _format_hold_duration(seconds: int) -> str:
    sec = max(60, int(seconds))
    if sec >= 3600 and sec % 3600 == 0:
        return f"{sec // 3600} 小时"
    if sec >= 3600:
        return f"{sec / 3600:.1f} 小时"
    return f"{max(1, sec // 60)} 分钟"


def _refresh(server: dict[str, Any], with_traffic: bool = True) -> None:
    prev_traffic = server.get("traffic_used")
    if with_traffic:
        real_traffic = aliyun.get_traffic_gb(server)
        empty_reading = real_traffic is None
        traffic = _resolve_empty_traffic(server) if empty_reading else float(real_traffic)
    else:
        empty_reading = False
        traffic = None
    info = aliyun.get_instance(server)
    public_ipv6 = str(getattr(info, "public_ipv6", "") or "")
    repo.update_server_runtime(
        int(server["id"]),
        traffic=traffic,
        status=info.status,
        stopped_mode=info.stopped_mode,
        public_ip=info.public_ip,
        public_ipv6=public_ipv6,
        region_id=info.region_id,
    )
    if with_traffic and not empty_reading:
        est_used: float | None = None
        try:
            if repo.get_settings().get("probe_enabled") == "1":
                cal = repo.get_probe_calibration(int(server["id"]))
                if cal is not None:
                    now_i = int(time.time())
                    saved_cdt = float(cal.get("last_cdt_gb") or 0.0)
                    if str(cal.get("month_key") or "") == _month_key(now_i) and float(traffic) >= saved_cdt - 1.0:
                        est_used = max(float(traffic), float(cal.get("watermark_gb") or 0.0))
        except Exception:  # noqa: BLE001
            est_used = None
        repo.add_sample(int(server["id"]), traffic, info.status, est_used=est_used)
    if (
        with_traffic
        and repo.get_flag(f"traffic_empty:{int(server['id'])}")
        and not empty_reading
    ):
        repo.clear_flag(f"traffic_empty:{int(server['id'])}")
    if traffic is not None:
        server["traffic_used"] = traffic
    server["instance_status"] = info.status
    server["stopped_mode"] = info.stopped_mode
    server["public_ip"] = info.public_ip
    server["public_ipv6"] = public_ipv6
    if info.region_id:
        server["region_id"] = info.region_id
    if with_traffic and not empty_reading and traffic is not None:
        if prev_traffic is not None and float(traffic) < float(prev_traffic) - 1.0:
            # 跨月流量池清零：立刻释放旧账期预停机临时锁，保证月初自动恢复
            clear_hold(int(server["id"]))
        elif _over_threshold(server):
            # 官方 CDT 已追平达线：无缝移交给官方永久判停，清空冗余临时锁
            clear_hold(int(server["id"]))
        _check_traffic_warn(server)


def parallel_refresh(
    servers: list[dict[str, Any]], with_traffic: bool = True
) -> dict[int, Exception | None]:
    if not servers:
        return {}
    if len(servers) == 1 or settings.REFRESH_WORKERS <= 1:
        errors: dict[int, Exception | None] = {}
        for srv in servers:
            sid = int(srv["id"])
            try:
                _refresh(srv, with_traffic=with_traffic)
                errors[sid] = None
            except Exception as exc:  # noqa: BLE001
                errors[sid] = exc
        return errors

    def _run_refresh(srv: dict[str, Any]) -> None:
        from . import db

        try:
            _refresh(srv, with_traffic=with_traffic)
        finally:
            db.close_thread_conn()

    workers = min(settings.REFRESH_WORKERS, len(servers))
    errors = {}
    with aliyun.reconcile_cache():
        aliyun.prefetch_instances(servers)
        with ThreadPoolExecutor(max_workers=workers, thread_name_prefix="cdt-refresh") as pool:
            futures = [
                (int(srv["id"]), pool.submit(_run_refresh, srv))
                for srv in servers
            ]
            for sid, fut in futures:
                try:
                    fut.result()
                    errors[sid] = None
                except Exception as exc:  # noqa: BLE001
                    errors[sid] = exc
    return errors


# --------------------------------------------------------------------------
# 官方 CDT 底座停机执行器 & 闲散机护盾 & 外部增强插件预停机窄接口
# --------------------------------------------------------------------------


def limit_stop_server(
    server_id: int,
    server: dict[str, Any],
    config: dict[str, str],
    scope: str,
) -> bool:
    """单台实例官方超限停机（保活 / 闲散共用）：带锁去重 + 紧急强停 + 事件与推送。"""
    with server_lock(server_id):
        flag = f"limit_stop:{scope}:{server_id}"
        if repo.get_flag(flag):
            return False

        mode = str(server.get("stopped_mode") or "")
        if not _is_stopped_any_mode(server):
            try:
                mode = stop_server_by_pref(server, urgent=True)
            except Exception as exc:  # noqa: BLE001
                err = f"limit_stop_err:{scope}:{server_id}"
                if not repo.get_flag(err):
                    repo.set_flag(err)
                    repo.add_event(
                        "error",
                        messages.ev("流量超限停机失败", messages.obj_server(str(server.get("label") or ""))),
                        aliyun.brief_error(exc),
                        level="error",
                        server_id=server_id,
                    )
                return False
            repo.clear_flag(f"limit_stop_err:{scope}:{server_id}")

        repo.set_flag(flag)
        if scope == messages.SCOPE_KEEPALIVE:
            tail = "保活已暂停"
        else:
            tail = messages.stop_phrase(mode)
        reason = _limit_usage(server)
        stopped_already = _is_stopped_any_mode(server)
        event_id = repo.add_event(
            "limit_stop",
            messages.ev(f"流量超限，{tail}", messages.obj_server(str(server.get("label") or ""))),
            f"等待停机到位 / {reason}",
            level="warning",
            server_id=server_id,
            status="running",
            pending_status="Stopped",
            pending_kind="limit_stop",
        )
        repo.add_event_progress(event_id, _limit_usage(server))
        repo.add_event_progress(
            event_id,
            f"实例已是停机状态（{messages.mode_label(mode) or '已停机'}），未重复下发指令"
            if stopped_already
            else f"已下发停机指令（{messages.mode_label(mode)}）",
        )
        if config.get("notify_on_limit_stop") == "1":
            results = notify.send_all(config, messages.over_limit(server, scope, mode=mode))
            notify.note_notify(event_id, results)
        return True


def reconcile_idle_limits(
    config: dict[str, str],
    now: dt.datetime,  # noqa: ARG001
    grouped: set[int],
    keepalive_ids: set[int],
    *,
    refresh_fn: Callable[[list[dict[str, Any]], bool], dict[int, Exception | None]] | None = None,
) -> list[dict[str, Any]]:
    """闲散实例（未归属保活/换班/均衡）的纯官方 CDT 防超限巡检。"""
    results: list[dict[str, Any]] = []
    tz_name = config.get("timezone") or "Asia/Shanghai"
    idle_servers = [
        srv
        for srv in repo.list_servers(decrypt_secret=True)
        if int(srv["id"]) not in grouped and int(srv["id"]) not in keepalive_ids
    ]
    refresher = refresh_fn or parallel_refresh
    refresh_errors = refresher(idle_servers, True)
    for server in idle_servers:
        server_id = int(server["id"])
        label = str(server.get("label") or f"#{server_id}")
        exc = refresh_errors.get(server_id)
        if exc is not None:
            _read_error(
                server_id=server_id,
                title=messages.ev("状态巡检异常", messages.obj_server(label)),
                exc=exc,
                tz_name=tz_name,
            )
            continue
        _read_recovered(
            server_id=server_id,
            title=messages.ev("状态巡检已恢复", messages.obj_server(label)),
            tz_name=tz_name,
        )
        if _over_threshold(server):
            clear_hold(server_id)
            if limit_stop_server(server_id, server, config, messages.SCOPE_IDLE):
                results.append({"idle": server_id, "over_limit": True})
        elif repo.get_flag(f"limit_stop:{messages.SCOPE_IDLE}:{server_id}"):
            repo.clear_flag(f"limit_stop:{messages.SCOPE_IDLE}:{server_id}")
    return results


def request_prestop(
    server_id: int,
    *,
    official_gb: float,
    unbilled_gb: float,
    est_gb: float,
    thr_gb: float,
    hold_sec: int = HOLD_DEFAULT_SEC,
    config: dict[str, str] | None = None,
    managed: dict[int, dict[str, Any]] | None = None,
    wake_reconcile: Callable[[], None] | None = None,
    now_ts: float | None = None,
) -> dict[str, Any]:
    """外部增强模块（如 Monitor 探针）唯一可调用的预停机裁决入口。

    全程持有 server_lock(server_id)：
    1. 实时向官方 CDT 发起 Double-Check，若检测到跨月清零则立刻撤销并释放锁；
    2. 写入 `servers.hold_until` 临时锁，防止保活/换班在官方账单落地前误拉起；
    3. 若归属启用中的换班组/均衡组且存在健康备用机，仅唤醒主对账走无感故障转移（不裸停）；
    4. 否则立刻按实例偏好下发紧急强制停机并推送通知。
    """
    sid = int(server_id)
    cfg = config if config is not None else repo.get_settings()
    with server_lock(sid):
        full_srv = repo.get_server(sid, decrypt_secret=True)
        if full_srv is None:
            return {"action": "missing", "stopped": False}
        label = str(full_srv.get("label") or sid)
        stop_mode = stop_mode_of(full_srv)
        force_stop = bool(full_srv.get("force_stop")) or cfg.get("force_stop_on_limit", "1") == "1"

        # 1) 撞线瞬间官方 CDT Double-Check
        if not settings.DRY_RUN:
            try:
                fresh_gb = aliyun.get_traffic_gb(full_srv)
                if fresh_gb is not None:
                    repo.update_server_runtime(sid, traffic=fresh_gb)
                    if fresh_gb < official_gb - 1.0:
                        clear_hold(sid)
                        return {"action": "month_reset", "stopped": False, "official_gb": float(fresh_gb)}
                    if fresh_gb > official_gb:
                        official_gb = float(fresh_gb)
                        est_gb = max(est_gb, official_gb)
                        unbilled_gb = round(max(0.0, est_gb - official_gb), 3)
            except Exception as exc:  # noqa: BLE001
                log.debug("预停机官方 CDT 复核失败（server=%s）：%s", sid, exc)

        # 2) 挂上底座通用临时锁
        set_hold(sid, seconds=hold_sec, now_ts=now_ts)
        hold_text = _format_hold_duration(hold_sec)

        # 3) 归属组有健康备用机 → 走无感故障转移，不裸停断服
        owner_map = managed if managed is not None else owners.managed_map()
        owner = owner_map.get(sid)
        if owner and owners.has_group_standby(owner, sid, lambda s: is_over_limit(s, now_ts=now_ts)):
            eid = repo.add_event(
                "limit_stop",
                f"探针预触发故障转移（{label}）",
                f"官方 {official_gb:.2f} GB + 探针在途 +{unbilled_gb:.2f} GB ≈ {est_gb:.2f} / {thr_gb:g} GB，已锁定 {hold_text}并调度备用机接管",
                level="warn",
                server_id=sid,
                group_id=int(owner.get("group_id") or 0) or None,
                status="done",
            )
            if wake_reconcile is not None:
                wake_reconcile()
            if cfg.get("notify_on_limit_stop", "1") == "1":
                results = notify.send_all(
                    cfg,
                    messages.probe_assist_stop(
                        full_srv, official_gb, unbilled_gb, est_gb, thr_gb, force_stop=force_stop
                    ),
                )
                notify.note_notify(eid, results)
            return {"action": "failover", "stopped": True}

        # 4) 单机保活 / 闲散手动 / 组内无可用备用机 → 立即强停止损
        try:
            aliyun.stop_instance(full_srv, mode=stop_mode, force=force_stop)
            eid = repo.add_event(
                "limit_stop",
                f"探针辅助预停机 · 等待停机（{label}）",
                f"官方 {official_gb:.2f} GB + 探针在途 +{unbilled_gb:.2f} GB ≈ {est_gb:.2f} / {thr_gb:g} GB（临时锁 {hold_text}，待官方核验/跨月自动解锁）",
                level="warn",
                server_id=sid,
                status="running",
                pending_status="Stopped",
                pending_kind="limit_stop",
            )
            if owner and owner.get("kind") in (owners.SHIFT, owners.BALANCE) and wake_reconcile is not None:
                wake_reconcile()
            if cfg.get("notify_on_limit_stop", "1") == "1":
                results = notify.send_all(
                    cfg,
                    messages.probe_assist_stop(
                        full_srv, official_gb, unbilled_gb, est_gb, thr_gb, force_stop=force_stop
                    ),
                )
                notify.note_notify(eid, results)
            return {"action": "stop", "stopped": True}
        except Exception as exc:  # noqa: BLE001
            log.warning("预停机下发失败（server=%s）：%s", sid, exc)
            repo.add_event(
                "error",
                f"探针辅助预停机失败（{label}）",
                notify.safe_error(exc, cfg),
                level="error",
                server_id=sid,
                status="error",
            )
            return {"action": "error", "stopped": False, "error": str(exc)}


def snapshot(server_id: int) -> dict[str, Any] | None:
    """供外部只读插件（如 ECS 失联自保保险丝）读取权威官方 CDT 锚点与停机阈值。"""
    srv = repo.get_server(int(server_id))
    if srv is None:
        return None
    official = float(srv.get("traffic_used") or 0.0)
    now_ts = int(time.time())
    return {
        "ok": True,
        "server_id": int(srv["id"]),
        "label": str(srv.get("label") or f"#{server_id}"),
        "instance_status": str(srv.get("instance_status") or "Unknown"),
        "official_cdt_gb": round(official, 3),
        "estimated_total_gb": round(official, 3),
        "threshold_gb": round(float(srv.get("threshold_gb") or 0.0), 3),
        "quota_gb": round(float(srv.get("quota_gb") or 0.0), 3),
        "traffic_checked_at": int(srv.get("traffic_checked_at") or 0),
        "hold_remaining": hold_remaining(int(srv["id"])),
        "billing_month": _month_key(now_ts),
        "server_time": now_ts,
    }
