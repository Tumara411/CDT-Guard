"""多服务商 DDNS（Cloudflare + 阿里云 DNS / Alidns），支持 IPv4（A）与 IPv6（AAAA）。

特性：
- Cloudflare：支持 API Token / Global Key、多级公共后缀（.com.cn / .co.uk 等）自动识别、
  Zone ID / Record ID 进程内缓存、缺失记录自动创建（可选）；
- 阿里云 DNS（Alidns）：复用官方 aliyun-python-sdk-core，支持更新与自动创建、TTL 自动兜底；
- IPv4 / IPv6 双栈支持，失败重试 3 次，统一返回状态文案供事件与通知回显。
"""

from __future__ import annotations

import hashlib
import ipaddress
import json
import logging
import socket
import threading
import time
from dataclasses import dataclass
from typing import Any

import requests
from requests.adapters import HTTPAdapter

from . import settings

log = logging.getLogger("cdt-guard.ddns")

# 复用 Cloudflare HTTPS 连接池，消除每次换班冷 TLS 握手耗时；
# 同时检测单测是否 monkeypatch 了 requests.get/post/put，兼容所有离线单测桩。
_ORIG_GET = requests.get
_ORIG_POST = requests.post
_ORIG_PUT = requests.put
_CF_SESSION = requests.Session()
_CF_ADAPTER = HTTPAdapter(pool_connections=8, pool_maxsize=16)
_CF_SESSION.mount("https://", _CF_ADAPTER)
_CF_SESSION.mount("http://", _CF_ADAPTER)


def _http_get(url: str, **kwargs: Any) -> requests.Response:
    if requests.get is not _ORIG_GET:
        return requests.get(url, **kwargs)
    return _CF_SESSION.get(url, **kwargs)


def _http_post(url: str, **kwargs: Any) -> requests.Response:
    if requests.post is not _ORIG_POST:
        return requests.post(url, **kwargs)
    return _CF_SESSION.post(url, **kwargs)


def _http_put(url: str, **kwargs: Any) -> requests.Response:
    if requests.put is not _ORIG_PUT:
        return requests.put(url, **kwargs)
    return _CF_SESSION.put(url, **kwargs)

API = "https://api.cloudflare.com/client/v4"
ALIDNS_DOMAIN = "alidns.aliyuncs.com"
ALIDNS_VERSION = "2015-01-09"

# 常见二级公共后缀（含国内/港澳台/海外与免费二级域），用于准确切分根域名与主机记录 RR
_MULTI_PART_TLDS = frozenset(
    {
        "com.cn", "net.cn", "org.cn", "gov.cn", "edu.cn", "ac.cn",
        "com.hk", "org.hk", "net.hk", "edu.hk", "gov.hk",
        "com.tw", "org.tw", "net.tw", "edu.tw", "gov.tw", "idv.tw",
        "co.uk", "org.uk", "me.uk", "ac.uk", "gov.uk", "net.uk",
        "co.jp", "ne.jp", "or.jp", "ac.jp", "go.jp",
        "com.sg", "org.sg", "net.sg", "edu.sg",
        "com.au", "net.au", "org.au", "edu.au",
        "co.kr", "or.kr", "ne.kr",
        "com.my", "net.my", "org.my",
        "co.nz", "net.nz", "org.nz",
        "co.in", "net.in", "org.in",
        "com.br", "net.br", "org.br",
        "com.tr", "co.za", "com.ru",
        "eu.org", "us.kg", "dpdns.org", "pp.ua", "nyc.mn",
    }
)

# Cloudflare Zone / Record ID 内存缓存（TTL 10 分钟，404 自动淘汰）
_CACHE_TTL = 600.0
_cf_cache_lock = threading.Lock()
_cf_zone_cache: dict[tuple[str, str], tuple[float, str]] = {}
_cf_record_cache: dict[tuple[str, str, str, str], tuple[float, str]] = {}

