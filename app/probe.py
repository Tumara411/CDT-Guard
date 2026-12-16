"""Monitor 探针集成引擎（兼容 https://github.com/monitor-probe/monitor，MIT）。

设计原则（双轨制 · 权威分离）：
  1. 零侵入对接用户已部署的 Monitor Hub，由后端代理拉取并缓存，避免前端 CORS 与凭据泄露；
  2. 阿里云官方 CDT API 始终是账单、配额与默认停机的唯一权威源（Source of Truth）；
  3. Monitor 探针提供秒级实时网速、CPU/内存/磁盘/负载/硬件信息、延迟阶梯色块、
     「CDT 同步延迟窗口未入账估算」、突发带宽告警，以及默认关闭的「探针辅助预停机」护盾。
"""

from __future__ import annotations

import datetime as dt
import ipaddress
import json
import logging
import math
import re
import socket
import statistics
import threading
import time
from collections import deque
from typing import Any
from urllib.parse import urlparse

import requests

from . import guard, repo

log = logging.getLogger("cdt-guard.probe")

SPEED_WINDOW_SEC = 600  # 首屏 10 分钟实时双线网速波纹窗口
HISTORY_CACHE_TTL = 45.0  # 节点历史指标 / 延迟缓存秒数
CDT_LAG_WINDOW_SEC = 24 * 3600  # 阿里云 CDT 账单超长滞后窗口（24 小时），覆盖高峰期 5–6h+ 延迟并约束长期漂移
PROBE_HOLD_SEC = 24 * 3600  # 探针辅助预停机临时锁上限（24 小时），官方追平/跨月/手动开机立即自动解锁
SETTLE_IDLE_SEC = 8 * 3600  # 停机/低速静默满 8 小时视为滞后账单开始落定，触发自动归零校准
SETTLE_CDT_QUIET_SEC = 2 * 3600  # 官方 CDT 连续 2 小时不再上涨，确认滞后账单已全部落定
CALIBRATION_SAVE_SEC = 300  # 校准状态落盘 SQLite 最小节流间隔（5 分钟），关键变更立即落盘
RING_PERSIST_STEP_SEC = 600  # 持久化到 SQLite 的采样环时间步长（10 分钟，24h 仅 ~150 点）
ADAPTIVE_CRUISE_SEC = 300  # 动态变频校准：安全巡航间隔（5 分钟）
ADAPTIVE_FAST_SEC = 30  # 动态变频校准：逼近警戒加密间隔（30 秒）
BURST_COOLDOWN_SEC = 1800  # 同一实例突发带宽告警冷却（30 分钟）
ASSIST_STOP_COOLDOWN_SEC = 900  # 同一实例探针辅助预停机冷却（15 分钟）
LOGIN_FAIL_BACKOFF_SEC = 300.0  # 登录失败退避 5 分钟，避免触发 Monitor 5次/15min 锁定
GIB = float(1024**3)
_BILL_TZ = dt.timezone(dt.timedelta(hours=8))

# Monitor Hub 并发历史查询上限为 4（第 5 个返回 503），这里严格限制为 2
_history_sem = threading.Semaphore(2)
_lock = threading.RLock()

_http = requests.Session()
_http.headers.update(
    {
        "User-Agent": "CDT-Guard/1.1 (+https://github.com/Tumara411/CDT-Guard)",
        "Accept": "application/json",
    }
)

# 实时状态缓存
_state: dict[str, Any] = {
    "url": "",
    "connected": False,
    "last_ok_at": 0.0,
    "last_err_at": 0.0,
    "last_error": "",
    "site_name": "",
    "public_page": None,
    "authed": False,
    "nodes": [],  # 清洗后的标准节点字典列表
    "nodes_by_id": {},  # int -> node dict
    "cookie_token": "",
    "cookie_url": "",
    "cookie_pw_hash": "",
    "login_blocked_until": 0.0,
}

# 近 10 分钟速率环形缓冲：元素为 (ts_float, {node_id: (rx_bps, tx_bps)})
_speed_ring: deque[tuple[float, dict[int, tuple[float, float]]]] = deque(maxlen=400)

# CDT 24h 长滞后校准与单调水位（内存热缓存，同步持久化至 SQLite probe_calibrations）
# server_id -> {node_id, month_key, bias_gb, last_cdt_gb, last_cdt_change_ts, last_tx_gb,
#               last_tx_active_ts, watermark_gb, calibrated_at, calibration_kind, last_saved_ts, ...}
_anchors: dict[int, dict[str, Any]] = {}
# 每台实例单调出向计数与 24h+ 环形快照：server_id -> {node_id, last_raw_tx, last_ts, mono_gb, ring}
_tx_tracks: dict[int, dict[str, Any]] = {}

# 突发带宽持续计时与冷却：server_id -> timestamp
_burst_since: dict[int, float] = {}
_burst_alerted_at: dict[int, float] = {}
_assist_stopped_at: dict[int, float] = {}

# 节点历史 / 延迟短缓存：(url, node_id, hours) -> (fetched_at, payload)
_history_cache: dict[tuple[str, int, int], tuple[float, dict[str, Any]]] = {}
_HISTORY_CACHE_MAX = 128
# Hub 域名 SSRF 解析短期缓存：(host, port) -> monotonic_expires_at
_dns_ok_cache: dict[tuple[str, int], float] = {}

# 云厂商元数据 IP（严禁 SSRF 访问，防止泄露实例 RAM 角色凭据）
_BLOCKED_METADATA_IPS = {
    "169.254.169.254",
    "100.100.100.200",
    "169.254.170.2",
    "fd00:ec2::254",
}

_NORM_RE = re.compile(r"[\s\-_·•/\\()\[\]{}（）【】]+")


def reset_runtime_state(*, clear_db: bool = False) -> None:
    """清空内存缓存（用于配置变更、重启模拟或单元测试隔离）。"""
    with _lock:
        _state.update(
            {
                "url": "",
                "connected": False,
                "last_ok_at": 0.0,
                "last_err_at": 0.0,
                "last_error": "",
                "site_name": "",
                "public_page": None,
                "authed": False,
                "nodes": [],
                "nodes_by_id": {},
                "cookie_token": "",
                "cookie_url": "",
                "cookie_pw_hash": "",
                "login_blocked_until": 0.0,
            }
        )
        _speed_ring.clear()
        _anchors.clear()
        _tx_tracks.clear()
        _burst_since.clear()
        _burst_alerted_at.clear()
        _assist_stopped_at.clear()
        _history_cache.clear()
        _dns_ok_cache.clear()
    if clear_db:
        try:
            repo.clear_probe_calibrations()
        except Exception:  # noqa: BLE001
            pass


def _safe_float(val: Any, default: float = 0.0) -> float:
    try:
        num = float(val)
    except (TypeError, ValueError):
        return default
    if not math.isfinite(num) or num < 0:
        return default
    return num


def _safe_int(val: Any, default: int = 0) -> int:
    try:
        return int(val)
    except (TypeError, ValueError):
        return default


def _norm_name(text: str) -> str:
    return _NORM_RE.sub("", (text or "").strip().lower())


def validate_hub_url(raw_url: str) -> str:
    """校验并规范化 Monitor Hub 根地址，拦截非法协议、内嵌凭据与云元数据 SSRF。"""
    text = (raw_url or "").strip().rstrip("/")
    if not text:
        raise ValueError("Monitor Hub 地址不能为空")
    parsed = urlparse(text)
    if parsed.scheme not in ("http", "https"):
        raise ValueError("Monitor Hub 地址必须以 http:// 或 https:// 开头")
    if not parsed.hostname:
        raise ValueError("Monitor Hub 地址缺少有效主机名")
    if parsed.username or parsed.password:
        raise ValueError("请勿在 URL 中直接内嵌用户名或密码，请使用下方认证配置")
    if parsed.query or parsed.fragment:
        raise ValueError("请填写 Monitor Hub 根地址（不要包含查询参数或 # 锚点）")

    host = parsed.hostname.strip().lower()
    if host in _BLOCKED_METADATA_IPS or host in ("metadata.google.internal", "metadata"):
        raise ValueError("安全策略禁止访问云厂商元数据地址")

    # 若直接填了 IP，立刻校验是否为云元数据 / 链路本地地址
    try:
        ip_obj = ipaddress.ip_address(host)
        if str(ip_obj) in _BLOCKED_METADATA_IPS or ip_obj.is_link_local:
            raise ValueError("安全策略禁止访问链路本地或云元数据 IP")
    except ValueError as exc:
        if "安全策略" in str(exc):
            raise
        # 域名场景：尽力解析一次（结果缓存 300s），阻止指向云元数据 IP 的 DNS 重绑定
        port = parsed.port or (443 if parsed.scheme == "https" else 80)
        now_mono = time.monotonic()
        if _dns_ok_cache.get((host, port), 0.0) <= now_mono:
            try:
                infos = socket.getaddrinfo(host, port)
                for info in infos:
                    addr = info[4][0]
                    if addr in _BLOCKED_METADATA_IPS:
                        raise ValueError("目标域名解析到了云元数据地址，已拒绝连接")
                    try:
                        if ipaddress.ip_address(addr).is_link_local:
                            raise ValueError("目标域名解析到了链路本地地址，已拒绝连接")
                    except ValueError as inner:
                        if "链路本地" in str(inner):
                            raise
                if len(_dns_ok_cache) > 64:
                    _dns_ok_cache.clear()
                _dns_ok_cache[(host, port)] = now_mono + 300.0
            except socket.gaierror:
                # 离线或容器 DNS 尚未就绪时放行格式校验，由实际请求报错
                pass

    base_path = parsed.path.rstrip("/")
    if base_path.endswith("/api"):
        base_path = base_path[:-4]
    netloc = parsed.netloc
    return f"{parsed.scheme}://{netloc}{base_path}"


def parse_custom_headers(raw: str) -> dict[str, str]:
    """解析可选自定义请求头（支持 JSON 对象或多行 Key: Value）。"""
    text = (raw or "").strip()
    if not text:
        return {}
    out: dict[str, str] = {}
    if text.startswith("{"):
        data = json.loads(text)
        if not isinstance(data, dict):
            raise ValueError("自定义请求头 JSON 必须是键值对象")
        for k, v in data.items():
            key = str(k).strip()
            val = str(v).strip()
            if key and "\r" not in key and "\n" not in key and "\r" not in val and "\n" not in val:
                out[key] = val
        return out
    for line in text.splitlines():
        item = line.strip()
        if not item or item.startswith("#"):
            continue
        if ":" not in item:
            raise ValueError(f"自定义请求头格式错误（应为 Key: Value）：{item[:40]}")
        k, v = item.split(":", 1)
        key, val = k.strip(), v.strip()
        if key:
            out[key] = val
    return out


def _build_request_headers(config: dict[str, str], hub_url: str) -> dict[str, str]:
    headers: dict[str, str] = {}
    raw_custom = config.get("probe_headers") or ""
    if raw_custom.strip():
        try:
            headers.update(parse_custom_headers(raw_custom))
        except Exception:
            pass
    auth_mode = (config.get("probe_auth_mode") or "none").strip().lower()
    if auth_mode == "cookie":
        raw_ck = (config.get("probe_cookie") or "").strip()
        if raw_ck:
            ck = raw_ck if "=" in raw_ck else f"monitor_session={raw_ck}"
            existing = headers.get("Cookie") or headers.get("cookie") or ""
            headers["Cookie"] = f"{existing}; {ck}".strip("; ") if existing else ck
    elif auth_mode == "password":
        with _lock:
            token = _state.get("cookie_token") or ""
            same_url = _state.get("cookie_url") == hub_url
        if token and same_url:
            existing = headers.get("Cookie") or headers.get("cookie") or ""
            ck = f"monitor_session={token}"
            headers["Cookie"] = f"{existing}; {ck}".strip("; ") if existing else ck
    return headers


def _extract_session_cookie(resp: requests.Response) -> str:
    tok = resp.cookies.get("monitor_session")
    if tok:
        return str(tok)
    set_ck = resp.headers.get("set-cookie") or ""
    m = re.search(r"monitor_session=([^;\s]+)", set_ck)
    return m.group(1) if m else ""


