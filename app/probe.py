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

log = logging.getLogger("cdt-guard.probe")

SPEED_WINDOW_SEC = 600  # 首屏 10 分钟实时双线网速波纹窗口
HISTORY_CACHE_TTL = 45.0  # 节点历史指标 / 延迟缓存秒数
CDT_LAG_WINDOW_SEC = 900  # 阿里云 CDT 账单滞后窗口（15 分钟），避免同步 CDT 时洗掉在途未入账流量
PROBE_HOLD_SEC = 900  # 探针辅助预停机临时锁时长（15 分钟），待官方账单落地后再由官方裁决
ADAPTIVE_CRUISE_SEC = 300  # 动态变频校准：安全巡航间隔（5 分钟）
ADAPTIVE_FAST_SEC = 30  # 动态变频校准：逼近警戒加密间隔（30 秒）
BURST_COOLDOWN_SEC = 1800  # 同一实例突发带宽告警冷却（30 分钟）
ASSIST_STOP_COOLDOWN_SEC = 900  # 同一实例探针辅助预停机冷却（15 分钟）
LOGIN_FAIL_BACKOFF_SEC = 300.0  # 登录失败退避 5 分钟，避免触发 Monitor 5次/15min 锁定
GIB = float(1024**3)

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

# CDT 滞后窗单调水位：server_id -> {node_id, cdt_gb, checked_at, watermark_gb, recorded_at}
_anchors: dict[int, dict[str, Any]] = {}
# 每台实例单调出向计数与 30 分钟环形快照：server_id -> {node_id, last_raw_tx, last_ts, mono_gb, ring}
_tx_tracks: dict[int, dict[str, Any]] = {}

# 突发带宽持续计时与冷却：server_id -> timestamp
_burst_since: dict[int, float] = {}
_burst_alerted_at: dict[int, float] = {}
_assist_stopped_at: dict[int, float] = {}

# 节点历史 / 延迟短缓存：(url, node_id, hours) -> (fetched_at, payload)
_history_cache: dict[tuple[str, int, int], tuple[float, dict[str, Any]]] = {}

# 云厂商元数据 IP（严禁 SSRF 访问，防止泄露实例 RAM 角色凭据）
_BLOCKED_METADATA_IPS = {
    "169.254.169.254",
    "100.100.100.200",
    "169.254.170.2",
    "fd00:ec2::254",
}

_NORM_RE = re.compile(r"[\s\-_·•/\\()\[\]{}（）【】]+")


def reset_runtime_state() -> None:
    """清空内存缓存（用于配置变更或单元测试隔离）。"""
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
        # 域名场景：尽力解析一次，阻止指向云元数据 IP 的 DNS 重绑定
        try:
            infos = socket.getaddrinfo(host, parsed.port or (443 if parsed.scheme == "https" else 80))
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
                _history_cache[(hub_url.rstrip("/"), int(nid), int(hrs))] = (ts, payload)
    return nodes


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
    """挂上探针辅助预停机临时锁（持久化至 SQLite flags，重启不丢）。返回解锁时间戳。"""
    from . import db

    ts = float(now_ts if now_ts is not None else time.time())
    expire_at = int(ts + max(60, int(seconds)))
    db.execute(
        "INSERT INTO flags(key, created_at) VALUES(?, ?) "
        "ON CONFLICT(key) DO UPDATE SET created_at=excluded.created_at",
        (_probe_hold_key(server_id), expire_at),
    )
    return expire_at


def clear_probe_hold(server_id: int) -> None:
    """清除指定实例的探针临时锁（手动开机 / 跨月清零 / 过期自动释放）。"""
    from . import repo

    repo.clear_flag(_probe_hold_key(server_id))


def probe_hold_remaining(server_id: int, *, now_ts: float | None = None) -> int:
    """返回探针临时锁剩余秒数；过期则自动清理并返回 0。"""
    from . import db, repo

    row = db.query_one("SELECT created_at FROM flags WHERE key=?", (_probe_hold_key(server_id),))
    if not row:
        return 0
    try:
        expire_at = int(row["created_at"])
    except (TypeError, ValueError, KeyError):
        repo.clear_flag(_probe_hold_key(server_id))
        return 0
    ts = float(now_ts if now_ts is not None else time.time())
    rem = int(expire_at - ts)
    if rem <= 0:
        repo.clear_flag(_probe_hold_key(server_id))
        return 0
    return rem