STATUS_SYNCED = "✅ 已同步"
# IP 没变、不需要动记录：对外文案和「已同步」统一，通知和事件进度里出现「无变化」
# 反而让用户以为没查。内部靠 DDNSResult.changed 区分，不靠文案。
STATUS_UNCHANGED = "✅ 已同步"
STATUS_INVALID_IP = "⚠️ IP 无效跳过"
STATUS_NO_RECORD_ID = "❌ 获取 ID 失败"
STATUS_UPDATE_FAILED = "❌ 更新失败"
# 状态值是「短句」：后面经常跟在「DDNS：」前缀后面（事件进度、通知里的
# `┃ ☁️ DDNS：…`），再带一个 DDNS 就重复了。概览那一行另由
# dns.STATUS_DISABLED_BRIEF 补前缀，和「✅ DDNS已同步（…）」对齐。
STATUS_DISABLED = "⏸ 未启用"
STATUS_ERROR = "❌ 同步异常"


@dataclass
class DDNSResult:
    status: str
    detail: str = ""
    changed: bool = False
    ip: str = ""
    # 更新前记录里的值：事件详情要写「旧 → 新」，通知里也能看出改了什么。
    # verify=True 时取自 Cloudflare 的实时内容；其余情况取本地缓存的上次 IP。
    previous: str = ""
    # 本次实际生效的 TTL 秒数（CF 橙云边缘收敛按 10s 估算；Alidns 免费版强制降级为 600s）
    effective_ttl: int = 60
    # True 表示期望 TTL 被解析商强行拉大（如 Alidns 免费版 60s -> 600s）
    ttl_clamped: bool = False

    def __str__(self) -> str:  # 直接塞进通知文案
        return self.status


# --------------------------------------------------------------------------
# 记录名
# --------------------------------------------------------------------------

def is_valid_record(name: str) -> bool:
    """能不能当域名用：至少一层点、不带空白。

    加这一层是因为 records() 的结果会直接拿去删绑定表 —— 把库里写坏的值
    （比如 "not json at all"）当成记录名，会先把真记录删掉，再建一条垃圾行。
    """
    name = (name or "").strip()
    return bool(name) and "." in name and not any(ch.isspace() for ch in name)


def parse_records(config: dict[str, str]) -> list[str] | None:
    """解析 ddns_records 里的记录名。

    返回 None 表示「值在、但读不懂」（不是列表，或列表里混了不是域名的东西）。
    调用方必须把 None 和空列表分开：空列表是用户清空，None 是配置坏了 ——
    后者不许拿来删绑定表，否则手改一次库就把所有域名解绑了。
    """
    raw = (config.get("ddns_records") or "").strip()
    if not raw:
        return []
    try:
        parsed = json.loads(raw)
    except json.JSONDecodeError:
        # 手改过配置文件、写成一行一条的也认
        parsed = raw.splitlines()
    if not isinstance(parsed, list):
        return None
    items = [str(item).strip() for item in parsed]
    items = [item for item in items if item]
    if any(not is_valid_record(item) for item in items):
        return None
    return items


def records(config: dict[str, str]) -> list[str]:
    """全部 DDNS 记录名。第一条是默认记录：单机保活和没单独指定域名的换班组都用它。

    ddns_records 存 JSON 数组；老库里只有单条 ddns_record 时自动当成一条，
    所以升级不需要迁移脚本。
    """
    items = parse_records(config)
    if items is None:
        # 读不懂就当没有：展示层退回「未配置」，不把垃圾值当域名去解析
        items = []
    if not items:
        single = (config.get("ddns_record") or "").strip()
        if is_valid_record(single):
            items = [single]
    # 去重但保留顺序
    seen: set[str] = set()
    unique: list[str] = []
    for item in items:
        if item.lower() not in seen:
            seen.add(item.lower())
            unique.append(item)
    return unique


def default_record(config: dict[str, str]) -> str:
    items = records(config)
    return items[0] if items else ""


def _record_of(config: dict[str, str], record: str | None = None) -> str:
    return (record or "").strip() or default_record(config)


def _headers(config: dict[str, str]) -> dict[str, str]:
    mode = (config.get("ddns_cf_auth_mode") or "token").lower()
    if mode == "global_key":
        email = config.get("ddns_cf_email", "")
        key = config.get("ddns_cf_key", "")
        if not email or not key:
            raise ValueError("Cloudflare Global API Key 模式需要同时填写邮箱和 Key")
        return {"X-Auth-Email": email, "X-Auth-Key": key, "Content-Type": "application/json"}
    token = config.get("ddns_cf_token", "")
    if not token:
        raise ValueError("Cloudflare API Token 未配置")
    return {"Authorization": f"Bearer {token}", "Content-Type": "application/json"}