def _login_with_password(hub_url: str, config: dict[str, str], *, force: bool = False) -> str:
    """使用 Monitor Hub 应急密码登录并缓存 monitor_session Cookie。"""
    password = (config.get("probe_password") or "").strip()
    if not password:
        raise RuntimeError("私有 Hub 密码认证模式未填写应急密码")
    now = time.time()
    with _lock:
        if not force and now < float(_state.get("login_blocked_until") or 0):
            remain = int(_state["login_blocked_until"] - now)
            raise RuntimeError(f"Monitor 登录失败退避中（{remain} 秒后重试，防止触发 Hub 锁定）")

    headers: dict[str, str] = {}
    raw_custom = config.get("probe_headers") or ""
    if raw_custom.strip():
        try:
            headers.update(parse_custom_headers(raw_custom))
        except Exception:
            pass

    resp = _http.post(
        f"{hub_url}/api/auth/login",
        json={"password": password},
        headers=headers,
        timeout=8,
    )
    if resp.status_code in (401, 403, 429):
        with _lock:
            _state["login_blocked_until"] = time.time() + LOGIN_FAIL_BACKOFF_SEC
            _state["cookie_token"] = ""
        msg = (resp.text or "").strip()[:120] or f"HTTP {resp.status_code}"
        raise RuntimeError(f"Monitor 应急密码登录失败：{msg}")
    if not resp.ok:
        raise RuntimeError(f"Monitor 登录接口异常：HTTP {resp.status_code}")
    token = _extract_session_cookie(resp)
    if not token:
        raise RuntimeError("Monitor 登录成功但未返回 monitor_session Cookie")
    with _lock:
        _state["cookie_token"] = token
        _state["cookie_url"] = hub_url
        _state["login_blocked_until"] = 0.0
    return token


def _hub_get_json(
    hub_url: str,
    path: str,
    config: dict[str, str],
    *,
    timeout: float = 8.0,
    allow_login_retry: bool = True,
) -> dict[str, Any]:
    headers = _build_request_headers(config, hub_url)
    auth_mode = (config.get("probe_auth_mode") or "none").strip().lower()
    url = f"{hub_url}{path}"
    resp = _http.get(url, headers=headers, timeout=timeout)
    if resp.status_code == 401 and allow_login_retry and auth_mode == "password":
        _login_with_password(hub_url, config)
        headers = _build_request_headers(config, hub_url)
        resp = _http.get(url, headers=headers, timeout=timeout)
    if resp.status_code == 401:
        raise RuntimeError("Monitor Hub 未开放公开页或认证已失效（HTTP 401）")
    if resp.status_code == 503:
        raise _HubBusyError("Monitor Hub 历史查询繁忙（HTTP 503）")
    if not resp.ok:
        detail = (resp.text or "").strip()[:120]
        raise RuntimeError(f"Monitor Hub 返回 HTTP {resp.status_code}{f'：{detail}' if detail else ''}")
    try:
        data = resp.json()
    except Exception as exc:
        raise RuntimeError("Monitor Hub 返回内容不是有效 JSON（可能被反代拦截）") from exc
    if not isinstance(data, dict):
        raise RuntimeError("Monitor Hub 返回 JSON 格式异常")
    return data


class _HubBusyError(RuntimeError):
    pass


def normalize_node(raw: dict[str, Any]) -> dict[str, Any] | None:
    """清洗单个 Monitor 节点对象，确保异常字段不会污染整体快照。"""
    if not isinstance(raw, dict):
        return None
    nid = _safe_int(raw.get("id"), 0)
    if nid <= 0:
        return None
    m_raw = raw.get("metrics")
    metrics: dict[str, Any] | None = None
    if isinstance(m_raw, dict):
        load_raw = m_raw.get("load")
        if isinstance(load_raw, (list, tuple)) and len(load_raw) >= 3:
            load = [round(_safe_float(load_raw[i]), 2) for i in range(3)]
        else:
            load = [0.0, 0.0, 0.0]
        mem_total = _safe_float(m_raw.get("mem_total") or raw.get("mem_total"))
        mem_used = _safe_float(m_raw.get("mem_used"))
        swap_total = _safe_float(m_raw.get("swap_total") or raw.get("swap_total"))
        swap_used = _safe_float(m_raw.get("swap_used"))
        disk_total = _safe_float(m_raw.get("disk_total") or raw.get("disk_total"))
        disk_used = _safe_float(m_raw.get("disk_used"))
        metrics = {
            "uptime": _safe_int(m_raw.get("uptime"), 0),
            "cpu": round(min(100.0, _safe_float(m_raw.get("cpu"))), 1),
            "load": load,
            "mem_total": mem_total,
            "mem_used": mem_used,
            "mem_pct": round(min(100.0, mem_used / mem_total * 100.0), 1) if mem_total > 0 else 0.0,
            "swap_total": swap_total,
            "swap_used": swap_used,
            "swap_pct": round(min(100.0, swap_used / swap_total * 100.0), 1) if swap_total > 0 else 0.0,
            "disk_total": disk_total,
            "disk_used": disk_used,
            "disk_pct": round(min(100.0, disk_used / disk_total * 100.0), 1) if disk_total > 0 else 0.0,
            "net_rx": _safe_float(m_raw.get("net_rx")),
            "net_tx": _safe_float(m_raw.get("net_tx")),
            "total_rx": _safe_float(m_raw.get("total_rx")),
            "total_tx": _safe_float(m_raw.get("total_tx")),
            "month_rx": _safe_float(m_raw.get("month_rx")),
            "month_tx": _safe_float(m_raw.get("month_tx")),
            "tcp": _safe_int(m_raw.get("tcp"), 0),
            "udp": _safe_int(m_raw.get("udp"), 0),
            "procs": _safe_int(m_raw.get("procs"), 0),
        }

    month_rx = _safe_float(raw.get("month_rx"), metrics["month_rx"] if metrics else 0.0)
    month_tx = _safe_float(raw.get("month_tx"), metrics["month_tx"] if metrics else 0.0)
    total_rx = _safe_float(raw.get("total_rx"), metrics["total_rx"] if metrics else 0.0)
    total_tx = _safe_float(raw.get("total_tx"), metrics["total_tx"] if metrics else 0.0)
    day_rx = _safe_float(raw.get("day_rx"))
    day_tx = _safe_float(raw.get("day_tx"))

    return {
        "id": nid,
        "name": str(raw.get("name") or f"Node-{nid}").strip(),
        "online": bool(raw.get("online")),
        "public": bool(raw.get("public", True)),
        "country": str(raw.get("country") or "").strip().upper(),
        "group": str(raw.get("group") or "").strip(),
        "ip": str(raw.get("ip") or "").strip(),
        "hostname": str(raw.get("hostname") or "").strip(),
        "last_seen": _safe_int(raw.get("last_seen"), 0),
        "last_seen_ago": _safe_int(raw["last_seen_ago"], 0)
        if raw.get("last_seen_ago") is not None
        else None,
        "os": str(raw.get("os") or "").strip(),
        "kernel": str(raw.get("kernel") or "").strip(),
        "arch": str(raw.get("arch") or "").strip(),
        "virt": str(raw.get("virt") or "").strip(),
        "cpu_name": str(raw.get("cpu_name") or "").strip(),
        "cpu_cores": _safe_int(raw.get("cpu_cores"), 0),
        "mem_total": _safe_float(raw.get("mem_total"), metrics["mem_total"] if metrics else 0.0),
        "disk_total": _safe_float(raw.get("disk_total"), metrics["disk_total"] if metrics else 0.0),
        "agent_version": str(raw.get("agent_version") or "").strip(),
        "traffic_mode": str(raw.get("traffic_mode") or "").strip(),
        "traffic_limit": _safe_float(raw.get("traffic_limit")),
        "month_rx": month_rx,
        "month_tx": month_tx,
        "total_rx": total_rx,
        "total_tx": total_tx,
        "day_rx": day_rx,
        "day_tx": day_tx,
        "metrics": metrics,
    }


def _record_speed_sample(nodes: list[dict[str, Any]], now_ts: float) -> None:
    speeds: dict[int, tuple[float, float]] = {}
    for n in nodes:
        m = n.get("metrics")
        if n.get("online") and m:
            speeds[int(n["id"])] = (float(m["net_rx"]), float(m["net_tx"]))
    _speed_ring.append((now_ts, speeds))
    cutoff = now_ts - SPEED_WINDOW_SEC
    while _speed_ring and _speed_ring[0][0] < cutoff:
        _speed_ring.popleft()


def inject_snapshot(
    raw_nodes: list[dict[str, Any]],
    *,
    hub_url: str = "https://monitor.demo.local",
    site_name: str = "Monitor",
    now_ts: float | None = None,
    speed_history: list[tuple[float, dict[int, tuple[float, float]]]] | None = None,
    history_map: dict[tuple[int, int], dict[str, Any]] | None = None,
) -> list[dict[str, Any]]:
    """注入探针快照（供 DRY RUN 演示截图与单元测试使用）。"""
    ts = float(now_ts if now_ts is not None else time.time())
    nodes = [n for item in raw_nodes if (n := normalize_node(item)) is not None]
    with _lock:
        _state.update(
            {
                "url": hub_url.rstrip("/"),
                "connected": True,
                "last_ok_at": ts,
                "last_error": "",
                "site_name": site_name,
                "public_page": True,
                "authed": True,
                "nodes": nodes,
                "nodes_by_id": {n["id"]: n for n in nodes},
            }
        )
        if speed_history is not None:
            _speed_ring.clear()
            for entry in speed_history:
                _speed_ring.append(entry)
        else:
            _record_speed_sample(nodes, ts)
        if history_map:
            for (nid, hrs), payload in history_map.items():
                _cache_history_put((hub_url.rstrip("/"), int(nid), int(hrs)), ts, payload)
    return nodes


def _cache_history_put(key: tuple[str, int, int], ts: float, payload: dict[str, Any]) -> None:
    """写入 _history_cache 并控制容量上限，避免长期运行无限增长。"""
    if len(_history_cache) >= _HISTORY_CACHE_MAX:
        expired = [k for k, (t, _) in _history_cache.items() if (ts - t) >= HISTORY_CACHE_TTL]
        for k in expired:
            _history_cache.pop(k, None)
        while len(_history_cache) >= _HISTORY_CACHE_MAX:
            oldest = min(_history_cache, key=lambda k: _history_cache[k][0])
            _history_cache.pop(oldest, None)
    _history_cache[key] = (ts, payload)


def should_skip_sync_poll(cooldown_sec: float = 15.0) -> bool:
    """最近刚拉取失败且当前无节点缓存时短时退避，避免接口同步等待卡住 UI。"""
    with _lock:
        if _state["nodes"]:
            return False
        err_at = float(_state.get("last_err_at") or 0.0)
        return bool(_state.get("last_error")) and err_at > 0 and (time.time() - err_at) < cooldown_sec


def poll_once(config: dict[str, str], *, now_ts: float | None = None) -> list[dict[str, Any]]:
    """主动拉取一次 Monitor Hub /api/nodes 并更新内存缓存与 10 分钟网速缓冲。"""
    if config.get("probe_enabled") != "1":
        return []
    raw_url = (config.get("probe_url") or "").strip()
    if not raw_url:
        return []
    ts = float(now_ts if now_ts is not None else time.time())
    try:
        hub_url = validate_hub_url(raw_url)
        data = _hub_get_json(hub_url, "/api/nodes", config, timeout=8.0)
        raw_list = data.get("nodes")
        if not isinstance(raw_list, list):
            raise RuntimeError("Monitor Hub /api/nodes 响应缺少 nodes 数组")
        nodes = [n for item in raw_list if (n := normalize_node(item)) is not None]
        with _lock:
            if _state.get("url") and _state.get("url") != hub_url:
                _speed_ring.clear()
                _anchors.clear()
                _tx_tracks.clear()
                _history_cache.clear()
            _state["url"] = hub_url
            _state["connected"] = True
            _state["last_ok_at"] = ts
            _state["last_error"] = ""
            _state["authed"] = bool(data.get("admin")) or (config.get("probe_auth_mode") in ("password", "cookie"))
            _state["nodes"] = nodes
            _state["nodes_by_id"] = {n["id"]: n for n in nodes}
            _record_speed_sample(nodes, ts)
        return nodes
    except Exception as exc:  # noqa: BLE001
        err_text = str(exc)
        with _lock:
            _state["connected"] = False
            _state["last_err_at"] = ts
            _state["last_error"] = err_text
        log.debug("拉取 Monitor 探针失败：%s", err_text)
        return []