def is_probe_held(server_id: int, *, now_ts: float | None = None) -> bool:
    """判断实例是否处于探针预停机临时锁期内。"""
    return probe_hold_remaining(server_id, now_ts=now_ts) > 0


def _advance_tx_track(sid: int, nid: int, cur_tx: float, ts: float) -> tuple[str, float, dict[str, Any]]:
    """维护每台实例单调递增的探针出向累计 GB 与 30 分钟环形历史快照。

    返回 (status, step_gb, track):
      - status == 'init'  : 首次观测或切换了绑定节点
      - status == 'reset' : 网卡计数器归零（重启 / 跨月重置），安全重锚
      - status == 'jump'  : 单步跳变超过 250 MB/s 物理上限，拒绝污染水位
      - status == 'ok'    : 正常观测
    """
    track = _tx_tracks.get(sid)
    if track is None or track["node_id"] != nid:
        ring: deque[tuple[float, float]] = deque(maxlen=240)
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
    if raw_step < 0:
        # 计数器归零（重启网卡 / 跨月重置）：安全重锚，不产生负数或尖峰
        ring = deque(maxlen=240)
        ring.append((ts, float(track["mono_gb"])))
        track["last_raw_tx"] = cur_tx
        track["last_ts"] = ts
        track["ring"] = ring
        return "reset", 0.0, track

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
    if not ring or (ts - ring[-1][0]) >= 10.0 or (mono_now - ring[-1][1]) >= 0.005:
        ring.append((ts, mono_now))
        keep_before = ts - CDT_LAG_WINDOW_SEC * 2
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


def compute_unbilled_delta(
    server: dict[str, Any],
    node: dict[str, Any] | None,
    *,
    now_ts: float | None = None,
    lag_sec: int = CDT_LAG_WINDOW_SEC,
) -> dict[str, Any]:
    """基于「滞后窗单调水位」估算未入账公网出向增量（GB）。

    与朴素「一查 CDT 就归零探针」不同：
      - 官方 CDT 刷新但尚未包含近 15 分钟在途流量时，保留滞后窗内的探针增量不被洗掉；
      - 官方 CDT 反超水位时立刻上拉补齐（覆盖未装探针的同池机器）；
      - 若 15 分钟静默后官方仍未上涨（如内网流量虚高），水位随滞后窗自然平滑回落到官方读数；
      - 跨月清零（官方读数大幅回落）或计数器重启归零时安全重锚。
    """
    ts = float(now_ts if now_ts is not None else time.time())
    sid = int(server["id"])
    cdt_val = server.get("traffic_used")
    cdt_gb = float(cdt_val) if cdt_val is not None else 0.0
    checked_at = _safe_int(server.get("traffic_checked_at"), 0)
    since_cdt = max(0, int(ts - checked_at)) if checked_at > 0 else 0

    if node is None:
        return {
            "unbilled_tx_gb": 0.0,
            "estimated_total_gb": round(cdt_gb, 3),
            "since_cdt_sec": since_cdt,
            "plausible": False,
        }

    cur_tx = _node_tx_counter(node)
    nid = int(node["id"])

    with _lock:
        status, step_gb, track = _advance_tx_track(sid, nid, cur_tx, ts)
        anchor = _anchors.get(sid)

        if anchor is None or anchor["node_id"] != nid or status in ("init", "reset"):
            _anchors[sid] = {
                "node_id": nid,
                "checked_at": checked_at,
                "cdt_gb": cdt_gb,
                "watermark_gb": cdt_gb,
                "recorded_at": ts,
            }
            return {
                "unbilled_tx_gb": 0.0,
                "estimated_total_gb": round(cdt_gb, 3),
                "since_cdt_sec": since_cdt,
                "plausible": False,
            }

        if status == "jump":
            return {
                "unbilled_tx_gb": 0.0,
                "estimated_total_gb": round(cdt_gb, 3),
                "since_cdt_sec": since_cdt,
                "plausible": False,
            }

        prev_cdt = float(anchor["cdt_gb"])
        watermark = float(anchor["watermark_gb"])

        # 跨月流量池重置（官方 CDT 显著回落）
        if cdt_gb < prev_cdt - 1.0:
            watermark = cdt_gb
            track["ring"] = deque([(ts, float(track["mono_gb"]))], maxlen=240)
        else:
            # 1) 探针新增出向实时推高水位
            watermark += step_gb
            # 2) 官方反超则立即上拉至官方真值
            if cdt_gb > watermark:
                watermark = cdt_gb
            # 3) 滞后窗上限校准：官方读数至多滞后 lag_sec 秒，故真实水位不会高于 cdt_gb + 近 lag_sec 秒探针增量
            recent_gb = _recent_tx_in_window(track, ts, lag_sec)
            ceiling = cdt_gb + recent_gb
            if watermark > ceiling:
                watermark = max(cdt_gb, ceiling)

        anchor["cdt_gb"] = cdt_gb
        anchor["checked_at"] = checked_at
        anchor["watermark_gb"] = watermark
        anchor["recorded_at"] = ts

        elapsed = max(1.0, ts - float(track["last_ts"]))
        eff_since = since_cdt if checked_at > 0 else int(elapsed)
        safe_delta = round(max(0.0, watermark - cdt_gb), 3)
        plausible = bool(node.get("online") and cdt_val is not None and eff_since <= 3600)
        return {
            "unbilled_tx_gb": safe_delta,
            "estimated_total_gb": round(cdt_gb + safe_delta, 3),
            "since_cdt_sec": eff_since,
            "plausible": plausible,
        }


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
) -> dict[str, Any] | None:
    """为单台实例构造精简、统一的探针实时遥测叠加对象（挂载在 server.probe 上）。"""
    node, mode = match_server_node(server, nodes, auto_match=auto_match)
    if node is None:
        return None
    m = node.get("metrics")
    est = compute_unbilled_delta(server, node, now_ts=now_ts)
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

    for srv in servers:
        sid = int(srv["id"])
        ov = build_server_probe_overlay(srv, nodes, auto_match=auto_match, now_ts=now_ts)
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

    # 任一实例处于探针临时锁期 → 加密校准，尽快等待官方 CDT 追平裁决
    for srv in servers:
        sid = int(srv["id"])
        if is_probe_held(sid, now_ts=ts):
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
        _history_cache[(hub_url, int(node_id), hrs)] = (ts, payload)
        _history_cache[cache_key] = (ts, payload)
    return payload