def _force_ipv4() -> None:
    try:
        import requests.packages.urllib3.util.connection as conn

        conn.allowed_gai_family = lambda: socket.AF_INET
    except Exception:
        pass


def is_public_ipv4(value: str) -> bool:
    try:
        address = ipaddress.ip_address((value or "").strip())
    except ValueError:
        return False
    return address.version == 4 and not (
        address.is_private or address.is_loopback or address.is_link_local or address.is_reserved
    )


def is_public_ipv6(value: str) -> bool:
    try:
        address = ipaddress.ip_address((value or "").strip())
    except ValueError:
        return False
    return (
        address.version == 6
        and address.is_global
        and not (
            address.is_private
            or address.is_loopback
            or address.is_link_local
            or address.is_reserved
            or address.is_multicast
        )
    )


def normalize_record_type(record_type: str | None) -> str:
    return "AAAA" if str(record_type or "A").strip().upper() == "AAAA" else "A"


def is_public_ip(value: str, record_type: str = "A") -> bool:
    return is_public_ipv6(value) if normalize_record_type(record_type) == "AAAA" else is_public_ipv4(value)


def split_domain_rr(record: str) -> tuple[str, str]:
    """把完整域名拆成 (根域名, 主机记录 RR)，兼容 .com.cn / .co.uk / .eu.org 等多级后缀。"""
    clean = (record or "").strip().strip(".").lower()
    parts = clean.split(".")
    if len(parts) <= 2:
        return clean, "@"
    if ".".join(parts[-2:]) in _MULTI_PART_TLDS:
        if len(parts) == 3:
            return clean, "@"
        return ".".join(parts[-3:]), ".".join(parts[:-3])
    return ".".join(parts[-2:]), ".".join(parts[:-2])


def _root_domain(record: str) -> str:
    root, _ = split_domain_rr(record)
    return root


def _candidate_zones(record: str) -> list[str]:
    """生成用于 Cloudflare /zones 自动探测的候选根域名列表（优先准确的多级后缀）。"""
    clean = (record or "").strip().strip(".").lower()
    parts = clean.split(".")
    primary = _root_domain(clean)
    candidates: list[str] = [primary] if primary else []
    for i in range(max(0, len(parts) - 4), len(parts) - 1):
        cand = ".".join(parts[i:])
        if cand and cand not in candidates and "." in cand:
            candidates.append(cand)
    return candidates


def _auth_sig(config: dict[str, str]) -> str:
    raw = "|".join(
        [
            config.get("ddns_cf_auth_mode") or "token",
            config.get("ddns_cf_token") or "",
            config.get("ddns_cf_email") or "",
            config.get("ddns_cf_key") or "",
        ]
    )
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:16]


def clear_cache() -> None:
    with _cf_cache_lock:
        _cf_zone_cache.clear()
        _cf_record_cache.clear()


def _resolve_zone_id(headers: dict[str, str], config: dict[str, str], record: str) -> str:
    zone_id = (config.get("ddns_zone_id") or "").strip()
    if zone_id:
        return zone_id
    if not record:
        raise ValueError("DDNS 记录名未配置")

    sig = _auth_sig(config)
    now = time.time()
    candidates = _candidate_zones(record)
    with _cf_cache_lock:
        for root in candidates:
            hit = _cf_zone_cache.get((sig, root))
            if hit and now - hit[0] < _CACHE_TTL:
                return hit[1]

    for root in candidates:
        response = _http_get(
            f"{API}/zones",
            headers=headers,
            params={"name": root, "status": "active"},
            timeout=settings.HTTP_TIMEOUT,
        )
        payload = response.json() if response.content else {}
        zones = payload.get("result") or []
        if response.status_code == 200 and zones:
            zid = str(zones[0]["id"])
            with _cf_cache_lock:
                _cf_zone_cache[(sig, root)] = (now, zid)
            return zid

    raise ValueError(f"无法自动识别 {candidates[0] if candidates else record} 的 Zone ID，请手动填写")


