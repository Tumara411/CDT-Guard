"""业务主动就绪探活原语（Layer 0，仅依赖标准库 + settings）。

面向代理与 Web/API 轮班场景：
  - 支持 `none`（仅校验 ECS Running + IP）、`tcp`（代理端口 SYN-ACK 建连，推荐用于 Reality/VLESS/Trojan/sing-box）、
    `tls`（TCP + TLS 握手与可选 SNI 校验）、`http` / `https`（直连节点 IP + Host/SNI 校验状态码）；
  - SSRF 防护：生产环境下仅允许探测公网 IPv4 / IPv6 地址，拒绝内网 / 回环 / 链路本地地址；
  - 零侵入离线单测：支持 `settings.DRY_RUN` 与 `set_mock_probe()` 确定性内存桩。
"""

from __future__ import annotations

from dataclasses import dataclass
import http.client
import ipaddress
import json
import socket
import ssl
import time
from typing import Any, Callable

from . import settings

VALID_TYPES = ("none", "tcp", "tls", "http", "https")

_MOCK_PROBE: Callable[[str, dict[str, Any], str], "ProbeResult"] | None = None


@dataclass
class ProbeResult:
    ok: bool
    latency_ms: float = 0.0
    detail: str = ""
    error_kind: str = ""  # "" | "invalid_ip" | "timeout" | "refused" | "tls" | "http" | "error"


def set_mock_probe(
    fn: Callable[[str, dict[str, Any], str], ProbeResult] | None,
) -> None:
    """仅供离线单测与混沌回归注入确定性探活结果；传 None 恢复真实探测。"""
    global _MOCK_PROBE
    _MOCK_PROBE = fn


def _is_public_ip(ip: str) -> bool:
    try:
        addr = ipaddress.ip_address((ip or "").strip())
    except ValueError:
        return False
    if addr.version == 4:
        return not (addr.is_private or addr.is_loopback or addr.is_link_local or addr.is_reserved)
    return (
        addr.is_global
        and not (
            addr.is_private
            or addr.is_loopback
            or addr.is_link_local
            or addr.is_reserved
            or addr.is_multicast
        )
    )


def parse_config(raw: Any) -> dict[str, Any]:
    """将 health_check_json 字符串或字典归一化为标准配置。"""
    data: dict[str, Any] = {}
    if isinstance(raw, dict):
        data = dict(raw)
    elif isinstance(raw, str) and raw.strip():
        try:
            loaded = json.loads(raw)
            if isinstance(loaded, dict):
                data = loaded
        except json.JSONDecodeError:
            data = {}

    ptype = str(data.get("type") or "none").strip().lower()
    if ptype not in VALID_TYPES:
        ptype = "none"

    try:
        port = int(data.get("port") or 0)
    except (TypeError, ValueError):
        port = 0
    if ptype != "none" and not (1 <= port <= 65535):
        if ptype == "http":
            port = 80
        elif ptype in ("https", "tls"):
            port = 443
        else:
            ptype = "none"
            port = 0

    path = str(data.get("path") or "/").strip() or "/"
    if not path.startswith("/"):
        path = "/" + path
    sni = str(data.get("sni") or "").strip()
    try:
        expect_status = int(data.get("expect_status") or 0)
    except (TypeError, ValueError):
        expect_status = 0
    if expect_status and not (100 <= expect_status <= 599):
        expect_status = 200
    try:
        timeout = float(data.get("timeout") or 3.0)
    except (TypeError, ValueError):
        timeout = 3.0
    timeout = max(1.0, min(10.0, timeout))
    try:
        consecutive = int(data.get("consecutive") or 3)
    except (TypeError, ValueError):
        consecutive = 3
    consecutive = max(1, min(10, consecutive))
    insecure = bool(data.get("insecure", False))

    return {
        "type": ptype,
        "port": port,
        "path": path,
        "sni": sni,
        "expect_status": expect_status,
        "timeout": timeout,
        "consecutive": consecutive,
        "insecure": insecure,
    }


def validate_config(raw: Any) -> str:
    """校验并序列化为落库 JSON；type=none 返回空串以保持整洁。"""
    if raw is None or raw == "":
        return ""
    if isinstance(raw, str):
        raw_str = raw.strip()
        if not raw_str:
            return ""
        try:
            parsed_raw = json.loads(raw_str)
        except json.JSONDecodeError as exc:
            raise ValueError("健康检查配置不是合法的 JSON") from exc
        if not isinstance(parsed_raw, dict):
            raise ValueError("健康检查配置必须是 JSON 对象")
    elif isinstance(raw, dict):
        parsed_raw = raw
    else:
        raise ValueError("健康检查配置格式无效")

    ptype = str(parsed_raw.get("type") or "none").strip().lower()
    if ptype not in VALID_TYPES:
        raise ValueError("探活类型仅支持 none / tcp / tls / http / https")
    if ptype == "none":
        return ""
    try:
        port = int(parsed_raw.get("port") or 0)
    except (TypeError, ValueError) as exc:
        raise ValueError("探活端口必须是 1–65535 的整数") from exc
    if not (1 <= port <= 65535):
        raise ValueError("探活端口必须在 1–65535 之间")

    cfg = parse_config(parsed_raw)
    return json.dumps(cfg, ensure_ascii=False, separators=(",", ":"))