def test_connection(config: dict[str, str], servers: list[dict[str, Any]] | None = None) -> dict[str, Any]:
    """测试 Monitor Hub 连接，并返回节点总数、在线数与自动匹配预览。"""
    raw_url = (config.get("probe_url") or "").strip()
    hub_url = validate_hub_url(raw_url)
    auth_mode = (config.get("probe_auth_mode") or "none").strip().lower()
    if auth_mode == "password" and (config.get("probe_password") or "").strip():
        _login_with_password(hub_url, config, force=True)

    site_name = ""
    public_page = None
    authed = False
    try:
        me = _hub_get_json(hub_url, "/api/me", config, timeout=8.0)
        site_name = str(me.get("site_name") or "").strip()
        public_page = bool(me.get("public_page")) if "public_page" in me else None
        authed = bool(me.get("authed"))
    except Exception:
        pass

    data = _hub_get_json(hub_url, "/api/nodes", config, timeout=8.0)
    raw_list = data.get("nodes")
    if not isinstance(raw_list, list):
        raise RuntimeError("Monitor Hub /api/nodes 响应格式异常")
    nodes = [n for item in raw_list if (n := normalize_node(item)) is not None]
    online_count = sum(1 for n in nodes if n["online"])

    now_ts = time.time()
    with _lock:
        _state.update(
            {
                "url": hub_url,
                "connected": True,
                "last_ok_at": now_ts,
                "last_error": "",
                "site_name": site_name,
                "public_page": public_page,
                "authed": authed or bool(data.get("admin")),
                "nodes": nodes,
                "nodes_by_id": {n["id"]: n for n in nodes},
            }
        )
        _record_speed_sample(nodes, now_ts)

    matched_preview: list[dict[str, Any]] = []
    if servers is not None:
        auto = config.get("probe_auto_match", "1") == "1"
        for srv in servers:
            node, mode = match_server_node(srv, nodes, auto_match=auto)
            matched_preview.append(
                {
                    "server_id": int(srv["id"]),
                    "server_label": str(srv.get("label") or ""),
                    "node_id": node["id"] if node else 0,
                    "node_name": node["name"] if node else "",
                    "node_online": bool(node["online"]) if node else False,
                    "match_mode": mode,
                }
            )

    matched_cnt = sum(1 for m in matched_preview if m["node_id"] > 0)
    return {
        "ok": True,
        "status": "✅ 连接正常",
        "detail": (
            f"已连接 {site_name or hub_url}，发现 {len(nodes)} 个节点（{online_count} 在线）"
            + (f"，已匹配 {matched_cnt}/{len(matched_preview)} 台实例" if matched_preview else "")
        ),
        "hub_url": hub_url,
        "site_name": site_name,
        "public_page": public_page,
        "authed": authed,
        "node_count": len(nodes),
        "online_count": online_count,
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
        "matches": matched_preview,
    }


def list_cached_nodes() -> list[dict[str, Any]]:
    with _lock:
        return [dict(n) for n in _state["nodes"]]


def match_server_node(
    server: dict[str, Any],
    nodes: list[dict[str, Any]],
    *,
    auto_match: bool = True,
) -> tuple[dict[str, Any] | None, str]:
    """将一台阿里云 ECS 实例匹配到一个 Monitor 节点。

    返回值：(node_or_none, mode)
      - mode == 'disabled'：用户显式将 monitor_node_id 设为 -1（不绑定）
      - mode == 'manual'  ：手动绑定到指定 monitor_node_id
      - mode == 'ip'      ：按公网 IPv4 / IPv6 精确匹配
      - mode == 'name'    ：按归一化名称匹配
      - mode == 'none'    ：未匹配
    """
    pinned = _safe_int(server.get("monitor_node_id"), 0)
    if pinned < 0:
        return None, "disabled"
    if pinned > 0:
        for n in nodes:
            if int(n["id"]) == pinned:
                return n, "manual"
        return None, "manual_missing"

    if not auto_match or not nodes:
        return None, "none"

    ip4 = str(server.get("public_ip") or "").strip()
    ip6 = str(server.get("public_ipv6") or "").strip().lower()
    if ip4 or ip6:
        for n in nodes:
            nip = str(n.get("ip") or "").strip()
            if not nip:
                continue
            if ip4 and nip == ip4:
                return n, "ip"
            if ip6 and nip.lower() == ip6:
                return n, "ip"

    label_norm = _norm_name(str(server.get("label") or ""))
    if label_norm:
        for n in nodes:
            if _norm_name(str(n.get("name") or "")) == label_norm:
                return n, "name"
    return None, "none"


def _node_tx_counter(node: dict[str, Any]) -> float:
    """读取用于估算 CDT 延迟窗口出向增量的累计字节计数器（优先 month_tx）。"""
    mtx = _safe_float(node.get("month_tx"))
    if mtx > 0:
        return mtx
    m = node.get("metrics") or {}
    mmtx = _safe_float(m.get("month_tx"))
    if mmtx > 0:
        return mmtx
    ttx = _safe_float(node.get("total_tx"))
    if ttx > 0:
        return ttx
    return _safe_float(m.get("total_tx"))


def _node_has_month_tx(node: dict[str, Any]) -> bool:
    if _safe_float(node.get("month_tx")) > 0:
        return True
    m = node.get("metrics") or {}
    return _safe_float(m.get("month_tx")) > 0


def _bill_month_key(ts: float) -> str:
    return dt.datetime.fromtimestamp(ts, _BILL_TZ).strftime("%Y-%m")


def _compact_ring_for_db(ring: deque[tuple[float, float]], ts: float, max_age: int = CDT_LAG_WINDOW_SEC + 7200) -> str:
    """将采样环压缩为紧凑 JSON（约 10 分钟一步，最多 ~180 点），控制单行 SQLite 体积。"""
    if not ring:
        return "[]"
    cutoff = ts - max_age
    pts = [(float(rt), float(rv)) for rt, rv in ring if float(rt) >= cutoff]
    if not pts:
        pts = [(float(ring[-1][0]), float(ring[-1][1]))]
    kept: list[list[float]] = []
    for idx, (rt, rv) in enumerate(pts):
        is_edge = idx == 0 or idx == len(pts) - 1
        if is_edge or not kept:
            kept.append([int(round(rt)), round(rv, 4)])
        else:
            prev_t, prev_v = kept[-1]
            if (rt - prev_t) >= RING_PERSIST_STEP_SEC or abs(rv - prev_v) >= 0.08:
                kept.append([int(round(rt)), round(rv, 4)])
    if len(kept) > 200:
        step = len(kept) / 199.0
        sampled = [kept[min(len(kept) - 1, int(i * step))] for i in range(199)]
        if sampled[-1] != kept[-1]:
            sampled.append(kept[-1])
        kept = sampled
    return json.dumps(kept, separators=(",", ":"))


def _parse_ring_from_db(raw: str) -> deque[tuple[float, float]]:
    ring: deque[tuple[float, float]] = deque(maxlen=1500)
    if not raw:
        return ring
    try:
        items = json.loads(raw)
        if isinstance(items, list):
            for it in items:
                if isinstance(it, (list, tuple)) and len(it) >= 2:
                    ring.append((float(it[0]), float(it[1])))
    except Exception:  # noqa: BLE001
        pass
    return ring


def _prepare_calibration_payload(
    anchor: dict[str, Any], track: dict[str, Any], ts: float, *, force: bool = False
) -> dict[str, Any] | None:
    """在 _lock 内构造校准持久化载荷并更新节流戳；实际 SQLite 写入放到锁外执行。"""
    last_saved = float(anchor.get("last_saved_ts") or 0.0)
    if not force and (ts - last_saved) < CALIBRATION_SAVE_SEC:
        return None
    anchor["last_saved_ts"] = ts
    return {
        "node_id": int(anchor["node_id"]),
        "month_key": str(anchor.get("month_key") or _bill_month_key(ts)),
        "bias_gb": round(float(anchor.get("bias_gb") or 0.0), 4),
        "last_cdt_gb": round(float(anchor.get("cdt_gb") or 0.0), 4),
        "last_cdt_change_ts": int(anchor.get("last_cdt_change_ts") or ts),
        "last_tx_gb": float(track.get("last_raw_tx") or 0.0) / GIB,
        "last_tx_active_ts": int(anchor.get("last_tx_active_ts") or ts),
        "watermark_gb": round(float(anchor.get("watermark_gb") or 0.0), 4),
        "calibrated_at": int(anchor.get("calibrated_at") or ts),
        "calibration_kind": str(anchor.get("calibration_kind") or "init"),
        "ring_json": _compact_ring_for_db(track["ring"], ts),
        "updated_at": int(ts),
    }


def _write_calibration_payload(sid: int, payload: dict[str, Any] | None) -> None:
    if payload is None:
        return
    try:
        repo.upsert_probe_calibration(sid, payload)
    except Exception as exc:  # noqa: BLE001
        log.debug("持久化探针校准状态失败（server=%s）：%s", sid, exc)


def _persist_calibration(sid: int, anchor: dict[str, Any], track: dict[str, Any], ts: float, *, force: bool = False) -> None:
    _write_calibration_payload(sid, _prepare_calibration_payload(anchor, track, ts, force=force))


def _compute_drift_pct(bias_gb: float, cdt_gb: float, watermark_gb: float, has_month_tx: bool) -> float | None:
    """计算可读的探针相对官方偏差率（%）；月中新装探针产生巨大负基线时返回 None 避免误导。"""
    if not has_month_tx:
        return None
    ref = max(cdt_gb, watermark_gb, 0.0)
    if ref < 1.0:
        return None
    if abs(bias_gb) > ref * 0.5:
        return None
    return round((bias_gb / ref) * 100.0, 1)


def _is_mainland_region(region_id: str) -> bool:
    reg = (region_id or "").strip().lower()
    return reg.startswith("cn-") and reg not in ("cn-hongkong", "cn-macao", "cn-taiwan")


def _server_pool_key(server: dict[str, Any]) -> tuple[str, str]:
    """按「阿里云账号 + CDT 共享池（内地 / 非内地）」分组。"""
    ak = str(
        server.get("access_key_id")
        or server.get("access_key_masked")
        or f"srv:{server.get('id')}"
    ).strip()
    pool = "mainland" if _is_mainland_region(str(server.get("region_id") or "")) else "global"
    return (ak, pool)


def _probe_hold_key(server_id: int) -> str:
    return f"probe_hold:{int(server_id)}"


def set_probe_hold(
    server_id: int,
    *,
    seconds: int = PROBE_HOLD_SEC,
    now_ts: float | None = None,
) -> int:
    """挂上预停机临时锁（单向委托给底座 app/guard.py 持久化至 servers.hold_until）。"""
    ts = float(now_ts if now_ts is not None else time.time())
    return guard.set_hold(server_id, seconds=seconds, now_ts=ts)


def clear_probe_hold(server_id: int) -> None:
    """清除指定实例的预停机临时锁（委托给底座 app/guard.py）。"""
    guard.clear_hold(server_id)


def probe_hold_remaining(server_id: int, *, now_ts: float | None = None) -> int:
    """返回预停机临时锁剩余秒数（委托给底座 app/guard.py）。"""
    ts = float(now_ts if now_ts is not None else time.time())
    return guard.hold_remaining(server_id, now_ts=ts)


def is_probe_held(server_id: int, *, now_ts: float | None = None) -> bool:
    """判断实例是否处于预停机临时锁期内（委托给底座 app/guard.py）。"""
    return probe_hold_remaining(server_id, now_ts=now_ts) > 0


def _advance_tx_track(
    sid: int,
    nid: int,
    cur_tx: float,
    ts: float,
    *,
    lag_sec: int = CDT_LAG_WINDOW_SEC,
) -> tuple[str, float, dict[str, Any]]:
    """维护每台实例单调递增的探针出向累计 GB 与 24h+ 环形历史快照。

    返回 (status, step_gb, track):
      - status == 'init'  : 首次观测或切换了绑定节点
      - status == 'reset' : 网卡计数器归零（重启 / 跨月重置），安全重锚
      - status == 'jump'  : 单步跳变超过 250 MB/s 物理上限，拒绝污染水位
      - status == 'ok'    : 正常观测
    """
    track = _tx_tracks.get(sid)
    if track is None or track["node_id"] != nid:
        ring: deque[tuple[float, float]] = deque(maxlen=1500)
        ring.append((ts, 0.0))
        track = {
            "node_id": nid,
            "last_raw_tx": cur_tx,
            "last_ts": ts,
            "mono_gb": 0.0,
            "ring": ring,
        }
        _tx_tracks[sid] = track
        return "init", 0.0, track

    raw_step = cur_tx - float(track["last_raw_tx"])
    elapsed = max(1.0, ts - float(track["last_ts"]))
    # 容忍 <= 0.01 GiB（~10 MB）的浮点舍入/旧库精度或接口轻微抖动，
    # 只有明显回落才判定为网卡计数器归零，避免容器重启瞬间因几十 KB 舍入误差误触发 reset 洗掉水位。
    if raw_step < -0.01 * GIB:
        # 计数器归零（重启网卡 / 跨月重置）：安全重锚，不产生负数或尖峰
        ring = deque(maxlen=1500)
        ring.append((ts, float(track["mono_gb"])))
        track["last_raw_tx"] = cur_tx
        track["last_ts"] = ts
        track["ring"] = ring
        return "reset", 0.0, track
    if raw_step < 0:
        raw_step = 0.0

    step_gb = raw_step / GIB
    max_plausible_gb = max(5.0, elapsed * 0.25)
    if step_gb > max_plausible_gb:
        return "jump", 0.0, track

    if step_gb > 0:
        track["mono_gb"] = float(track["mono_gb"]) + step_gb
        track["last_raw_tx"] = cur_tx
        track["last_ts"] = ts
    elif ts > float(track["last_ts"]):
        track["last_ts"] = ts

    ring = track["ring"]
    mono_now = float(track["mono_gb"])
    min_step_sec = 10.0 if (lag_sec <= 1800 or len(ring) < 30) else 120.0
    if not ring or (ts - ring[-1][0]) >= min_step_sec or (mono_now - ring[-1][1]) >= 0.02:
        ring.append((ts, mono_now))
        keep_before = ts - max(CDT_LAG_WINDOW_SEC, int(lag_sec)) - 7200
        while len(ring) > 2 and ring[1][0] <= keep_before:
            ring.popleft()
    return "ok", step_gb, track