def _find_record(
    headers: dict[str, str], zone_id: str, record: str, record_type: str = "A"
) -> tuple[str, str] | None:
    """查询记录，返回 (记录 ID, 当前指向的 IP)。"""
    rtype = normalize_record_type(record_type)
    response = _http_get(
        f"{API}/zones/{zone_id}/dns_records",
        headers=headers,
        params={"name": record, "type": rtype},
        timeout=settings.HTTP_TIMEOUT,
    )
    if response.status_code != 200:
        log.warning("查询 DNS 记录失败 HTTP %s", response.status_code)
        return None
    payload = response.json()
    if payload.get("success") and payload.get("result"):
        item = payload["result"][0]
        return str(item["id"]), str(item.get("content") or "")
    return None


def _create_cf_record(
    headers: dict[str, str],
    zone_id: str,
    record: str,
    record_type: str,
    ip: str,
    ttl: int,
    proxied: bool,
) -> tuple[bool, str, str]:
    """在 Cloudflare 自动新建缺失的 DNS 记录，返回 (成功, record_id, 错误信息)。"""
    rtype = normalize_record_type(record_type)
    response = _http_post(
        f"{API}/zones/{zone_id}/dns_records",
        headers=headers,
        json={
            "type": rtype,
            "name": record,
            "content": ip,
            "ttl": ttl,
            "proxied": proxied,
        },
        timeout=settings.HTTP_TIMEOUT,
    )
    payload = response.json() if response.content else {}
    if response.status_code in (200, 201) and payload.get("success"):
        rid = str((payload.get("result") or {}).get("id") or "")
        return True, rid, ""
    return False, "", f"创建记录失败 HTTP {response.status_code}"


# --------------------------------------------------------------------------
# 阿里云 DNS（Alidns 2015-01-09）
# --------------------------------------------------------------------------

def _alidns_call(config: dict[str, str], action: str, params: dict[str, str]) -> dict[str, Any]:
    from aliyunsdkcore.client import AcsClient
    from aliyunsdkcore.request import CommonRequest

    ak = (config.get("ddns_ali_ak") or "").strip()
    sk = (config.get("ddns_ali_sk") or "").strip()
    if not ak or not sk:
        raise ValueError("阿里云 DNS 需要同时填写 AccessKey ID 和 AccessKey Secret")
    client = AcsClient(ak, sk, "cn-hangzhou", timeout=int(settings.HTTP_TIMEOUT))
    req = CommonRequest()
    req.set_domain(ALIDNS_DOMAIN)
    req.set_version(ALIDNS_VERSION)
    req.set_action_name(action)
    req.set_method("POST")
    for k, v in params.items():
        req.add_query_param(k, str(v))
    raw = client.do_action_with_exception(req)
    return json.loads(raw.decode("utf-8"))


def _alidns_find(config: dict[str, str], record: str, rtype: str) -> tuple[str, str, str, str] | None:
    """查询阿里云 DNS 子域名记录，返回 (record_id, current_value, domain_name, rr)。"""
    domain_name, rr = split_domain_rr(record)
    data = _alidns_call(
        config,
        "DescribeSubDomainRecords",
        {"DomainName": domain_name, "SubDomain": record, "Type": rtype},
    )
    items = (data.get("DomainRecords") or {}).get("Record") or []
    if not items:
        return None
    item = items[0]
    return (
        str(item.get("RecordId") or ""),
        str(item.get("Value") or ""),
        str(item.get("DomainName") or domain_name),
        str(item.get("RR") or rr),
    )