def evaluate_bursts(
    servers: list[dict[str, Any]],
    config: dict[str, str],
    *,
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
    threshold_bps = threshold_mbps * 1024.0 * 1024.0
    auto_match = config.get("probe_auto_match", "1") == "1"

    with _lock:
        nodes = list(_state["nodes"])

    triggered: list[tuple[dict[str, Any], dict[str, Any], float, int]] = []
    seen_sids: set[int] = set()
    for srv in servers:
        sid = int(srv["id"])
        seen_sids.add(sid)
        ov = build_server_probe_overlay(srv, nodes, auto_match=auto_match, now_ts=ts)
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


def evaluate_assist_stop(
    servers: list[dict[str, Any]],
    config: dict[str, str],
    *,
    now_ts: float | None = None,
) -> list[tuple[dict[str, Any], dict[str, Any]]]:
    """可选高级护盾：当 probe_assist_stop=1 且 (官方CDT + 探针未入账出向) >= 停机阈值时返回候选实例。

    严格护栏：
      - 默认关闭（probe_assist_stop != '1' 时永远返回空）；
      - 仅对 Running 且官方 CDT 尚未超限（避免与官方主循环重复）的实例生效；
      - 必须通过 compute_unbilled_delta 的物理合理性校验（est_plausible=True）且 delta >= 0.05 GB；
      - 同一实例 15 分钟冷却，避免重复发停机指令。
    """
    if config.get("probe_enabled") != "1" or config.get("probe_assist_stop") != "1":
        return []
    ts = float(now_ts if now_ts is not None else time.time())
    auto_match = config.get("probe_auto_match", "1") == "1"

    with _lock:
        nodes = list(_state["nodes"])

    # 先对全部实例构建叠加对象并合并同账号同池未入账增量
    overlays: dict[int, dict[str, Any]] = {}
    for srv in servers:
        ov = build_server_probe_overlay(srv, nodes, auto_match=auto_match, now_ts=ts)
        if ov is not None:
            overlays[int(srv["id"])] = ov
    _apply_pool_aggregation(servers, overlays)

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
        with _lock:
            last_stop = float(_assist_stopped_at.get(sid, 0.0))
            if (ts - last_stop) < ASSIST_STOP_COOLDOWN_SEC:
                continue
            _assist_stopped_at[sid] = ts
        candidates.append((srv, ov))
    return candidates


def format_cycle_key(now_ts: float | None = None) -> str:
    return dt.datetime.fromtimestamp(now_ts or time.time()).strftime("%Y-%m")