def _recent_tx_in_window(track: dict[str, Any], ts: float, window_sec: int = CDT_LAG_WINDOW_SEC) -> float:
    """计算过去 window_sec 秒内探针累计新增的出向流量（GB）。"""
    ring: deque[tuple[float, float]] = track["ring"]
    mono_now = float(track["mono_gb"])
    if not ring:
        return 0.0
    cutoff = ts - max(60, int(window_sec))
    if ring[0][0] >= cutoff:
        return max(0.0, mono_now - ring[0][1])
    base_val = ring[0][1]
    prev_t, prev_v = ring[0]
    for rt, rv in ring:
        if rt <= cutoff:
            prev_t, prev_v = rt, rv
            base_val = rv
        else:
            # 线性插值到 cutoff 时刻，让静默回调平滑无阶跃
            span = rt - prev_t
            if span > 1e-6:
                frac = (cutoff - prev_t) / span
                base_val = prev_v + (rv - prev_v) * frac
            break
    return max(0.0, mono_now - base_val)


def _restore_persisted_state(
    sid: int,
    nid: int,
    cur_tx: float,
    cdt_gb: float,
    ts: float,
    month_key: str,
) -> tuple[dict[str, Any], dict[str, Any]] | None:
    """容器重启后从 SQLite probe_calibrations 恢复校准偏置、单调水位与 24h 采样环。"""
    try:
        saved = repo.get_probe_calibration(sid)
    except Exception:  # noqa: BLE001
        return None
    if not saved or int(saved.get("node_id") or 0) != nid:
        return None
    if str(saved.get("month_key") or "") != month_key:
        return None
    saved_cdt = float(saved.get("last_cdt_gb") or 0.0)
    if cdt_gb < saved_cdt - 1.0:
        return None
    saved_tx_gb = float(saved.get("last_tx_gb") or 0.0)
    cur_tx_gb = cur_tx / GIB
    if cur_tx_gb < saved_tx_gb - 0.01:
        return None
    saved_ts = float(saved.get("updated_at") or ts)
    ring = _parse_ring_from_db(str(saved.get("ring_json") or "[]"))
    mono_gb = float(ring[-1][1]) if ring else max(0.0, saved_tx_gb)
    if not ring:
        ring.append((saved_ts, mono_gb))
    # 兼容旧版 4 位小数落盘导致的几十 KB 向上舍入：恢复基线绝不高于当前真实 cur_tx
    restored_raw_tx = min(float(cur_tx), saved_tx_gb * GIB)
    track: dict[str, Any] = {
        "node_id": nid,
        "last_raw_tx": restored_raw_tx,
        "last_ts": saved_ts,
        "mono_gb": mono_gb,
        "ring": ring,
    }
    anchor: dict[str, Any] = {
        "node_id": nid,
        "month_key": month_key,
        "bias_gb": float(saved.get("bias_gb") or 0.0),
        "checked_at": 0,
        "cdt_gb": saved_cdt,
        "last_cdt_change_ts": float(saved.get("last_cdt_change_ts") or saved_ts),
        "last_tx_active_ts": float(saved.get("last_tx_active_ts") or saved_ts),
        "watermark_gb": max(saved_cdt, float(saved.get("watermark_gb") or saved_cdt)),
        "calibrated_at": int(saved.get("calibrated_at") or saved_ts),
        "calibration_kind": str(saved.get("calibration_kind") or "restored"),
        "recorded_at": saved_ts,
        "last_saved_ts": saved_ts,
    }
    _tx_tracks[sid] = track
    _anchors[sid] = anchor
    return anchor, track


def compute_unbilled_delta(
    server: dict[str, Any],
    node: dict[str, Any] | None,
    *,
    now_ts: float | None = None,
    lag_sec: int = CDT_LAG_WINDOW_SEC,
    pool_shared: bool | None = None,
) -> dict[str, Any]:
    """基于「持久化月度 month_tx 偏置校准 + 24h 超长滞后窗」估算未入账公网出向增量（GB）。

    3 条自校准规则确保既扛住阿里云 5–6h+ 出账延迟、又不随 30 天滚雪球漂移：
      1. 官方追平下界（official_catchup）：官方 CDT 超过估算时立刻贴齐官方并收紧 bias，绝不低估；
      2. 停机/静默落定归零（settled_auto）：停机或低速静默满 8h 且官方 2h 不再上涨，自动归零偏差；
      3. 24h 超长滞后上限（window_cap）：保留完整 24h 在途流量，超过 24h 仍未入账的虚高自动吸收进 bias；
      4. 持久化至 SQLite `probe_calibrations`，容器重启/升级零丢失。
    """
    ts = float(now_ts if now_ts is not None else time.time())
    sid = int(server["id"])
    cdt_val = server.get("traffic_used")
    cdt_gb = float(cdt_val) if cdt_val is not None else 0.0
    quota_gb = float(server.get("quota_gb") or 200.0)
    checked_at = _safe_int(server.get("traffic_checked_at"), 0)
    since_cdt = max(0, int(ts - checked_at)) if checked_at > 0 else 0
    lag_hours = max(1, int(round(max(60, int(lag_sec)) / 3600.0)))

    if node is None:
        return {
            "unbilled_tx_gb": 0.0,
            "estimated_total_gb": round(cdt_gb, 3),
            "since_cdt_sec": since_cdt,
            "plausible": False,
            "bias_gb": 0.0,
            "drift_pct": None,
            "calibrated_at": 0,
            "calibration_kind": "",
            "lag_window_hours": lag_hours,
        }

    cur_tx = _node_tx_counter(node)
    cur_tx_gb = cur_tx / GIB
    has_month_tx = _node_has_month_tx(node)
    nid = int(node["id"])
    month_key = _bill_month_key(ts)
    inst_status = str(server.get("instance_status") or "")
    m = node.get("metrics") or {}
    net_tx_bps = _safe_float(m.get("net_tx"))
    if pool_shared is None and inst_status == "Stopped":
        pool_shared = _is_pool_shared_server(server)

    pending_save: dict[str, Any] | None = None
    init_result: dict[str, Any] | None = None
    with _lock:
        # 若内存中尚未建立该实例缓存（例如容器刚重启），优先尝试从 SQLite 恢复持久化校准
        if sid not in _anchors or _anchors[sid].get("node_id") != nid:
            _restore_persisted_state(sid, nid, cur_tx, cdt_gb, ts, month_key)

        status, step_gb, track = _advance_tx_track(sid, nid, cur_tx, ts, lag_sec=lag_sec)
        anchor = _anchors.get(sid)

        if anchor is None or anchor["node_id"] != nid or status in ("init", "reset"):
            # 冷启动智能初始化：
            # 若 Monitor 已报出本月真实 month_tx 且略高于官方 CDT（典型场景：升级重启时阿里云滞后 5-6h），
            # 直接保留这段在途差值（上限取配额 25% 或 30 GB，避免极端内网虚高误触发），其余情况以官方齐平起步。
            max_cold_gap = max(30.0, quota_gb * 0.25)
            cold_gap = cur_tx_gb - cdt_gb
            if status == "init" and has_month_tx and 0.05 <= cold_gap <= max_cold_gap:
                init_bias = 0.0
                init_wm = cur_tx_gb
                init_kind = "init_month_tx"
                track["mono_gb"] = cold_gap
                ring_seed: deque[tuple[float, float]] = deque(maxlen=1500)
                ring_seed.append((ts - 60.0, 0.0))
                ring_seed.append((ts, cold_gap))
                track["ring"] = ring_seed
            else:
                init_bias = cur_tx_gb - cdt_gb
                init_wm = cdt_gb
                init_kind = "reset" if status == "reset" else "init"

            anchor = {
                "node_id": nid,
                "month_key": month_key,
                "bias_gb": init_bias,
                "checked_at": checked_at,
                "cdt_gb": cdt_gb,
                "last_cdt_change_ts": ts,
                "last_tx_active_ts": ts,
                "watermark_gb": init_wm,
                "calibrated_at": int(ts),
                "calibration_kind": init_kind,
                "recorded_at": ts,
                "last_saved_ts": 0.0,
            }
            _anchors[sid] = anchor
            pending_save = _prepare_calibration_payload(anchor, track, ts, force=True)
            unbilled_init = round(max(0.0, init_wm - cdt_gb), 3)
            init_result = {
                "unbilled_tx_gb": unbilled_init,
                "estimated_total_gb": round(cdt_gb + unbilled_init, 3),
                "since_cdt_sec": since_cdt,
                "plausible": False,
                "bias_gb": round(init_bias, 2),
                "drift_pct": _compute_drift_pct(init_bias, cdt_gb, init_wm, has_month_tx),
                "calibrated_at": int(ts),
                "calibration_kind": init_kind,
                "lag_window_hours": lag_hours,
            }
    if init_result is not None:
        _write_calibration_payload(sid, pending_save)
        return init_result

    with _lock:
        anchor = _anchors[sid]
        track = _tx_tracks[sid]

        if status == "jump":
            bias_cur = float(anchor.get("bias_gb") or 0.0)
            return {
                "unbilled_tx_gb": 0.0,
                "estimated_total_gb": round(cdt_gb, 3),
                "since_cdt_sec": since_cdt,
                "plausible": False,
                "bias_gb": round(bias_cur, 2),
                "drift_pct": _compute_drift_pct(bias_cur, cdt_gb, cdt_gb, has_month_tx),
                "calibrated_at": int(anchor.get("calibrated_at") or 0),
                "calibration_kind": str(anchor.get("calibration_kind") or ""),
                "lag_window_hours": lag_hours,
            }

        prev_cdt = float(anchor["cdt_gb"])
        watermark = float(anchor["watermark_gb"])
        bias_gb = float(anchor.get("bias_gb") or 0.0)
        force_save = False

        if abs(cdt_gb - prev_cdt) >= 0.005:
            anchor["last_cdt_change_ts"] = ts
            force_save = True
        if step_gb >= 0.005 or (inst_status == "Running" and net_tx_bps >= 10_000.0):
            anchor["last_tx_active_ts"] = ts

        # 跨月流量池重置（官方 CDT 显著回落）
        if cdt_gb < prev_cdt - 1.0:
            if has_month_tx and 0.05 <= cur_tx_gb - cdt_gb <= 5.0:
                new_gap = cur_tx_gb - cdt_gb
                bias_gb = 0.0
                watermark = cur_tx_gb
                mono_now = float(track["mono_gb"])
                track["ring"] = deque([(ts - 60.0, mono_now - new_gap), (ts, mono_now)], maxlen=1500)
            else:
                bias_gb = cur_tx_gb - cdt_gb
                watermark = cdt_gb
                track["ring"] = deque([(ts, float(track["mono_gb"]))], maxlen=1500)
            anchor["month_key"] = month_key
            anchor["calibrated_at"] = int(ts)
            anchor["calibration_kind"] = "month_reset"
            anchor["last_cdt_change_ts"] = ts
            force_save = True
        else:
            # 1) 探针新增出向实时推高水位
            watermark += step_gb
            # 2) 规则 1 · 官方追平下界：官方反超估算时立刻贴齐官方并收紧偏置，绝不累积低估
            if cdt_gb > watermark + 1e-6:
                watermark = cdt_gb
                bias_gb = cur_tx_gb - cdt_gb
                anchor["calibrated_at"] = int(ts)
                anchor["calibration_kind"] = "official_catchup"
                force_save = True
            # 3) 规则 2 · 停机 / 静默落定自动归零：停机或低速静默满 8h 且官方 2h 无变动，彻底抹平漂移。
            #    若属于同账号共享 CDT 池（另一台成员仍在运行持续推高账号 cdt_gb），
            #    本机已物理停机满 8h 时直接落定归零，避免被同池活跃机器拖死到满 24h。
            idle_sec = ts - float(anchor.get("last_tx_active_ts") or ts)
            cdt_quiet_sec = ts - float(anchor.get("last_cdt_change_ts") or ts)
            stopped_pool_settled = bool(inst_status == "Stopped" and idle_sec >= SETTLE_IDLE_SEC and pool_shared)
            if (
                watermark > cdt_gb + 0.005
                and (inst_status == "Stopped" or idle_sec >= SETTLE_IDLE_SEC)
                and idle_sec >= SETTLE_IDLE_SEC
                and (cdt_quiet_sec >= SETTLE_CDT_QUIET_SEC or stopped_pool_settled)
            ):
                watermark = cdt_gb
                bias_gb = cur_tx_gb - cdt_gb
                track["ring"] = deque([(ts, float(track["mono_gb"]))], maxlen=1500)
                anchor["calibrated_at"] = int(ts)
                anchor["calibration_kind"] = "settled_auto"
                force_save = True
            else:
                # 4) 规则 3 · 24h 超长滞后上限：保留完整 24h 在途流量，超窗仍未入账的虚高自动吸收进偏置
                recent_gb = _recent_tx_in_window(track, ts, lag_sec)
                ceiling = cdt_gb + recent_gb
                if watermark > ceiling + 1e-6:
                    watermark = max(cdt_gb, ceiling)
                    bias_gb = cur_tx_gb - watermark
                    anchor["calibrated_at"] = int(ts)
                    anchor["calibration_kind"] = "window_cap"
                    force_save = True

        anchor["cdt_gb"] = cdt_gb
        anchor["checked_at"] = checked_at
        anchor["month_key"] = month_key
        anchor["bias_gb"] = bias_gb
        anchor["watermark_gb"] = watermark
        anchor["recorded_at"] = ts
        pending_save = _prepare_calibration_payload(anchor, track, ts, force=force_save)

        elapsed = max(1.0, ts - float(track["last_ts"]))
        eff_since = since_cdt if checked_at > 0 else int(elapsed)
        safe_delta = round(max(0.0, watermark - cdt_gb), 3)
        plausible = bool(node.get("online") and cdt_val is not None and eff_since <= 3600)
        res_out = {
            "unbilled_tx_gb": safe_delta,
            "estimated_total_gb": round(cdt_gb + safe_delta, 3),
            "since_cdt_sec": eff_since,
            "plausible": plausible,
            "bias_gb": round(bias_gb, 2),
            "drift_pct": _compute_drift_pct(bias_gb, cdt_gb, watermark, has_month_tx),
            "calibrated_at": int(anchor.get("calibrated_at") or 0),
            "calibration_kind": str(anchor.get("calibration_kind") or ""),
            "lag_window_hours": lag_hours,
        }
    _write_calibration_payload(sid, pending_save)
    return res_out