def _sync_aliyun(
    ip: str,
    config: dict[str, str],
    name: str,
    rtype: str,
    *,
    force: bool,
    verify: bool,
) -> DDNSResult:
    _force_ipv4()
    ttl = max(1, int(config.get("ddns_ttl") or 600))
    auto_create = config.get("ddns_auto_create") == "1"
    domain_name, rr = split_domain_rr(name)

    last_error = ""
    for attempt in range(1, 4):
        try:
            found = _alidns_find(config, name, rtype)
            if not found:
                if auto_create:
                    used_ttl = ttl
                    ttl_clamped = False
                    try:
                        _alidns_call(
                            config,
                            "AddDomainRecord",
                            {
                                "DomainName": domain_name,
                                "RR": rr,
                                "Type": rtype,
                                "Value": ip,
                                "TTL": str(ttl),
                            },
                        )
                    except Exception as exc:  # noqa: BLE001
                        if "ttl" in str(exc).lower() and ttl < 600:
                            _alidns_call(
                                config,
                                "AddDomainRecord",
                                {
                                    "DomainName": domain_name,
                                    "RR": rr,
                                    "Type": rtype,
                                    "Value": ip,
                                    "TTL": "600",
                                },
                            )
                            used_ttl = 600
                            ttl_clamped = True
                            log.warning(
                                "Alidns 免费版拒绝 TTL=%ss，已强制降级为 600s（%s），换班排空需同步延长",
                                ttl,
                                name,
                            )
                        else:
                            raise
                    log.info("Alidns 自动创建 %s 记录成功 %s -> %s", rtype, name, ip)
                    detail = f"{name} → {ip}" + ("（TTL 已降级为 600s）" if ttl_clamped else "")
                    return DDNSResult(
                        STATUS_SYNCED,
                        detail,
                        changed=True,
                        ip=ip,
                        previous="",
                        effective_ttl=used_ttl,
                        ttl_clamped=ttl_clamped,
                    )
                last_error = "记录不存在或查询失败"
                if attempt < 3:
                    time.sleep(1)
                continue

            record_id, current, _, real_rr = found
            if verify and not force and current == ip:
                log.info("Alidns 已是最新 %s -> %s，跳过更新", name, ip)
                return DDNSResult(
                    STATUS_UNCHANGED, "IP 未变化", ip=ip, previous=current, effective_ttl=max(ttl, 600)
                )

            used_ttl = ttl
            ttl_clamped = False
            try:
                _alidns_call(
                    config,
                    "UpdateDomainRecord",
                    {
                        "RecordId": record_id,
                        "RR": real_rr,
                        "Type": rtype,
                        "Value": ip,
                        "TTL": str(ttl),
                    },
                )
            except Exception as exc:  # noqa: BLE001
                # 阿里云免费版 DNS 最小 TTL 通常为 600 秒：自动兜底重试一次并显式标记 ttl_clamped
                if "ttl" in str(exc).lower() and ttl < 600:
                    _alidns_call(
                        config,
                        "UpdateDomainRecord",
                        {
                            "RecordId": record_id,
                            "RR": real_rr,
                            "Type": rtype,
                            "Value": ip,
                            "TTL": "600",
                        },
                    )
                    used_ttl = 600
                    ttl_clamped = True
                    log.warning(
                        "Alidns 免费版拒绝 TTL=%ss，已强制降级为 600s（%s），建议改用 Cloudflare 支持 60s TTL",
                        ttl,
                        name,
                    )
                elif "DomainRecordDuplicate" in str(exc):
                    return DDNSResult(
                        STATUS_UNCHANGED, "IP 未变化", ip=ip, previous=current, effective_ttl=max(ttl, 600)
                    )
                else:
                    raise
            log.info("Alidns 更新成功 %s (%s) -> %s", name, rtype, ip)
            detail = f"{name} → {ip}" + ("（TTL 已降级为 600s）" if ttl_clamped else "")
            return DDNSResult(
                STATUS_SYNCED,
                detail,
                changed=True,
                ip=ip,
                previous=current,
                effective_ttl=used_ttl,
                ttl_clamped=ttl_clamped,
            )
        except ValueError as exc:
            return DDNSResult(STATUS_ERROR, str(exc), ip=ip)
        except Exception as exc:  # noqa: BLE001
            last_error = str(exc)[:180]
            log.warning("Alidns 第 %s 次更新异常: %s", attempt, last_error)
        if attempt < 3:
            time.sleep(1)

    if "记录" in last_error:
        return DDNSResult(STATUS_NO_RECORD_ID, last_error, ip=ip)
    return DDNSResult(STATUS_UPDATE_FAILED, last_error, ip=ip)