def is_probe_enabled(raw: Any) -> bool:
    cfg = parse_config(raw)
    return cfg["type"] != "none" and int(cfg["port"] or 0) > 0


def probe_once(
    ip: str,
    raw_cfg: Any,
    *,
    default_host: str = "",
) -> ProbeResult:
    """对目标节点 IP 执行单次 L4/L7 主动探活。"""
    cfg = parse_config(raw_cfg)
    ptype = cfg["type"]
    if ptype == "none":
        return ProbeResult(ok=True, latency_ms=0.0, detail="未配置端口探活，已放行")

    if _MOCK_PROBE is not None:
        return _MOCK_PROBE(ip, cfg, default_host)

    clean_ip = (ip or "").strip()
    if not clean_ip:
        return ProbeResult(ok=False, detail="目标缺少公网 IP", error_kind="invalid_ip")

    if settings.DRY_RUN:
        return ProbeResult(ok=True, latency_ms=1.0, detail=f"{ptype.upper()}:{cfg['port']} 模拟就绪")

    if not _is_public_ip(clean_ip):
        return ProbeResult(
            ok=False,
            detail=f"拒绝探测非公网地址 {clean_ip}",
            error_kind="invalid_ip",
        )

    port = int(cfg["port"])
    timeout = float(cfg["timeout"])
    sni = str(cfg.get("sni") or "").strip() or (default_host or "").strip() or clean_ip
    insecure = bool(cfg.get("insecure", False))
    t0 = time.monotonic()

    try:
        if ptype == "tcp":
            with socket.create_connection((clean_ip, port), timeout=timeout):
                ms = (time.monotonic() - t0) * 1000.0
                return ProbeResult(ok=True, latency_ms=round(ms, 1), detail=f"TCP:{port} {ms:.0f}ms")

        if ptype == "tls":
            ctx = ssl.create_default_context()
            if insecure:
                ctx.check_hostname = False
                ctx.verify_mode = ssl.CERT_NONE
            with socket.create_connection((clean_ip, port), timeout=timeout) as sock:
                with ctx.wrap_socket(sock, server_hostname=sni):
                    ms = (time.monotonic() - t0) * 1000.0
                    return ProbeResult(ok=True, latency_ms=round(ms, 1), detail=f"TLS:{port} {ms:.0f}ms")

        # http / https：直连节点 IP，注入目标域名 Host / SNI
        path = str(cfg.get("path") or "/")
        expect = int(cfg.get("expect_status") or 0)
        if ptype == "https":
            ctx = ssl.create_default_context()
            if insecure:
                ctx.check_hostname = False
                ctx.verify_mode = ssl.CERT_NONE

            class _SNIHTTPSConnection(http.client.HTTPSConnection):
                def connect(self) -> None:
                    raw_sock = socket.create_connection((self.host, self.port), self.timeout)
                    self.sock = ctx.wrap_socket(raw_sock, server_hostname=sni)

            conn: http.client.HTTPConnection = _SNIHTTPSConnection(clean_ip, port, timeout=timeout)
        else:
            conn = http.client.HTTPConnection(clean_ip, port, timeout=timeout)

        try:
            conn.request(
                "GET",
                path,
                headers={"Host": sni, "User-Agent": "CDT-Guard-Readiness/1.0", "Connection": "close"},
            )
            resp = conn.getresponse()
            resp.read(256)
            ms = (time.monotonic() - t0) * 1000.0
            code = int(resp.status)
            ok = (code == expect) if expect else (200 <= code < 400)
            if ok:
                return ProbeResult(
                    ok=True,
                    latency_ms=round(ms, 1),
                    detail=f"{ptype.upper()}:{port}{path} HTTP {code} {ms:.0f}ms",
                )
            return ProbeResult(
                ok=False,
                latency_ms=round(ms, 1),
                detail=f"{ptype.upper()}:{port}{path} 返回 HTTP {code}",
                error_kind="http",
            )
        finally:
            try:
                conn.close()
            except Exception:
                pass
    except (TimeoutError, socket.timeout):
        ms = (time.monotonic() - t0) * 1000.0
        return ProbeResult(
            ok=False,
            latency_ms=round(ms, 1),
            detail=f"{ptype.upper()}:{port} 连接超时（>{timeout:g}s）",
            error_kind="timeout",
        )
    except ConnectionRefusedError:
        ms = (time.monotonic() - t0) * 1000.0
        return ProbeResult(
            ok=False,
            latency_ms=round(ms, 1),
            detail=f"{ptype.upper()}:{port} 端口未监听（Connection Refused）",
            error_kind="refused",
        )
    except ssl.SSLError as exc:
        ms = (time.monotonic() - t0) * 1000.0
        return ProbeResult(
            ok=False,
            latency_ms=round(ms, 1),
            detail=f"TLS 握手失败：{str(exc)[:100]}",
            error_kind="tls",
        )
    except OSError as exc:
        ms = (time.monotonic() - t0) * 1000.0
        return ProbeResult(
            ok=False,
            latency_ms=round(ms, 1),
            detail=f"{ptype.upper()}:{port} 探测异常：{str(exc)[:100]}",
            error_kind="error",
        )