def align_server_calibration(
    server: dict[str, Any],
    config: dict[str, str],
    *,
    now_ts: float | None = None,
) -> dict[str, Any]:
    """人工一键按当前官方 CDT 对齐校准：立即将探针偏置对齐当前官方值并清理虚高在途增量。"""
    ts = float(now_ts if now_ts is not None else time.time())
    sid = int(server["id"])
    auto_match = config.get("probe_auto_match", "1") == "1"
    with _lock:
        nodes = list(_state["nodes"])
    node, _ = match_server_node(server, nodes, auto_match=auto_match)
    if node is None:
        raise ValueError("该实例尚未关联在线 Monitor 探针节点，无法执行对齐校准")

    cdt_gb = float(server.get("traffic_used") or 0.0)
    cur_tx = _node_tx_counter(node)
    cur_tx_gb = cur_tx / GIB
    nid = int(node["id"])
    month_key = _bill_month_key(ts)
    has_month_tx = _node_has_month_tx(node)
    new_bias = cur_tx_gb - cdt_gb

    with _lock:
        ring: deque[tuple[float, float]] = deque(maxlen=1500)
        ring.append((ts, 0.0))
        track: dict[str, Any] = {
            "node_id": nid,
            "last_raw_tx": cur_tx,
            "last_ts": ts,
            "mono_gb": 0.0,
            "ring": ring,
        }
        anchor: dict[str, Any] = {
            "node_id": nid,
            "month_key": month_key,
            "bias_gb": new_bias,
            "checked_at": _safe_int(server.get("traffic_checked_at"), 0),
            "cdt_gb": cdt_gb,
            "last_cdt_change_ts": ts,
            "last_tx_active_ts": ts,
            "watermark_gb": cdt_gb,
            "calibrated_at": int(ts),
            "calibration_kind": "manual",
            "recorded_at": ts,
            "last_saved_ts": 0.0,
        }
        _tx_tracks[sid] = track
        _anchors[sid] = anchor
        pending_align = _prepare_calibration_payload(anchor, track, ts, force=True)
    _write_calibration_payload(sid, pending_align)

    try:
        repo.add_sample(
            sid,
            cdt_gb,
            str(server.get("instance_status") or ""),
            est_used=cdt_gb,
            now_ts=int(ts),
        )
    except Exception:  # noqa: BLE001
        pass

    # 若当前官方读数未超停机阈值，手工对齐顺手解除探针预停机临时锁
    thr = float(server.get("threshold_gb") or 0.0)
    if thr <= 0 or cdt_gb < thr:
        clear_probe_hold(sid)

    return {
        "ok": True,
        "server_id": sid,
        "node_id": nid,
        "official_cdt_gb": round(cdt_gb, 3),
        "month_tx_gb": round(cur_tx_gb, 2),
        "bias_gb": round(new_bias, 2),
        "drift_pct": _compute_drift_pct(new_bias, cdt_gb, cdt_gb, has_month_tx),
        "unbilled_tx_gb": 0.0,
        "estimated_total_gb": round(cdt_gb, 3),
        "calibrated_at": int(ts),
        "calibration_kind": "manual",
    }


def _interp_ring_at(ring: list[tuple[float, float]] | deque[tuple[float, float]], target_ts: float) -> float | None:
    """在单调探针采样环中线性插值指定时间戳的累计出向 GB。"""
    if not ring:
        return None
    pts = list(ring)
    if target_ts <= pts[0][0]:
        return float(pts[0][1])
    if target_ts >= pts[-1][0]:
        return float(pts[-1][1])
    prev_t, prev_v = pts[0]
    for rt, rv in pts[1:]:
        if rt >= target_ts:
            span = rt - prev_t
            if span <= 1e-6:
                return float(rv)
            frac = (target_ts - prev_t) / span
            return float(prev_v + (rv - prev_v) * frac)
        prev_t, prev_v = rt, rv
    return float(pts[-1][1])


def enrich_traffic_summary(
    summary: dict[str, Any] | None,
    server: dict[str, Any],
    overlay: dict[str, Any] | None,
    *,
    now_ts: float | None = None,
) -> dict[str, Any] | None:
    """将 24h 持久化探针滞后窗与实时双轨估算叠加进历史走势摘要，直观展现探针 vs 官方 CDT 差异。

    - 已落库的历史 `est_used_gb` 原样保留（支持 24h / 7天 / 本月 / 30天 / 90天 回溯）；
    - 对升级前或刚跨采样间隔尚为 `None` 的近 24h 尾部点，用持久化 `ring_json` 平滑补全，
      确保打开抽屉第一眼即可看到当下未入账的滞后差值带；
    - 当存在显著未入账增量（>= 0.05 GB）时，同步输出 `effective_current_gb`、`max_lag_gap_gb`
      并让月末预测从真实双轨水位起算，避免预测虚线从落后官方值向下跳崖。
    """
    if not summary or not overlay:
        return summary

    ts = float(now_ts if now_ts is not None else time.time())
    sid = int(server["id"])
    points = summary.get("points") or []
    est_now = float(overlay.get("estimated_total_gb") or 0.0)
    official_now = float(summary.get("current_gb") or 0.0)
    unbilled_now = max(0.0, float(overlay.get("unbilled_tx_gb") or 0.0))
    effective_now = max(official_now, est_now)
    month_start_ts = int(summary.get("month_start_ts") or 0)

    # 读取内存或 SQLite 中的 24h 单调出向采样环，仅用于填补当月内近 24h 缺失的 est_used_gb
    ring_pts: list[tuple[float, float]] = []
    with _lock:
        track = _tx_tracks.get(sid)
        if track and track.get("ring"):
            ring_pts = list(track["ring"])
    if not ring_pts:
        try:
            saved = repo.get_probe_calibration(sid)
            if saved and str(saved.get("month_key") or "") == _bill_month_key(ts):
                ring_pts = list(_parse_ring_from_db(str(saved.get("ring_json") or "[]")))
        except Exception:  # noqa: BLE001
            ring_pts = []

    if points:
        ring_start = float(ring_pts[0][0]) if ring_pts else 0.0
        mono_end = float(ring_pts[-1][1]) if ring_pts else 0.0
        lower_bound = max(float(month_start_ts), ring_start) if month_start_ts > 0 else ring_start

        for idx, pt in enumerate(points):
            pt_ts = float(pt.get("ts") or 0.0)
            used_val = float(pt.get("used_gb") or 0.0)
            cur_est = pt.get("est_used_gb")
            is_last = idx == len(points) - 1

            if is_last:
                # 最后一个点始终锚定当前最新双轨估算水位，保证实时到秒
                pt["est_used_gb"] = round(max(used_val, effective_now), 2)
            elif cur_est is None and ring_pts and pt_ts >= lower_bound:
                v_at = _interp_ring_at(ring_pts, pt_ts)
                if v_at is not None:
                    tx_after = max(0.0, mono_end - v_at)
                    recon = max(used_val, effective_now - tx_after)
                    pt["est_used_gb"] = round(recon, 2)
            elif cur_est is not None:
                pt["est_used_gb"] = round(max(used_val, float(cur_est)), 2)

        # 若仅有末点有值而前一点缺失，则把前一点也锚在官方值上，避免单点孤立画不出双线分叉
        if len(points) >= 2 and points[-1].get("est_used_gb") is not None and points[-2].get("est_used_gb") is None:
            points[-2]["est_used_gb"] = round(float(points[-2].get("used_gb") or 0.0), 2)

    has_probe_series = any(pt.get("est_used_gb") is not None for pt in points)
    max_lag_gap = round(
        max(
            (
                max(0.0, float(pt["est_used_gb"]) - float(pt.get("used_gb") or 0.0))
                for pt in points
                if pt.get("est_used_gb") is not None
            ),
            default=unbilled_now,
        ),
        2,
    )
    summary["has_probe_series"] = has_probe_series
    summary["max_lag_gap_gb"] = max(max_lag_gap, round(unbilled_now, 2))
    summary["effective_current_gb"] = round(effective_now, 2)

    threshold_gb = float(summary.get("threshold_gb") or 0.0)
    if threshold_gb > 0:
        summary["effective_threshold_used_pct"] = round(min(999.0, (effective_now / threshold_gb) * 100.0), 1)
    else:
        summary["effective_threshold_used_pct"] = 0.0

    # 当存在未入账在途流量时，让剩余额度、预测月底与触达时间同步反映双轨真实水位
    if unbilled_now >= 0.05 and threshold_gb > 0:
        rem = round(max(0.0, threshold_gb - effective_now), 2)
        days_left = float(summary.get("days_left_in_month") or 0.0)
        burn_day = float(summary.get("burn_rate_day") or 0.0)
        burn_gbh = float(summary.get("burn_rate_gbh") or 0.0)
        summary["remaining_gb"] = rem
        proj_end = round(effective_now + burn_day * days_left, 1)
        summary["projected_month_end_gb"] = proj_end
        if effective_now >= threshold_gb:
            summary["eta_hours"] = 0.0
            summary["eta_ts"] = int(ts)
            summary["eta_state"] = "reached"
            summary["verdict"] = "reached"
        elif burn_gbh >= 0.005:
            raw_eta = rem / burn_gbh
            if raw_eta <= 24.0 * 365.0:
                summary["eta_hours"] = round(raw_eta, 1)
                summary["eta_ts"] = int(ts + raw_eta * 3600.0)
                summary["eta_state"] = "critical" if raw_eta <= 12.0 else ("warn" if raw_eta <= 48.0 else "ok")
                if raw_eta < days_left * 24.0:
                    summary["verdict"] = "will_exceed"
                elif proj_end >= threshold_gb * 0.85:
                    summary["verdict"] = "tight"
                else:
                    summary["verdict"] = "safe"

    return summary