def sync(
    ip: str,
    config: dict[str, str],
    force: bool = False,
    record: str | None = None,
    verify: bool = False,
    record_type: str = "A",
) -> DDNSResult:
    """把 ip 同步到 Cloudflare 或阿里云 DNS 的 A / AAAA 记录。

    record 为空时用默认记录（第一条）；换班组/均衡组可以指定自己那一条。
    """
    if config.get("ddns_enabled") != "1":
        return DDNSResult(STATUS_DISABLED, ip=ip)

    rtype = normalize_record_type(record_type)
    name = _record_of(config, record)
    if not name:
        return DDNSResult(STATUS_ERROR, "记录名未配置", ip=ip)
    if not is_public_ip(ip, rtype):
        log.warning("DDNS 跳过：IP 不可用 (%s, type=%s)", ip, rtype)
        return DDNSResult(STATUS_INVALID_IP, f"IP={ip or '空'}", ip=ip)

    if settings.DRY_RUN:
        previous = str(config.get("ddns_last_ip") or "")
        log.info("DRY RUN：假装已把 %s (%s) 同步到 %s", name, rtype, ip)
        same = verify and not force and previous == ip
        return DDNSResult(
            STATUS_UNCHANGED if same else STATUS_SYNCED,
            "IP 未变化" if same else f"{name} → {ip}",
            changed=not same,
            ip=ip,
            previous=previous,
        )

    if (
        not force
        and not verify
        and config.get("ddns_last_ip") == ip
        and (config.get("ddns_last_status") or "").startswith("✅")
    ):
        return DDNSResult(
            STATUS_UNCHANGED, "IP 未变化", ip=ip, previous=str(config.get("ddns_last_ip") or "")
        )

    provider = (config.get("ddns_provider") or "cloudflare").strip().lower()
    if provider in ("aliyun", "alidns"):
        return _sync_aliyun(ip, config, name, rtype, force=force, verify=verify)

    _force_ipv4()
    try:
        headers = _headers(config)
        zone_id = _resolve_zone_id(headers, config, name)
    except ValueError as exc:
        return DDNSResult(STATUS_ERROR, str(exc), ip=ip)
    except Exception as exc:  # noqa: BLE001 - 网络异常
        log.warning("DDNS 初始化失败: %s", exc)
        return DDNSResult(STATUS_ERROR, f"无法连接 Cloudflare：{exc}", ip=ip)

    sig = _auth_sig(config)
    rec_cache_key = (sig, zone_id, rtype, name.lower())
    ttl = int(config.get("ddns_ttl") or 60)
    proxied = config.get("ddns_proxied") == "1"
    eff_ttl = 10 if proxied else (300 if ttl <= 1 else ttl)
    auto_create = config.get("ddns_auto_create") == "1"

    last_error = ""
    attempts = 3
    for attempt in range(1, attempts + 1):
        try:
            record_id = ""
            current = str(config.get("ddns_last_ip") or "")
            used_cached_id = False
            if not verify:
                with _cf_cache_lock:
                    hit = _cf_record_cache.get(rec_cache_key)
                    if hit and time.time() - hit[0] < _CACHE_TTL:
                        record_id = hit[1]
                        used_cached_id = True

            if not record_id:
                found = _find_record(headers, zone_id, name, rtype)
                if not found:
                    if auto_create:
                        ok, new_rid, err_msg = _create_cf_record(
                            headers, zone_id, name, rtype, ip, ttl, proxied
                        )
                        if ok:
                            if new_rid:
                                with _cf_cache_lock:
                                    _cf_record_cache[rec_cache_key] = (time.time(), new_rid)
                            log.info("DDNS 自动创建 %s 记录成功 %s -> %s", rtype, name, ip)
                            return DDNSResult(
                                STATUS_SYNCED,
                                f"{name} → {ip}",
                                changed=True,
                                ip=ip,
                                previous="",
                                effective_ttl=eff_ttl,
                            )
                        last_error = err_msg
                        if attempt < attempts:
                            time.sleep(1)
                        continue
                    last_error = "记录不存在或查询失败"
                    if attempt < attempts:
                        time.sleep(1)
                    continue
                record_id, current = found
                with _cf_cache_lock:
                    _cf_record_cache[rec_cache_key] = (time.time(), record_id)

            if verify and not force and current == ip:
                log.info("DDNS 已是最新 %s -> %s，跳过更新", name, ip)
                return DDNSResult(
                    STATUS_UNCHANGED, "IP 未变化", ip=ip, previous=current, effective_ttl=eff_ttl
                )

            response = _http_put(
                f"{API}/zones/{zone_id}/dns_records/{record_id}",
                headers=headers,
                json={
                    "type": rtype,
                    "name": name,
                    "content": ip,
                    "ttl": ttl,
                    "proxied": proxied,
                },
                timeout=settings.HTTP_TIMEOUT,
            )
            payload = response.json() if response.content else {}
            if response.status_code == 200 and payload.get("success"):
                log.info("DDNS 更新成功 %s (%s) -> %s", name, rtype, ip)
                return DDNSResult(
                    STATUS_SYNCED,
                    f"{name} → {ip}",
                    changed=True,
                    ip=ip,
                    previous=current,
                    effective_ttl=eff_ttl,
                )
            if response.status_code == 404 and used_cached_id:
                # 缓存的 record_id 已失效，立即淘汰并重试
                with _cf_cache_lock:
                    _cf_record_cache.pop(rec_cache_key, None)
                continue
            last_error = f"HTTP {response.status_code}"
            log.warning("DDNS 第 %s 次更新失败: %s", attempt, last_error)
        except Exception as exc:  # noqa: BLE001
            last_error = str(exc)
            log.warning("DDNS 第 %s 次更新异常: %s", attempt, exc)
        if attempt < attempts:
            time.sleep(1)

    if "Zone ID" in last_error:
        return DDNSResult(STATUS_ERROR, last_error, ip=ip)
    if "记录" in last_error:
        return DDNSResult(STATUS_NO_RECORD_ID, last_error, ip=ip)
    return DDNSResult(STATUS_UPDATE_FAILED, last_error, ip=ip)