def refresh_calibrations(
    servers: list[dict[str, Any]],
    config: dict[str, str],
    *,
    now_ts: float | None = None,
) -> dict[int, dict[str, Any]]:
    """后台推进全量实例（含停机中实例）的 24h 滞后窗记录、8h 落定自动校准与双轨历史采样，并返回共享 overlays。"""
    if config.get("probe_enabled") != "1":
        return {}
    ts = float(now_ts if now_ts is not None else time.time())
    auto_match = config.get("probe_auto_match", "1") == "1"
    with _lock:
        nodes = list(_state["nodes"])
    if not nodes:
        return {}
    pool_counts: dict[tuple[str, str], int] = {}
    for srv in servers:
        pkey = _server_pool_key(srv)
        pool_counts[pkey] = pool_counts.get(pkey, 0) + 1
    overlays: dict[int, dict[str, Any]] = {}
    for srv in servers:
        ov = build_server_probe_overlay(
            srv,
            nodes,
            auto_match=auto_match,
            now_ts=ts,
            pool_shared=pool_counts.get(_server_pool_key(srv), 0) >= 2,
        )
        if ov is not None:
            overlays[int(srv["id"])] = ov
    if not overlays:
        return {}
    _apply_pool_aggregation(servers, overlays)
    for srv in servers:
        sid = int(srv["id"])
        ov = overlays.get(sid)
        if ov is None or srv.get("traffic_used") is None:
            continue
        try:
            # 防止 probe 线程拿旧 servers 快照覆盖 guard 刚刷新的官方 CDT 流量，写入前复核库内最新读数
            fresh = repo.get_server(sid)
            if (
                fresh is not None
                and fresh.get("traffic_used") is not None
                and int(fresh.get("traffic_checked_at") or 0) > int(srv.get("traffic_checked_at") or 0)
            ):
                official_used = float(fresh["traffic_used"])
                status_str = str(fresh.get("instance_status") or srv.get("instance_status") or "")
            else:
                official_used = float(srv["traffic_used"])
                status_str = str(srv.get("instance_status") or "")
            repo.add_sample(
                sid,
                official_used,
                status_str,
                est_used=max(official_used, float(ov["estimated_total_gb"])),
                now_ts=int(ts),
            )
        except Exception as exc:  # noqa: BLE001
            log.debug("记录探针双轨采样失败（server=%s）：%s", sid, exc)
    return overlays


def _apply_pool_aggregation(
    servers: list[dict[str, Any]],
    overlays: dict[int, dict[str, Any]],
) -> None:
    """将同阿里云账号、同 CDT 流量池下多台实例的未入账探针增量合并累加。"""
    groups: dict[tuple[str, str], list[dict[str, Any]]] = {}
    for srv in servers:
        sid = int(srv["id"])
        if sid not in overlays:
            continue
        groups.setdefault(_server_pool_key(srv), []).append(srv)

    for members in groups.values():
        # 按 node_id 去重，避免两台测试实例绑定同一节点被重复叠加
        by_node: dict[int, float] = {}
        any_plausible = False
        official_vals: list[float] = []
        for srv in members:
            ov = overlays[int(srv["id"])]
            nid = int(ov["node_id"])
            self_delta = float(ov.get("self_unbilled_tx_gb", ov["unbilled_tx_gb"]))
            ov["self_unbilled_tx_gb"] = round(self_delta, 3)
            if nid not in by_node or self_delta > by_node[nid]:
                by_node[nid] = self_delta
            if ov.get("est_plausible"):
                any_plausible = True
            if srv.get("traffic_used") is not None:
                official_vals.append(float(srv["traffic_used"]))
        if len(by_node) < 2:
            for srv in members:
                ov = overlays[int(srv["id"])]
                ov["pool_shared"] = False
            continue
        pool_delta = round(sum(by_node.values()), 3)
        pool_official = max(official_vals) if official_vals else 0.0
        for srv in members:
            ov = overlays[int(srv["id"])]
            ov["unbilled_tx_gb"] = pool_delta
            ov["estimated_total_gb"] = round(pool_official + pool_delta, 3)
            ov["est_plausible"] = any_plausible
            ov["pool_shared"] = True


def build_server_probe_overlay(
    server: dict[str, Any],
    nodes: list[dict[str, Any]],
    *,
    auto_match: bool = True,
    now_ts: float | None = None,
    pool_shared: bool | None = None,
) -> dict[str, Any] | None:
    """为单台实例构造精简、统一的探针实时遥测叠加对象（挂载在 server.probe 上）。"""
    node, mode = match_server_node(server, nodes, auto_match=auto_match)
    if node is None:
        return None
    m = node.get("metrics")
    est = compute_unbilled_delta(server, node, now_ts=now_ts, pool_shared=pool_shared)
    return {
        "node_id": node["id"],
        "node_name": node["name"],
        "match_mode": mode,
        "online": bool(node["online"]),
        "country": node["country"],
        "group": node["group"],
        "os": node["os"],
        "kernel": node["kernel"],
        "arch": node["arch"],
        "virt": node["virt"],
        "cpu_name": node["cpu_name"],
        "cpu_cores": node["cpu_cores"],
        "agent_version": node["agent_version"],
        "last_seen": node["last_seen"],
        "uptime": m["uptime"] if m else 0,
        "cpu": m["cpu"] if m else 0.0,
        "load": m["load"] if m else [0.0, 0.0, 0.0],
        "mem_used": m["mem_used"] if m else 0.0,
        "mem_total": m["mem_total"] if m else node["mem_total"],
        "mem_pct": m["mem_pct"] if m else 0.0,
        "swap_used": m["swap_used"] if m else 0.0,
        "swap_total": m["swap_total"] if m else 0.0,
        "swap_pct": m["swap_pct"] if m else 0.0,
        "disk_used": m["disk_used"] if m else 0.0,
        "disk_total": m["disk_total"] if m else node["disk_total"],
        "disk_pct": m["disk_pct"] if m else 0.0,
        "net_rx_bps": m["net_rx"] if m else 0.0,
        "net_tx_bps": m["net_tx"] if m else 0.0,
        "tcp": m["tcp"] if m else 0,
        "udp": m["udp"] if m else 0,
        "procs": m["procs"] if m else 0,
        "day_rx_gb": round(node["day_rx"] / GIB, 3),
        "day_tx_gb": round(node["day_tx"] / GIB, 3),
        "month_rx_gb": round(node["month_rx"] / GIB, 2),
        "month_tx_gb": round(node["month_tx"] / GIB, 2),
        "total_rx_gb": round(node["total_rx"] / GIB, 2),
        "total_tx_gb": round(node["total_tx"] / GIB, 2),
        "unbilled_tx_gb": est["unbilled_tx_gb"],
        "self_unbilled_tx_gb": est["unbilled_tx_gb"],
        "estimated_total_gb": est["estimated_total_gb"],
        "since_cdt_sec": est["since_cdt_sec"],
        "est_plausible": est["plausible"],
        "bias_gb": est["bias_gb"],
        "drift_pct": est["drift_pct"],
        "calibrated_at": est["calibrated_at"],
        "calibration_kind": est["calibration_kind"],
        "lag_window_hours": est["lag_window_hours"],
        "pool_shared": False,
        "hold_remaining": probe_hold_remaining(int(server["id"]), now_ts=now_ts),
    }