def test(config: dict[str, str], record_types: dict[str, str] | None = None) -> DDNSResult:
    """连通性自检：只读，不改记录。支持 Cloudflare 与阿里云 DNS。"""
    names = records(config)
    if not names:
        return DDNSResult(STATUS_ERROR, "记录名未配置")
    provider = (config.get("ddns_provider") or "cloudflare").strip().lower()
    if settings.DRY_RUN:
        return DDNSResult("✅ 连接正常", f"{len(names)} 条记录（DRY RUN，未真的访问 {provider}）")

    types_map = {k.lower(): normalize_record_type(v) for k, v in (record_types or {}).items()}
    auto_create = config.get("ddns_auto_create") == "1"

    if provider in ("aliyun", "alidns"):
        try:
            missing: list[str] = []
            for name in names:
                rtype = types_map.get(name.lower(), "A")
                found = _alidns_find(config, name, rtype)
                if not found and not auto_create:
                    missing.append(f"{name}({rtype})")
        except Exception as exc:  # noqa: BLE001
            return DDNSResult(STATUS_ERROR, str(exc)[:180])
        if missing:
            return DDNSResult(STATUS_NO_RECORD_ID, f"{'、'.join(missing)} 未找到解析记录")
        return DDNSResult(
            "✅ 连接正常",
            f"阿里云 DNS / {len(names)} 条记录就绪" + ("（允许自动创建）" if auto_create else ""),
        )

    try:
        headers = _headers(config)
        zones: list[str] = []
        missing = []
        for name in names:
            rtype = types_map.get(name.lower(), "A")
            zone_id = _resolve_zone_id(headers, config, name)
            zones.append(zone_id)
            if not _find_record(headers, zone_id, name, rtype) and not auto_create:
                missing.append(f"{name}({rtype})" if rtype != "A" else name)
    except Exception as exc:  # noqa: BLE001
        return DDNSResult(STATUS_ERROR, str(exc))

    if missing:
        return DDNSResult(STATUS_NO_RECORD_ID, f"{'、'.join(missing)} 未找到解析记录")
    detail = (
        f"Zone {zones[0][:8]}… / {names[0]} 已就绪"
        if len(names) == 1
        else f"{len(names)} 条记录均就绪"
    )
    return DDNSResult("✅ 连接正常", detail)