def _aggregate_speed_points(node_ids: set[int], max_points: int = 60) -> list[dict[str, Any]]:
    """从 10 分钟环形缓冲汇总指定节点集合的实时上下行速率曲线。"""
    if not node_ids:
        return []
    with _lock:
        raw = list(_speed_ring)
    if not raw:
        return []
    # 按 10 秒桶平滑聚合，消除单次采样毛刺（参考 Glyphscape evenGrain 思路）
    bins: dict[int, list[float]] = {}
    for ts, sp_map in raw:
        rx = 0.0
        tx = 0.0
        for nid in node_ids:
            pair = sp_map.get(nid)
            if pair:
                rx += pair[0]
                tx += pair[1]
        bkey = int(ts // 10)
        acc = bins.get(bkey)
        if acc is None:
            bins[bkey] = [ts, rx, tx, 1.0]
        else:
            acc[0] += ts
            acc[1] += rx
            acc[2] += tx
            acc[3] += 1.0

    ordered = [
        {
            "ts": int(v[0] / v[3]),
            "rx_bps": round(v[1] / v[3], 1),
            "tx_bps": round(v[2] / v[3], 1),
        }
        for _, v in sorted(bins.items())
    ]
    if len(ordered) > max_points:
        step = len(ordered) / max_points
        ordered = [ordered[min(len(ordered) - 1, int(i * step))] for i in range(max_points)]
    return ordered


def overview_snapshot(
    servers: list[dict[str, Any]],
    config: dict[str, str],
    *,
    now_ts: float | None = None,
) -> tuple[dict[str, Any], dict[int, dict[str, Any]]]:
    """返回 (overview.probe 汇总对象, {server_id: server_probe_overlay})。"""
    enabled = config.get("probe_enabled") == "1" and bool((config.get("probe_url") or "").strip())
    if not enabled:
        return (
            {
                "enabled": False,
                "connected": False,
                "hub_url": "",
                "site_name": "",
                "last_ok_at": 0,
                "last_error": "",
                "node_count": 0,
                "matched_count": 0,
                "online_matched": 0,
                "total_rx_bps": 0.0,
                "total_tx_bps": 0.0,
                "day_rx_gb": 0.0,
                "day_tx_gb": 0.0,
                "total_rx_gb": 0.0,
                "total_tx_gb": 0.0,
                "top_cpu": None,
                "speed_points": [],
                "ping_hours": _safe_int(config.get("probe_ping_hours"), 6) or 6,
                "burst_mbps": _safe_float(config.get("probe_burst_mbps")),
                "assist_stop": config.get("probe_assist_stop") == "1",
                "adaptive_poll": config.get("probe_adaptive_poll") == "1",
                "adaptive_mode": "base",
                "adaptive_interval": max(30, _safe_int(config.get("reconcile_interval"), 60) or 60),
            },
            {},
        )

    auto_match = config.get("probe_auto_match", "1") == "1"
    with _lock:
        nodes = list(_state["nodes"])
        connected = bool(_state["connected"])
        last_ok_at = int(_state["last_ok_at"] or 0)
        last_error = str(_state["last_error"] or "")
        site_name = str(_state["site_name"] or "")
        hub_url = str(_state["url"] or (config.get("probe_url") or "").strip().rstrip("/"))

    overlays: dict[int, dict[str, Any]] = {}
    matched_nids: set[int] = set()
    total_rx_bps = 0.0
    total_tx_bps = 0.0
    day_rx_gb = 0.0
    day_tx_gb = 0.0
    total_rx_gb = 0.0
    total_tx_gb = 0.0
    online_matched = 0
    top_cpu: dict[str, Any] | None = None

    pool_counts: dict[tuple[str, str], int] = {}
    for srv in servers:
        pkey = _server_pool_key(srv)
        pool_counts[pkey] = pool_counts.get(pkey, 0) + 1
    for srv in servers:
        sid = int(srv["id"])
        ov = build_server_probe_overlay(
            srv,
            nodes,
            auto_match=auto_match,
            now_ts=now_ts,
            pool_shared=pool_counts.get(_server_pool_key(srv), 0) >= 2,
        )
        if ov is None:
            continue
        overlays[sid] = ov
        nid = int(ov["node_id"])
        if nid not in matched_nids:
            matched_nids.add(nid)
            day_rx_gb += ov["day_rx_gb"]
            day_tx_gb += ov["day_tx_gb"]
            total_rx_gb += ov["total_rx_gb"]
            total_tx_gb += ov["total_tx_gb"]
            if ov["online"]:
                online_matched += 1
                total_rx_bps += ov["net_rx_bps"]
                total_tx_bps += ov["net_tx_bps"]
                if top_cpu is None or ov["cpu"] > top_cpu["cpu"]:
                    top_cpu = {
                        "server_id": sid,
                        "label": str(srv.get("label") or ov["node_name"]),
                        "cpu": ov["cpu"],
                    }

    # 合并同阿里云账号、同 CDT 流量池的多机未入账增量
    _apply_pool_aggregation(servers, overlays)

    # 若暂未匹配到任何实例但 Hub 有节点，不误算其它无关机器速率
    speed_points = _aggregate_speed_points(matched_nids, max_points=60)
    adaptive = recommended_reconcile_interval(servers, config, overlays=overlays, now_ts=now_ts)
    summary = {
        "enabled": True,
        "connected": connected,
        "hub_url": hub_url,
        "site_name": site_name,
        "last_ok_at": last_ok_at,
        "last_error": last_error,
        "node_count": len(nodes),
        "matched_count": len(overlays),
        "online_matched": online_matched,
        "total_rx_bps": round(total_rx_bps, 1),
        "total_tx_bps": round(total_tx_bps, 1),
        "day_rx_gb": round(day_rx_gb, 2),
        "day_tx_gb": round(day_tx_gb, 2),
        "total_rx_gb": round(total_rx_gb, 1),
        "total_tx_gb": round(total_tx_gb, 1),
        "top_cpu": top_cpu,
        "speed_points": speed_points,
        "ping_hours": max(1, min(168, _safe_int(config.get("probe_ping_hours"), 6) or 6)),
        "burst_mbps": _safe_float(config.get("probe_burst_mbps")),
        "assist_stop": config.get("probe_assist_stop") == "1",
        "adaptive_poll": config.get("probe_adaptive_poll") == "1",
        "adaptive_mode": adaptive["mode"],
        "adaptive_interval": adaptive["interval"],
        "adaptive_reason": adaptive["reason"],
    }
    return summary, overlays


def recommended_reconcile_interval(
    servers: list[dict[str, Any]],
    config: dict[str, str],
    *,
    overlays: dict[int, dict[str, Any]] | None = None,
    now_ts: float | None = None,
) -> dict[str, Any]:
    """按流量余量与探针实时出向速率，推荐官方 CDT 校准周期（秒）。

    三档策略（仅在 probe_enabled=1 且 probe_adaptive_poll=1 且 Hub 在线时生效）：
      - fast   （30s）：任一运行中实例余量 ≤ 警戒线（200G 池 15 GB / 20G 池 2.5 GB）、
                       按当前实时上行速率预计 ≤ 30 分钟触顶、处于突发告警或探针临时锁期；
      - cruise（300s）：所有运行中实例均已匹配在线探针且余量充裕（> 20 GB / 15%）、
                       预计 > 60 分钟触顶、无突发与临时锁；
      - base  （用户设定）：其余过渡区、未开启变频、探针断连或存在未匹配探针的运行中实例。
    """
    base = max(30, _safe_int(config.get("reconcile_interval"), 60) or 60)
    if config.get("probe_enabled") != "1" or config.get("probe_adaptive_poll") != "1":
        return {"interval": base, "mode": "base", "reason": "固定周期"}

    ts = float(now_ts if now_ts is not None else time.time())
    auto_match = config.get("probe_auto_match", "1") == "1"
    with _lock:
        connected = bool(_state["connected"])
        nodes = list(_state["nodes"])
        bursting_ids = set(_burst_since.keys())
    if not connected:
        return {"interval": base, "mode": "base", "reason": "探针离线，回退固定周期"}

    if overlays is None:
        overlays = {}
        for srv in servers:
            ov = build_server_probe_overlay(srv, nodes, auto_match=auto_match, now_ts=ts)
            if ov is not None:
                overlays[int(srv["id"])] = ov
        _apply_pool_aggregation(servers, overlays)

    # 任一实例处于探针临时锁期（刚锁定 15 分钟内、临近到期或尚未停机到位）→ 加密校准等待官方确认；
    # 已安全停机超过 15 分钟的长滞后锁期不刷高频接口，回归巡航/基础周期平稳等待阿里云补账
    for srv in servers:
        sid = int(srv["id"])
        ov_entry = overlays.get(sid)
        rem_hold = int(ov_entry["hold_remaining"]) if ov_entry and "hold_remaining" in ov_entry else probe_hold_remaining(sid, now_ts=ts)
        if rem_hold > 0 and (
            str(srv.get("instance_status") or "") != "Stopped"
            or rem_hold <= 900
            or rem_hold >= max(0, PROBE_HOLD_SEC - 900)
        ):
            return {
                "interval": max(30, min(base, ADAPTIVE_FAST_SEC)),
                "mode": "fast",
                "reason": "探针临时锁待官方核验",
            }

    running = [s for s in servers if str(s.get("instance_status") or "") == "Running"]
    if not running:
        cruise = min(600, max(base, ADAPTIVE_CRUISE_SEC))
        return {"interval": cruise, "mode": "cruise", "reason": "无运行中实例"}

    all_cruise_safe = True
    unmatched_running = False
    for srv in running:
        sid = int(srv["id"])
        ov = overlays.get(sid)
        if ov is None or not ov.get("online"):
            all_cruise_safe = False
            unmatched_running = True
            continue
        thr = float(srv.get("threshold_gb") or 0)
        if thr <= 0 or srv.get("traffic_used") is None:
            all_cruise_safe = False
            continue
        est = float(ov.get("estimated_total_gb") or srv.get("traffic_used") or 0)
        rem = thr - est
        fast_margin = max(2.5, min(15.0, thr * 0.10))
        cruise_margin = max(4.0, min(20.0, thr * 0.15))
        tx_gb_per_min = (float(ov.get("net_tx_bps") or 0) / GIB) * 60.0
        eta_min = (rem / tx_gb_per_min) if tx_gb_per_min > 1e-4 else 99999.0

        if rem <= fast_margin or eta_min <= 30.0 or sid in bursting_ids:
            return {
                "interval": max(30, min(base, ADAPTIVE_FAST_SEC)),
                "mode": "fast",
                "reason": "逼近阈值或高速出向，高频校准",
            }
        if rem <= cruise_margin or eta_min <= 60.0:
            all_cruise_safe = False

    if all_cruise_safe:
        cruise = min(600, max(base, ADAPTIVE_CRUISE_SEC))
        return {"interval": cruise, "mode": "cruise", "reason": "余量充裕，低频巡航"}
    reason = "存在未关联在线探针的运行实例" if unmatched_running else "常规校准"
    return {"interval": base, "mode": "base", "reason": reason}


def _block_tier(val: float | None, typical: float | None) -> tuple[str, int]:
    """延迟色块分级算法（参考 Glyphscape latency.ts，MIT）。

    返回 (tone, depth):
      - tone: 'none' | 'ok' (<100ms) | 'warn' (100-250ms) | 'hot' (>=250ms) | 'timeout'
      - depth: 0 (常态) | 1 (偏慢) | 2 (明显变慢/超时)
    """
    if val is None:
        return "timeout", 2
    if not math.isfinite(val) or val < 0:
        return "none", 0
    over = (val - typical) if typical is not None else 0.0
    share = (val / typical) if (typical is not None and typical > 0) else 1.0
    if share >= 1.25 and over >= 12:
        depth = 2
    elif share >= 1.1 and over >= 5:
        depth = 1
    else:
        depth = 0
    if val >= 250 or (share >= 2.2 and over >= 45):
        return "hot", depth
    if val >= 100 or (share >= 1.55 and over >= 25):
        return "warn", depth
    return "ok", depth


def build_ping_strips(
    raw_ping: list[dict[str, Any]],
    probes_meta: dict[str, Any],
    loss_meta: dict[str, Any],
    *,
    hours: int = 1,
    slots: int = 20,
    now_ts: float | None = None,
) -> list[dict[str, Any]]:
    """将 Monitor Hub 的 ping 序列分桶为延迟 + 丢包双列色块条（并附联动曲线数据）。"""
    if not raw_ping and not probes_meta:
        return []
    ts_end = float(now_ts if now_ts is not None else time.time())
    span = max(300.0, float(hours) * 3600.0)
    ts_start = ts_end - span
    slot_w = span / slots

    by_task: dict[str, list[dict[str, Any]]] = {}
    for pt in raw_ping or []:
        if not isinstance(pt, dict):
            continue
        tid = str(pt.get("task_id") or "")
        if not tid:
            continue
        by_task.setdefault(tid, []).append(pt)

    ordered_ids = list(probes_meta.keys()) if isinstance(probes_meta, dict) else []
    for tid in by_task:
        if tid not in ordered_ids:
            ordered_ids.append(tid)

    strips: list[dict[str, Any]] = []
    for tid in ordered_ids[:8]:
        pts = sorted(by_task.get(tid, []), key=lambda x: _safe_float(x.get("ts")))
        if not pts:
            continue
        name = str(probes_meta.get(tid) if isinstance(probes_meta, dict) else "") or f"探测 #{tid}"
        valid_vals = [float(p["latency"]) for p in pts if p.get("latency") is not None and _safe_float(p.get("latency"), -1) >= 0]
        typical = round(statistics.median(valid_vals), 1) if valid_vals else None
        latest_raw = pts[-1].get("latency")
        latest = round(float(latest_raw), 1) if latest_raw is not None else None
        avg_ms = round(sum(valid_vals) / len(valid_vals), 1) if valid_vals else None
        p95_ms = (
            round(sorted(valid_vals)[min(len(valid_vals) - 1, int(len(valid_vals) * 0.95))], 1)
            if valid_vals
            else None
        )

        # 丢包率优先用 Hub 下发值，否则按点级 loss 或 null 点比例计算
        if isinstance(loss_meta, dict) and tid in loss_meta and loss_meta[tid] is not None:
            loss_pct = round(min(100.0, max(0.0, float(loss_meta[tid]))), 1)
        else:
            point_losses = [
                min(100.0, max(0.0, float(p["loss"])))
                if p.get("loss") is not None
                else (100.0 if p.get("latency") is None else 0.0)
                for p in pts
            ]
            loss_pct = round(sum(point_losses) / len(point_losses), 1) if point_losses else 0.0

        buckets: list[list[float | None]] = [[] for _ in range(slots)]
        loss_buckets: list[list[float]] = [[] for _ in range(slots)]
        for p in pts:
            pt_ts = _safe_float(p.get("ts"))
            if pt_ts > 1e12:
                pt_ts /= 1000.0
            if pt_ts < ts_start or pt_ts > ts_end + slot_w:
                continue
            idx = max(0, min(slots - 1, int((pt_ts - ts_start) / slot_w)))
            lat_v = p.get("latency")
            buckets[idx].append(float(lat_v) if lat_v is not None else None)
            loss_v = (
                min(100.0, max(0.0, float(p["loss"])))
                if p.get("loss") is not None
                else (100.0 if lat_v is None else 0.0)
            )
            loss_buckets[idx].append(loss_v)

        slot_items: list[dict[str, Any]] = []
        for idx, vals in enumerate(buckets):
            slot_ts = int(ts_start + (idx + 0.5) * slot_w)
            lvals = loss_buckets[idx]
            if not vals:
                slot_items.append(
                    {
                        "ts": slot_ts,
                        "ms": None,
                        "tone": "none",
                        "depth": 0,
                        "loss_pct": None,
                        "loss_tone": "none",
                    }
                )
                continue
            slot_loss = round(sum(lvals) / len(lvals), 1) if lvals else 0.0
            loss_tone = "ok" if slot_loss == 0 else ("warn" if slot_loss < 20 else "hot")
            ok_vals = [v for v in vals if v is not None]
            if not ok_vals:
                slot_items.append(
                    {
                        "ts": slot_ts,
                        "ms": None,
                        "tone": "timeout",
                        "depth": 2,
                        "loss_pct": slot_loss,
                        "loss_tone": loss_tone,
                    }
                )
                continue
            med_v = round(statistics.median(ok_vals), 1)
            tone, depth = _block_tier(med_v, typical)
            slot_items.append(
                {
                    "ts": slot_ts,
                    "ms": med_v,
                    "tone": tone,
                    "depth": depth,
                    "loss_pct": slot_loss,
                    "loss_tone": loss_tone,
                }
            )

        # 保留高分辨率时序采样（最多 84 个桶），供抽屉「↑ 延迟 / ↓ 丢包率」镜像双轴图绘制平滑线 + 原始抖动
        series_slots = min(84, max(24, len(pts)))
        s_w = span / series_slots
        s_lat: list[list[float | None]] = [[] for _ in range(series_slots)]
        s_loss: list[list[float]] = [[] for _ in range(series_slots)]
        for p in pts:
            pt_ts = _safe_float(p.get("ts"))
            if pt_ts > 1e12:
                pt_ts /= 1000.0
            if pt_ts < ts_start or pt_ts > ts_end + s_w:
                continue
            s_idx = max(0, min(series_slots - 1, int((pt_ts - ts_start) / s_w)))
            lat_v = p.get("latency")
            s_lat[s_idx].append(float(lat_v) if lat_v is not None else None)
            loss_v = (
                min(100.0, max(0.0, float(p["loss"])))
                if p.get("loss") is not None
                else (100.0 if lat_v is None else 0.0)
            )
            s_loss[s_idx].append(loss_v)

        series_items: list[dict[str, Any]] = []
        for s_idx in range(series_slots):
            s_ts = int(ts_start + (s_idx + 0.5) * s_w)
            lv_all = s_lat[s_idx]
            if not lv_all:
                series_items.append({"ts": s_ts, "ms": None, "loss": None})
                continue
            ok_v = [v for v in lv_all if v is not None]
            avg_loss = round(sum(s_loss[s_idx]) / len(s_loss[s_idx]), 1)
            series_items.append(
                {
                    "ts": s_ts,
                    "ms": round(statistics.median(ok_v), 1) if ok_v else None,
                    "loss": avg_loss,
                }
            )

        strips.append(
            {
                "task_id": tid,
                "name": name,
                "latest_ms": latest,
                "typical_ms": typical,
                "avg_ms": avg_ms,
                "p95_ms": p95_ms,
                "loss_pct": loss_pct,
                "slots": slot_items,
                "series": series_items,
            }
        )
    return strips


def fetch_node_history(
    config: dict[str, str],
    node_id: int,
    *,
    hours: int = 1,
    now_ts: float | None = None,
) -> dict[str, Any]:
    """按需拉取单个 Monitor 节点的历史资源曲线与 Ping 延迟色块条（并发 ≤2 + 45s 缓存）。"""
    hrs = max(1, min(168, int(hours)))
    raw_url = (config.get("probe_url") or "").strip().rstrip("/")
    if not raw_url or config.get("probe_enabled") != "1":
        return {"hours": hrs, "metrics": [], "pings": [], "cached": False}

    ts = float(now_ts if now_ts is not None else time.time())
    cache_ttl = 120 if hrs > 24 else HISTORY_CACHE_TTL
    cache_key = (raw_url, int(node_id), hrs)
    with _lock:
        hit = _history_cache.get(cache_key)
        if hit and (ts - hit[0]) < cache_ttl:
            return {**hit[1], "cached": True}

    hub_url = validate_hub_url(raw_url)
    points = 60 if hrs <= 6 else (90 if hrs <= 24 else 120)
    path = f"/api/nodes/{int(node_id)}/metrics?hours={hrs}&points={points}"

    acquired = _history_sem.acquire(timeout=6.0)
    if not acquired:
        raise RuntimeError("Monitor 历史查询并发已满，请稍后再试")
    try:
        try:
            data = _hub_get_json(hub_url, path, config, timeout=12.0)
        except _HubBusyError:
            time.sleep(1.2)
            data = _hub_get_json(hub_url, path, config, timeout=12.0)
    finally:
        _history_sem.release()

    with _lock:
        cached_node = _state["nodes_by_id"].get(int(node_id)) or {}
    node_mem_total = _safe_float(cached_node.get("mem_total"))
    top_mem_total = _safe_float(data.get("mem_total"))

    metrics_out: list[dict[str, Any]] = []
    for b in data.get("metrics") or []:
        if not isinstance(b, dict):
            continue
        bts = _safe_int(b.get("ts"), 0)
        if bts > 10**12:
            bts //= 1000
        # Monitor Hub 历史桶通常只带 mem_used（字节），总内存需回退到顶层或 /api/nodes 节点快照
        mem_total = _safe_float(b.get("mem_total")) or top_mem_total or node_mem_total
        mem_used = _safe_float(b.get("mem_used"))
        mem_pct = (
            round(min(100.0, mem_used / mem_total * 100.0), 1)
            if mem_total > 0 and mem_used > 0
            else round(min(100.0, _safe_float(b.get("mem"))), 1)
        )
        metrics_out.append(
            {
                "ts": bts,
                "cpu": round(min(100.0, _safe_float(b.get("cpu"))), 1),
                "mem_pct": mem_pct,
                "rx_bps": round(_safe_float(b.get("net_rx")), 1),
                "tx_bps": round(_safe_float(b.get("net_tx")), 1),
            }
        )

    pings_out = build_ping_strips(
        data.get("ping") or [],
        data.get("probes") or {},
        data.get("loss") or {},
        hours=hrs,
        slots=20,
        now_ts=ts,
    )
    payload = {
        "node_id": int(node_id),
        "hours": hrs,
        "step": _safe_int(data.get("step"), 60),
        "metrics": metrics_out,
        "pings": pings_out,
        "cached": False,
    }
    with _lock:
        _cache_history_put((hub_url, int(node_id), hrs), ts, payload)
        _cache_history_put(cache_key, ts, payload)
    return payload


def evaluate_bursts(
    servers: list[dict[str, Any]],
    config: dict[str, str],
    *,
    overlays: dict[int, dict[str, Any]] | None = None,
    now_ts: float | None = None,
) -> list[tuple[dict[str, Any], dict[str, Any], float, int]]:
    """检测持续超出出向突发带宽阈值（MB/s）的实例，返回待告警列表。

    返回元素：(server, overlay, tx_mbps, sustained_seconds)
    """
    threshold_mbps = _safe_float(config.get("probe_burst_mbps"))
    if threshold_mbps <= 0 or config.get("probe_enabled") != "1":
        with _lock:
            _burst_since.clear()
        return []

    need_sec = max(15, min(600, _safe_int(config.get("probe_burst_seconds"), 60) or 60))
    ts = float(now_ts if now_ts is not None else time.time())
    auto_match = config.get("probe_auto_match", "1") == "1"

    with _lock:
        nodes = list(_state["nodes"])

    threshold_bps = threshold_mbps * 1024.0 * 1024.0
    triggered: list[tuple[dict[str, Any], dict[str, Any], float, int]] = []
    seen_sids: set[int] = set()
    for srv in servers:
        sid = int(srv["id"])
        seen_sids.add(sid)
        ov = overlays.get(sid) if overlays is not None else build_server_probe_overlay(srv, nodes, auto_match=auto_match, now_ts=ts)
        if ov is None or not ov["online"] or ov["net_tx_bps"] < threshold_bps:
            with _lock:
                _burst_since.pop(sid, None)
            continue
        with _lock:
            since = _burst_since.setdefault(sid, ts)
            sustained = int(ts - since)
            last_alert = float(_burst_alerted_at.get(sid, 0.0))
            if sustained >= need_sec and (ts - last_alert) >= BURST_COOLDOWN_SEC:
                _burst_alerted_at[sid] = ts
                tx_mbps = round(ov["net_tx_bps"] / (1024.0 * 1024.0), 2)
                triggered.append((srv, ov, tx_mbps, sustained))

    with _lock:
        for stale_sid in list(_burst_since.keys()):
            if stale_sid not in seen_sids:
                _burst_since.pop(stale_sid, None)
    return triggered


def _is_pool_shared_server(server: dict[str, Any]) -> bool:
    """判断该实例所在阿里云账号+CDT 共享池下是否存在 >= 2 台实例。"""
    try:
        key = _server_pool_key(server)
        same = sum(1 for s in repo.list_servers() if _server_pool_key(s) == key)
        return same >= 2
    except Exception:  # noqa: BLE001
        return False


def server_telemetry(server_id: int) -> dict[str, Any] | None:
    """只读内存探针快照（0 磁盘 IO、0 网络请求），供换班/均衡引擎排空早退与就绪交叉校验。"""
    cfg = repo.get_settings()
    if cfg.get("probe_enabled") != "1" or not (cfg.get("probe_url") or "").strip():
        return None
    srv = repo.get_server(int(server_id))
    if srv is None:
        return None
    with _lock:
        nodes = list(_state["nodes"])
    if not nodes:
        return None
    auto_match = cfg.get("probe_auto_match", "1") == "1"
    node, _ = match_server_node(srv, nodes, auto_match=auto_match)
    if node is None:
        return None
    m = node.get("metrics") or {}
    now = time.time()
    last_seen = _safe_int(node.get("last_seen"), 0)
    return {
        "node_id": int(node["id"]),
        "online": bool(node.get("online")),
        "last_seen_ago": max(0, int(now - last_seen)) if last_seen > 0 else 9999,
        "uptime": _safe_int(m.get("uptime"), 0),
        "tcp": _safe_int(m.get("tcp"), 0),
        "udp": _safe_int(m.get("udp"), 0),
        "net_rx_bps": _safe_float(m.get("net_rx"), 0.0),
        "net_tx_bps": _safe_float(m.get("net_tx"), 0.0),
    }


def flush_server_calibration(server_id: int) -> None:
    """换班停机/回滚边界强制落盘探针校准状态，消除 5 分钟节流窗口导致的重启漂移。"""
    sid = int(server_id)
    now = time.time()
    pending: dict[str, Any] | None = None
    with _lock:
        anchor = _anchors.get(sid)
        track = _tx_tracks.get(sid)
        if anchor is not None and track is not None:
            pending = _prepare_calibration_payload(anchor, track, now, force=True)
    _write_calibration_payload(sid, pending)


def evaluate_assist_stop(
    servers: list[dict[str, Any]],
    config: dict[str, str],
    *,
    overlays: dict[int, dict[str, Any]] | None = None,
    now_ts: float | None = None,
) -> list[tuple[dict[str, Any], dict[str, Any]]]:
    """可选高级护盾：当 probe_assist_stop=1 且 (官方CDT + 探针未入账出向) >= 停机阈值时返回候选实例。

    严格护栏：
      - 默认关闭（probe_assist_stop != '1' 时永远返回空）；
      - 仅对 Running 且官方 CDT 尚未超限（避免与官方主循环重复）的实例生效；
      - 必须通过 compute_unbilled_delta 的物理合理性校验（est_plausible=True）且 delta >= 0.05 GB；
      - 同账号共享池双活重叠期（预热 / 排空）：若池内有多台同时运行，仅拦截自身确实在跑量的实例，
        避免一台刚预热起机、自身增量几乎为 0 的接班机被旧机池流量连坐锁死；
      - 同一实例 15 分钟冷却，避免重复发停机指令。
    """
    if config.get("probe_enabled") != "1" or config.get("probe_assist_stop") != "1":
        return []
    ts = float(now_ts if now_ts is not None else time.time())
    auto_match = config.get("probe_auto_match", "1") == "1"

    with _lock:
        nodes = list(_state["nodes"])

    # 先对全部实例构建叠加对象并合并同账号同池未入账增量（优先复用调用方传入的 overlays）
    if overlays is None:
        overlays = {}
        pool_counts: dict[tuple[str, str], int] = {}
        for srv in servers:
            pkey = _server_pool_key(srv)
            pool_counts[pkey] = pool_counts.get(pkey, 0) + 1
        for srv in servers:
            ov = build_server_probe_overlay(
                srv,
                nodes,
                auto_match=auto_match,
                now_ts=ts,
                pool_shared=pool_counts.get(_server_pool_key(srv), 0) >= 2,
            )
            if ov is not None:
                overlays[int(srv["id"])] = ov
        _apply_pool_aggregation(servers, overlays)

    # 统计每个同账号共享池里正在运行且有自身流量的实例，防预热新机被连坐双停
    running_by_pool: dict[tuple[str, str], list[tuple[int, float]]] = {}
    for srv in servers:
        if str(srv.get("instance_status") or "") != "Running":
            continue
        sid = int(srv["id"])
        ov = overlays.get(sid)
        if ov is None:
            continue
        running_by_pool.setdefault(_server_pool_key(srv), []).append(
            (sid, float(ov.get("self_unbilled_tx_gb") or 0.0))
        )

    candidates: list[tuple[dict[str, Any], dict[str, Any]]] = []
    for srv in servers:
        if str(srv.get("instance_status") or "") != "Running":
            continue
        cdt_raw = srv.get("traffic_used")
        thr = float(srv.get("threshold_gb") or 0)
        if cdt_raw is None or thr <= 0:
            continue
        official_gb = float(cdt_raw)
        if official_gb >= thr:
            continue  # 官方 CDT 已达阈值，交由主对账引擎处理
        sid = int(srv["id"])
        ov = overlays.get(sid)
        if ov is None or not ov["online"] or not ov["est_plausible"]:
            continue
        if ov["unbilled_tx_gb"] < 0.05:
            continue
        if ov["estimated_total_gb"] < thr:
            continue
        # 共享池双活重叠期保护：若本机几乎未跑量（<0.05GB）且同池另有活跃跑量成员，跳过本机防双停
        if ov.get("pool_shared"):
            peers = running_by_pool.get(_server_pool_key(srv), [])
            self_gb = float(ov.get("self_unbilled_tx_gb") or 0.0)
            if len(peers) >= 2 and self_gb < 0.05 and any(p_gb >= 0.05 for p_id, p_gb in peers if p_id != sid):
                continue
        with _lock:
            last_stop = float(_assist_stopped_at.get(sid, 0.0))
            if (ts - last_stop) < ASSIST_STOP_COOLDOWN_SEC:
                continue
            _assist_stopped_at[sid] = ts
        candidates.append((srv, ov))
    return candidates


def format_cycle_key(now_ts: float | None = None) -> str:
    return dt.datetime.fromtimestamp(now_ts or time.time()).strftime("%Y-%m")
