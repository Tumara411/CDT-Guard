"""数据访问层：settings / servers / keepalives / shift groups / runs / events。"""

from __future__ import annotations

import datetime as dt
import json
import math
import threading
import time
from typing import Any

from . import aliyun, db, readiness, security

# 事件进度是「读-改-写」三段：对账线程与事件确认线程会同时追加同一条事件的进度，
# 无锁会丢更新。这把锁只保护进程内这两条后台线程的互斥（架构是单进程多线程）。
_event_lock = threading.Lock()
_cache_lock = threading.Lock()
_settings_cache_key: tuple[bytes, tuple[tuple[str, str], ...]] | None = None
_settings_cache_val: dict[str, str] | None = None
_mask_cache: dict[tuple[bytes, str], tuple[str, bool]] = {}

SENSITIVE_SETTINGS = {
    "admin_password",
    "ddns_cf_token",
    "ddns_cf_key",
    "ddns_ali_sk",
    "notify_tg_token",
    "notify_wh_headers",
    "notify_bark_key",
    "probe_password",
    "probe_cookie",
    "probe_headers",
    "fuse_token",
}


def is_hhmm(value: str) -> bool:
    """校验 HH:MM 时刻，支持 00:00–23:59。"""
    parts = value.split(":")
    if len(parts) != 2:
        return False
    try:
        hour, minute = int(parts[0]), int(parts[1])
    except ValueError:
        return False
    return 0 <= hour <= 23 and 0 <= minute <= 59


# --------------------------------------------------------------------------
# settings
# --------------------------------------------------------------------------

def get_settings() -> dict[str, str]:
    global _settings_cache_key, _settings_cache_val
    rows = db.query("SELECT key, value FROM settings ORDER BY key")
    mkey = security.master_key()
    raw_key = (mkey, tuple((str(row["key"]), str(row["value"])) for row in rows))
    with _cache_lock:
        if raw_key == _settings_cache_key and _settings_cache_val is not None:
            return dict(_settings_cache_val)
    data = {str(row["key"]): str(row["value"]) for row in rows}
    for key in SENSITIVE_SETTINGS:
        if data.get(key):
            try:
                data[key] = security.decrypt(data[key])
            except Exception:
                data[key] = ""
    with _cache_lock:
        _settings_cache_key = raw_key
        _settings_cache_val = dict(data)
    return data


def get_setting(key: str, fallback: str = "") -> str:
    row = db.query_one("SELECT value FROM settings WHERE key=?", (key,))
    if row is None:
        return fallback
    value = row["value"]
    if key in SENSITIVE_SETTINGS and value:
        try:
            return security.decrypt(value)
        except Exception:
            return fallback
    return value


def set_settings(values: dict[str, str]) -> None:
    conn = db.connect()
    conn.execute("BEGIN")
    try:
        for key, value in values.items():
            stored = security.encrypt(value) if key in SENSITIVE_SETTINGS else value
            conn.execute(
                "INSERT INTO settings(key, value) VALUES(?, ?) "
                "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                (key, stored),
            )
        conn.execute("COMMIT")
    except Exception:
        conn.execute("ROLLBACK")
        raise


def get_flag(key: str) -> bool:
    return db.query_one("SELECT 1 FROM flags WHERE key=?", (key,)) is not None


def set_flag(key: str) -> None:
    db.execute(
        "INSERT INTO flags(key, created_at) VALUES(?, ?) ON CONFLICT(key) DO NOTHING",
        (key, int(time.time())),
    )


def clear_flag(key: str) -> None:
    db.execute("DELETE FROM flags WHERE key=?", (key,))


def bump_flag(key: str) -> int:
    """把标记的计数 +1 并返回新值；标记不存在就从 1 开始（created_at 同时置为此刻）。

    只服务「同一条事件里累计了多少次」这类场景（目前是单机保活的重试次数）：
    机器躺一整天也只有一个事件，次数得有个地方存，不能靠数进度行 ——
    进度有上限、会被裁掉最旧的。
    """
    db.execute(
        "INSERT INTO flags(key, created_at, value) VALUES(?, ?, 1) "
        "ON CONFLICT(key) DO UPDATE SET value = value + 1",
        (key, int(time.time())),
    )
    row = db.query_one("SELECT value FROM flags WHERE key=?", (key,))
    return int(row["value"]) if row is not None else 1


def flag_age(key: str) -> float:
    """这个标记是多久以前设的（秒）；不存在返回 -1，表示「可以立刻执行」。"""
    row = db.query_one("SELECT created_at FROM flags WHERE key=?", (key,))
    if row is None:
        return -1.0
    return time.time() - float(row["created_at"])


def flag_value(key: str) -> int:
    """标记附带的值（巡检告警用它记「连续失败几次」）；不存在返回 0。"""
    row = db.query_one("SELECT value FROM flags WHERE key=?", (key,))
    return int(row["value"] or 0) if row is not None else 0


def clear_flags_like(prefix: str) -> None:
    """按前缀清一批标记（如 `dns_fail:a.example.com:` 的所有失败类型）。

    使用范围边界比较而非 LIKE：记录名里允许多种字符，`_` 与 `%` 在 LIKE 里是通配符，
    同时相比 substr() 可直接命中主键 B-Tree 索引。
    """
    if not prefix:
        return
    db.execute(
        "DELETE FROM flags WHERE key >= ? AND key < ?", (prefix, prefix + "\uffff")
    )


# --------------------------------------------------------------------------
# 会话注销黑名单
# --------------------------------------------------------------------------

def revoke_session(token_id: str, expires_at: int) -> None:
    """把一张票据拉黑到它自己过期为止。

    顺带清掉已过期条目：这张表只增不减会跟着时间越滚越大，而清理时机
    「正好有人注销」比定时任务简单得多。
    """
    if not token_id:
        return
    now = int(time.time())
    db.execute("DELETE FROM revoked_sessions WHERE expires_at <= ?", (now,))
    if int(expires_at) <= now:
        return  # 已经过期的票据不用记，它自己也进不来
    db.execute(
        "INSERT INTO revoked_sessions(token_id, expires_at) VALUES(?, ?) "
        "ON CONFLICT(token_id) DO UPDATE SET expires_at=excluded.expires_at",
        (token_id, int(expires_at)),
    )


def is_session_revoked(token_id: str) -> bool:
    if not token_id:
        return False
    row = db.query_one(
        "SELECT 1 FROM revoked_sessions WHERE token_id=? AND expires_at > ?",
        (token_id, int(time.time())),
    )
    return row is not None


# --------------------------------------------------------------------------
# 外部 API Token（Bearer Token：只读 / 管理）
# --------------------------------------------------------------------------

API_TOKEN_SCOPES = ("readonly", "admin")


def ensure_fuse_token() -> str:
    """获取或自动生成单把全局只读失联保险丝 Token（AES-GCM 加密存 settings）。"""
    import secrets as _secrets

    cur = get_setting("fuse_token", "").strip()
    if cur:
        return cur
    raw = "cdt_fuse_" + _secrets.token_urlsafe(28)
    set_settings({"fuse_token": raw})
    return raw


def rotate_fuse_token() -> str:
    """轮换全局只读失联保险丝 Token（旧 Token 立即失效）。"""
    import secrets as _secrets

    raw = "cdt_fuse_" + _secrets.token_urlsafe(28)
    set_settings({"fuse_token": raw})
    return raw


def verify_fuse_token(raw: str) -> bool:
    """校验只读保险丝 Bearer Token（兼容历史已签发的 readonly api_tokens 行）。"""
    import hmac as _hmac

    candidate = str(raw or "").strip()
    if not candidate:
        return False
    saved = get_setting("fuse_token", "").strip()
    if saved and _hmac.compare_digest(candidate, saved):
        return True
    # 兼容 v1.2.x 期间已部署到 ECS 的历史 readonly api_token，避免升级后失联
    legacy = lookup_api_token(candidate)
    return bool(legacy and str(legacy.get("scope") or "readonly") == "readonly")


def _token_hash(raw: str) -> str:
    import hashlib

    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def create_api_token(name: str, scope: str = "readonly") -> dict[str, Any]:
    """创建外部 API Token，明文仅此一次返回；库内只存 SHA-256 哈希。"""
    import secrets as _secrets

    clean_name = str(name or "").strip()[:48]
    if not clean_name:
        raise ValueError("Token 名称不能为空")
    clean_scope = str(scope or "readonly").strip().lower()
    if clean_scope not in API_TOKEN_SCOPES:
        raise ValueError("权限范围只能是 readonly 或 admin")
    raw = "cdt_" + _secrets.token_urlsafe(32)
    prefix = raw[:12] + "…"
    now = int(time.time())
    token_id = db.insert(
        "INSERT INTO api_tokens(name, token_hash, prefix, scope, created_at) VALUES(?,?,?,?,?)",
        (clean_name, _token_hash(raw), prefix, clean_scope, now),
    )
    return {
        "id": token_id,
        "name": clean_name,
        "prefix": prefix,
        "scope": clean_scope,
        "token": raw,
        "created_at": now,
        "last_used_at": 0,
    }


def list_api_tokens() -> list[dict[str, Any]]:
    rows = db.query(
        "SELECT id, name, prefix, scope, created_at, last_used_at FROM api_tokens ORDER BY id DESC"
    )
    return [dict(row) for row in rows]


def delete_api_token(token_id: int) -> bool:
    cur = db.execute("DELETE FROM api_tokens WHERE id=?", (int(token_id),))
    return cur.rowcount > 0


def lookup_api_token(raw: str) -> dict[str, Any] | None:
    if not raw or not raw.startswith("cdt_"):
        return None
    row = db.query_one(
        "SELECT id, name, prefix, scope, created_at, last_used_at FROM api_tokens WHERE token_hash=?",
        (_token_hash(raw),),
    )
    if row is None:
        return None
    item = dict(row)
    now = int(time.time())
    # 节流更新 last_used_at（每 60 秒最多写一次，避免高频轮询造成 SQLite 写放大）
    if now - int(item.get("last_used_at") or 0) >= 60:
        db.execute("UPDATE api_tokens SET last_used_at=? WHERE id=?", (now, int(item["id"])))
        item["last_used_at"] = now
    return item


# --------------------------------------------------------------------------
# servers
# --------------------------------------------------------------------------

SERVER_COLUMNS = (
    "id, label, access_key_id, access_key_secret, region_id, site, instance_id, "
    "quota_gb, threshold_gb, remark, traffic_used, instance_status, stop_mode, force_stop, stopped_mode, "
    "public_ip, public_ipv6, traffic_checked_at, status_checked_at, monthly_cost, balance_amount, "
    "billing_currency, billing_cycle, billing_updated_at, billing_error, created_at, sort_order, "
    "monitor_node_id, hold_until, hold_reason"
)

# 站点取值只有两个；其余一律归一到中国站，避免脏数据流到 endpoint 解析里
SITE_TYPES = ("china", "international")

# 实例设置里可选的停机模式：StopCharging = 节省停机（不计规格费），Stop = 普通停机。
# 老库 / 脏值一律按节省停机处理：这是加上这个选项之前全项目的固定行为，升级后不变。
STOP_MODES = ("StopCharging", "Stop")
DEFAULT_STOP_MODE = "StopCharging"


def normalize_stop_mode(value: Any) -> str:
    mode = str(value or "").strip()
    return mode if mode in STOP_MODES else DEFAULT_STOP_MODE


def normalize_site(value: Any) -> str:
    site = str(value or "").strip().lower()
    return site if site in SITE_TYPES else "china"


def _server_row(row: Any, decrypt_secret: bool = False) -> dict[str, Any]:
    item = dict(row)
    item["site"] = normalize_site(item.get("site"))
    item["stop_mode"] = normalize_stop_mode(item.get("stop_mode"))
    item["force_stop"] = bool(item.get("force_stop"))
    item["public_ipv6"] = str(item.get("public_ipv6") or "")
    item["monitor_node_id"] = int(item.get("monitor_node_id") or 0)
    item["hold_until"] = int(item.get("hold_until") or 0)
    item["hold_reason"] = str(item.get("hold_reason") or "")
    secret = item.pop("access_key_secret", "") or ""
    item["secret_configured"] = bool(secret)
    if decrypt_secret:
        # 调用阿里云时必须拿明文，否则签出来的是密文
        if not secret:
            item["access_key_secret"] = ""
        else:
            try:
                item["access_key_secret"] = security.decrypt(secret)
            except Exception as exc:
                raise ValueError(
                    f"{item.get('label') or '该服务器'} 的 AccessKey Secret 解密失败，"
                    "通常是 master.key 被替换或丢失，请重新填写一遍 Secret"
                ) from exc
    else:
        # master.key 丢了 / 换了，解密会抛错：这里不能把整个列表接口带崩
        if not secret:
            item["access_key_masked"] = ""
        else:
            mkey = security.master_key()
            ckey = (mkey, secret)
            with _cache_lock:
                cached_mask = _mask_cache.get(ckey)
            if cached_mask is not None:
                item["access_key_masked"], item["secret_configured"] = cached_mask
            else:
                try:
                    masked = security.mask(security.decrypt(secret))
                    ok = True
                except Exception:
                    masked = "⚠️ 解密失败"
                    ok = False
                with _cache_lock:
                    if len(_mask_cache) > 512:
                        _mask_cache.clear()
                    _mask_cache[ckey] = (masked, ok)
                item["access_key_masked"] = masked
                item["secret_configured"] = ok
    return item


def list_servers(decrypt_secret: bool = False) -> list[dict[str, Any]]:
    # 手动排序优先：sort_order 非 0 的按 sort_order 升序；其余（含 0 默认）按 id。
    # 用一个统一键排序：sort_order 为 0 时退回一个基于 id 的稳定值。
    rows = db.query(
        f"SELECT {SERVER_COLUMNS} FROM servers ORDER BY "
        "CASE WHEN sort_order=0 THEN id + 1000000 ELSE sort_order END, id"
    )
    return [_server_row(row, decrypt_secret) for row in rows]


def get_server(server_id: int, decrypt_secret: bool = False) -> dict[str, Any] | None:
    row = db.query_one(f"SELECT {SERVER_COLUMNS} FROM servers WHERE id=?", (server_id,))
    return _server_row(row, decrypt_secret) if row else None


def set_server_hold(server_id: int, expire_at: int, *, reason: str = "") -> None:
    """持久化实例的预停机临时锁到期时间戳与来源（供 app/guard.py 统一维护）。"""
    db.execute(
        "UPDATE servers SET hold_until=?, hold_reason=? WHERE id=?",
        (max(0, int(expire_at)), str(reason or ""), int(server_id)),
    )


def clear_server_hold(server_id: int) -> None:
    """解除实例的预停机临时锁。"""
    db.execute("UPDATE servers SET hold_until=0, hold_reason='' WHERE id=?", (int(server_id),))


def get_server_hold_until(server_id: int) -> int:
    """读取实例当前的临时锁到期时间戳（0 表示未锁定）。"""
    row = db.query_one("SELECT hold_until FROM servers WHERE id=?", (int(server_id),))
    if not row:
        return 0
    try:
        return int(row["hold_until"] or 0)
    except (TypeError, ValueError, KeyError):
        return 0


def get_server_hold_info(server_id: int) -> tuple[int, str]:
    """读取实例的临时锁到期时间戳与来源原因。"""
    row = db.query_one(
        "SELECT hold_until, hold_reason FROM servers WHERE id=?", (int(server_id),)
    )
    if not row:
        return 0, ""
    try:
        return int(row["hold_until"] or 0), str(row["hold_reason"] or "")
    except (TypeError, ValueError, KeyError):
        return 0, ""


def _default_threshold(quota: float) -> float:
    """新建实例的默认阈值：设置里的「新建实例默认阈值（% 配额）」，缺省 90%。

    以前这里写死 quota*0.94（200→188），和设置页显示的 90% 不是一回事：
    用户以为新实例按 90% 停机，实际是 94%。国内包只有 20 GB 时差 0.8 GB，
    而阈值一旦超过配额就会被拒，所以默认值必须和设置页同一个口径。
    """
    row = db.query_one("SELECT value FROM settings WHERE key='traffic_threshold_pct'")
    try:
        pct = float(row["value"]) if row else 90.0
    except (TypeError, ValueError):
        pct = 90.0
    if not 0 < pct <= 100:
        pct = 90.0
    return round(quota * pct / 100, 1)


def _gb_value(raw: Any, default: float, label: str) -> float:
    """把配额 / 阈值转成有限浮点数。

    float("inf") 能绕过 quota>0、threshold<=quota 两个判断直接落库，之后所有
    返回服务器的接口都会因为 JSON 不接受 Infinity 变成 400，整页打不开；
    nan 则触发 SQLite 的 NOT NULL 约束变成 500。所以这里先挡在写入之前。
    """
    if raw is None or raw == "":
        return default
    try:
        value = float(raw)
    except (TypeError, ValueError):
        raise ValueError(f"{label}必须是数字") from None
    if not math.isfinite(value):
        raise ValueError(f"{label}必须是有限数字")
    return value


def upsert_server(payload: dict[str, Any]) -> int:
    server_id = int(payload.get("id") or 0)
    label = str(payload.get("label") or "").strip()
    ak = str(payload.get("access_key_id") or "").strip()
    sk = str(payload.get("access_key_secret") or "").strip()
    region = str(payload.get("region_id") or "").strip()
    site = normalize_site(payload.get("site"))
    instance = str(payload.get("instance_id") or "").strip()
    # 编辑时先把原记录读出来：配额和阈值都只在真的传了的时候才改。老前端 / 只改
    # 别处的接口不带这两个字段，以前会被 `or 默认值` 静默重算（海外机 184 变 188、
    # 国内机被写成 20），现在一律沿用原值。
    existing = (
        db.query_one(
            "SELECT access_key_id, access_key_secret, site, instance_id, stop_mode, "
            "force_stop, region_id, quota_gb, threshold_gb, monitor_node_id FROM servers WHERE id=?",
            (server_id,),
        )
        if server_id
        else None
    )
    if server_id and existing is None:
        raise ValueError("服务器不存在")
    # 配额默认为地域所属流量包的额度（中国内地 20 GB、非中国内地 200 GB），但不再是
    # 死值：阿里以后调免费额度、或者账号单独谈过配额，用户自己改就行。
    default_quota = aliyun.pool_quota_gb(region)
    raw_quota = payload.get("quota_gb")
    if raw_quota is None and existing is not None:
        kept_quota = float(existing["quota_gb"] or 0)
        old_region = str(existing["region_id"] or "")
        # 用户手改过的配额一概保留；只有「还是老地域的默认值」时才跟着新地域走。
        # 否则老前端（或 curl）只改地域、不带配额，会把一台中国内地机器留在
        # 200 GB 配额上，阈值 180 也照样合法，流量保护等于失效。
        follows_default = kept_quota <= 0 or (
            region != old_region
            and abs(kept_quota - aliyun.pool_quota_gb(old_region)) < 1e-6
        )
        raw_quota = default_quota if follows_default else kept_quota
    quota = _gb_value(raw_quota, default_quota, "配额")
    if quota <= 0:
        raise ValueError("配额必须是大于 0 的数字")
    raw_threshold = payload.get("threshold_gb")
    if raw_threshold is None and existing is not None:
        kept = float(existing["threshold_gb"] or 0)
        raw_threshold = kept if 0 < kept <= quota else None
    threshold = _gb_value(raw_threshold, _default_threshold(quota), "阈值")
    remark = str(payload.get("remark") or "").strip()
    stop_mode_raw = payload.get("stop_mode")
    # 没传（老前端 / 只改别处的接口）就保持原值；新建时落到默认的节省停机
    stop_mode = (
        normalize_stop_mode(stop_mode_raw) if stop_mode_raw is not None else ""
    )
    force_stop_raw = payload.get("force_stop")
    force_stop = (
        (1 if bool(force_stop_raw) else 0)
        if force_stop_raw is not None
        else (int(existing["force_stop"] or 0) if existing is not None else 0)
    )
    mon_raw = payload.get("monitor_node_id")
    if mon_raw is not None and str(mon_raw).strip() != "":
        try:
            monitor_node_id = max(-1, int(mon_raw))
        except (TypeError, ValueError) as exc:
            raise ValueError("Monitor 节点 ID 必须是整数") from exc
    else:
        monitor_node_id = int(existing["monitor_node_id"] or 0) if existing is not None else 0

    if not region:
        raise ValueError("地域不能为空")
    if threshold <= 0 or threshold > quota:
        raise ValueError(f"阈值必须大于 0 且不超过配额 {quota:g} GB")

    if server_id:
        if not ak:
            ak = existing["access_key_id"]
        if payload.get("site") is None:
            # 老前端不传这个字段时保持原值，别把已有配置默默重置成中国站
            site = normalize_site(existing["site"])
        if stop_mode_raw is None:
            # 同理：只调用其它字段的接口不能把停机模式重置回默认
            stop_mode = normalize_stop_mode(existing["stop_mode"])
        encrypted = security.encrypt(sk) if sk else existing["access_key_secret"]
        # 换了账号 / 实例 / 站点，旧账单就不是这台机器的了，必须清掉重查
        billing_changed = (
            ak != existing["access_key_id"]
            or instance != (existing["instance_id"] or "")
            or site != normalize_site(existing["site"])
        )
        reset_billing = (
            ", monthly_cost=NULL, balance_amount=NULL, billing_currency='', "
            "billing_cycle='', billing_updated_at=0, billing_error=''"
            if billing_changed
            else ""
        )
        db.execute(
            "UPDATE servers SET label=?, access_key_id=?, access_key_secret=?, region_id=?, "
            "site=?, instance_id=?, quota_gb=?, threshold_gb=?, remark=?, stop_mode=?, "
            "force_stop=?, monitor_node_id=?"
            + reset_billing
            + " WHERE id=?",
            (
                label or ak[-6:],
                ak,
                encrypted,
                region,
                site,
                instance,
                quota,
                threshold,
                remark,
                stop_mode,
                force_stop,
                monitor_node_id,
                server_id,
            ),
        )
        if billing_changed or monitor_node_id != int(existing["monitor_node_id"] or 0):
            delete_probe_calibration(server_id)
        return server_id

    if not ak:
        raise ValueError("AccessKey ID 不能为空")
    if not sk:
        raise ValueError("新建服务器必须填写 AccessKey Secret")
    new_id = db.insert(
        "INSERT INTO servers(label, access_key_id, access_key_secret, region_id, site, instance_id, "
        "quota_gb, threshold_gb, remark, stop_mode, force_stop, monitor_node_id, created_at) "
        "VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)",
        (
            label or ak[-6:],
            ak,
            security.encrypt(sk),
            region,
            site,
            instance,
            quota,
            threshold,
            remark,
            stop_mode or DEFAULT_STOP_MODE,
            force_stop,
            monitor_node_id,
            int(time.time()),
        ),
    )
    delete_probe_calibration(new_id)
    return new_id


def reorder_servers(ordered_ids: list[int]) -> None:
    """按给定顺序持久化服务器排序：sort_order 从 1 开始递增。

    传进来的 ordered_ids 必须是「完整的有序 id 列表」，未列出的服务器
    sort_order 会被清零、回退到按 id 的自然顺序排在后面。
    """
    if not ordered_ids:
        return
    conn = db.connect()
    conn.execute("BEGIN")
    try:
        # 先把全部清零，避免「拖到前面后，原位置残留旧序号」
        conn.execute("UPDATE servers SET sort_order=0")
        for index, server_id in enumerate(ordered_ids, start=1):
            conn.execute(
                "UPDATE servers SET sort_order=? WHERE id=?",
                (index, int(server_id)),
            )
        conn.execute("COMMIT")
    except Exception:
        conn.execute("ROLLBACK")
        raise


def delete_server(server_id: int) -> None:
    used = db.query_one("SELECT 1 FROM shift_members WHERE server_id=?", (server_id,))
    if used is not None:
        raise ValueError("该服务器仍在某个换班组里，请先移出")
    bal_used = db.query_one("SELECT 1 FROM balance_members WHERE server_id=?", (server_id,))
    if bal_used is not None:
        raise ValueError("该服务器仍在某个流量均衡组里，请先移出")
    # 多步删除包进一个事务：中途任何一条失败都整体回滚，别留半截状态。
    conn = db.connect()
    conn.execute("BEGIN")
    try:
        conn.execute("DELETE FROM servers WHERE id=?", (server_id,))
        conn.execute("DELETE FROM keepalives WHERE server_id=?", (server_id,))
        conn.execute("DELETE FROM traffic_samples WHERE server_id=?", (server_id,))
        conn.execute("DELETE FROM probe_calibrations WHERE server_id=?", (server_id,))
        # 这台机器专属的一次性标记一并清掉。SQLite 的 AUTOINCREMENT 不复用 id，
        # 留着不会被新机器撞上，但也没人再去清 —— 只能等 90 天的兜底清理，白占表。
        conn.execute(
            "DELETE FROM flags WHERE key IN (?,?,?,?,?,?,?)",
            (
                f"read_err:{server_id}",
                f"keepalive_err:{server_id}",
                f"keepalive_fail:{server_id}",
                f"keepalive_tries:{server_id}",
                # 休止时段标记：机器删了还留着，重新加一台同 id 永远进不了运行窗口
                f"keepalive_rest:{server_id}",
                f"keepalive_rest_fail:{server_id}",
                # 1.2.36 及以前用过的等待标记，已不再写入，顺手把残留扫掉
                f"keepalive_wait:{server_id}",
            ),
        )
        # 目标没了，DNS 绑定必须一并松掉，否则记录还挂在已经不存在的机器上
        conn.execute(
            "UPDATE dns_records SET target_kind='', target_id=0, last_ip='', "
            "last_status='', last_at=0, updated_at=? "
            "WHERE target_kind='server' AND target_id=?",
            (int(time.time()), server_id),
        )
        conn.execute("COMMIT")
    except Exception:
        conn.execute("ROLLBACK")
        raise


def update_server_site(server_id: int, site: str) -> None:
    """只改站点。费用接口自己探出来后调用，不动其它字段。"""
    db.execute("UPDATE servers SET site=? WHERE id=?", (normalize_site(site), server_id))


def update_server_billing(    server_id: int,
    *,
    monthly_cost: float | None = None,
    balance: float | None = None,
    currency: str = "",
    cycle: str = "",
    error: str = "",
    touch: bool = True,
) -> None:
    """写入费用快照。

    `monthly_cost` / `balance` 传 None 表示「这次没查到，保留旧值」，
    区别于「查到了但为 0」—— 后者要正常落 0，不能当成没有。
    """
    sets: list[str] = []
    params: list[Any] = []
    if monthly_cost is not None:
        sets.append("monthly_cost=?")
        params.append(float(monthly_cost))
    if balance is not None:
        sets.append("balance_amount=?")
        params.append(float(balance))
    if currency:
        sets.append("billing_currency=?")
        params.append(str(currency))
    if cycle:
        sets.append("billing_cycle=?")
        params.append(str(cycle))
    sets.append("billing_error=?")
    params.append(str(error or ""))
    if touch:
        sets.append("billing_updated_at=?")
        params.append(int(time.time()))
    params.append(server_id)
    db.execute(f"UPDATE servers SET {', '.join(sets)} WHERE id=?", params)


def update_server_runtime(
    server_id: int,
    *,
    traffic: float | None = None,
    status: str | None = None,
    stopped_mode: str | None = None,
    public_ip: str | None = None,
    public_ipv6: str | None = None,
    region_id: str | None = None,
) -> None:
    now = int(time.time())
    sets: list[str] = []
    params: list[Any] = []
    if traffic is not None:
        sets.extend(["traffic_used=?", "traffic_checked_at=?"])
        params.extend([traffic, now])
    if status is not None:
        sets.extend(["instance_status=?", "stopped_mode=?", "status_checked_at=?"])
        params.extend([status, stopped_mode or "", now])
        is_stopped = status.startswith("Stop") or "Releas" in status
        if public_ip:
            sets.append("public_ip=?")
            params.append(public_ip)
        elif is_stopped:
            # 停机/释放后公网 IP 确实没了，清掉才对；运行中/启动中瞬时缺字段则保留旧读数
            sets.extend(["public_ip=''", "public_ipv6=''"])
        if public_ipv6 and not is_stopped:
            sets.append("public_ipv6=?")
            params.append(public_ipv6)
    if sets:
        params.append(server_id)
        db.execute(f"UPDATE servers SET {', '.join(sets)} WHERE id=?", params)
    if region_id:
        # 从 ECS DescribeInstances 返回值动态回填真实地域，避免手工填错/漏填。
        # 配额只在「还是老地域的默认额度」或缺失时才跟着新地域走：用户按账号实际
        # 额度手改过的值不能被巡检覆盖，否则每次回填都还原一次。
        # 阈值超过配额（含改小配额的情况）时按百分比重算，合法值保留。
        row = db.query_one(
            "SELECT region_id, quota_gb, threshold_gb FROM servers WHERE id=?", (server_id,)
        )
        if row is not None and str(row["region_id"] or "") != region_id:
            old_region = str(row["region_id"] or "")
            quota = float(row["quota_gb"] or 0)
            if quota <= 0 or abs(quota - aliyun.pool_quota_gb(old_region)) < 1e-6:
                quota = aliyun.pool_quota_gb(region_id)
            threshold = float(row["threshold_gb"] or 0)
            if threshold <= 0 or threshold > quota:
                threshold = _default_threshold(quota)
            db.execute(
                "UPDATE servers SET region_id=?, quota_gb=?, threshold_gb=? WHERE id=?",
                (region_id, quota, threshold, server_id),
            )


def add_sample(
    server_id: int,
    used: float,
    status: str,
    *,
    est_used: float | None = None,
    now_ts: int | None = None,
) -> None:
    now = int(now_ts if now_ts is not None else time.time())
    used_f = float(used)
    est_val = round(max(used_f, float(est_used)), 3) if est_used is not None else None
    with db.transaction() as conn:
        # 同一秒并发写入去重：guard 与 probe 线程可能在同 1 秒各自采样，原地合并避免同 ts 乱序双行
        same_ts = conn.execute(
            "SELECT id, used, est_used, status FROM traffic_samples WHERE server_id=? AND ts=? ORDER BY id DESC LIMIT 1",
            (server_id, now),
        ).fetchone()
        if same_ts is not None:
            existing_used = float(same_ts["used"] or 0.0)
            same_cycle = used_f >= existing_used - 1.0 or used_f > existing_used * 0.5
            merged_used = max(existing_used, used_f) if same_cycle else used_f
            if est_val is not None:
                merged_est: float | None = round(max(merged_used, est_val), 3)
            elif same_cycle and same_ts["est_used"] is not None:
                merged_est = round(max(merged_used, float(same_ts["est_used"])), 3)
            else:
                merged_est = None
            merged_status = status or str(same_ts["status"] or "")
            conn.execute(
                "UPDATE traffic_samples SET used=?, est_used=?, status=? WHERE id=?",
                (merged_used, merged_est, merged_status, int(same_ts["id"])),
            )
            return

        last = conn.execute(
            "SELECT used, est_used, ts FROM traffic_samples WHERE server_id=? ORDER BY ts DESC, id DESC LIMIT 1",
            (server_id,),
        ).fetchone()
        if last is not None and now - int(last["ts"]) < 600:
            last_used = float(last["used"] or 0.0)
            # 短窗口内陈旧快照并发回写导致微小倒挂时钳平为高水位；真实跨月清零（跌去 >= 1 GB 或剩不足一半）放行
            if (
                now > int(last["ts"])
                and used_f < last_used
                and used_f > last_used * 0.5
                and (last_used - used_f) < 1.0
            ):
                used_f = last_used
                if est_val is not None:
                    est_val = round(max(used_f, est_val), 3)
            used_changed = abs(last_used - used_f) >= 0.001
            if not used_changed:
                if est_val is None:
                    return
                prev_est = float(last["est_used"]) if last["est_used"] is not None else None
                base_ref = prev_est if prev_est is not None else last_used
                est_diff = abs(base_ref - est_val)
                # 阿里云出账滞后期间探针估算持续爬升：至少间隔 120s 或单次增量 >= 0.25 GB 才补记，避免高频写盘
                if prev_est is not None and est_diff < 0.05:
                    return
                if prev_est is None and est_diff < 0.05:
                    return
                if now - int(last["ts"]) < 120 and est_diff < 0.25:
                    return
        conn.execute(
            "INSERT INTO traffic_samples(server_id, ts, used, est_used, status) VALUES(?,?,?,?,?)",
            (server_id, now, used_f, est_val, status),
        )


def last_sample_ts(server_id: int) -> int:
    """这台机器最近一次流量采样的时间戳；从没采过返回 0。

    用来区分「本月还没见过读数」（月初归零）和「本月读过又突然变空」（接口抖动）：
    同月内累计流量只会涨，空读数只能是丢了数据。
    """
    row = db.query_one(
        "SELECT MAX(ts) AS ts FROM traffic_samples WHERE server_id=?", (server_id,)
    )
    if row is None or row["ts"] is None:
        return 0
    return int(row["ts"])


def list_samples(server_id: int, hours: int = 72) -> list[dict[str, Any]]:
    since = int(time.time()) - hours * 3600
    rows = db.query(
        "SELECT ts, used, est_used, status FROM traffic_samples WHERE server_id=? AND ts>=? ORDER BY ts ASC, id ASC",
        (server_id, since),
    )
    return [dict(row) for row in rows]


def latest_samples(server_id: int) -> dict[str, Any] | None:
    row = db.query_one(
        "SELECT used, ts FROM traffic_samples WHERE server_id=? ORDER BY ts DESC, id DESC LIMIT 1",
        (server_id,),
    )
    return dict(row) if row else None


# --------------------------------------------------------------------------
# Monitor 探针长滞后校准持久化（Layer 0 存储原语，供 app/probe.py 使用）
# --------------------------------------------------------------------------

def get_probe_calibration(server_id: int) -> dict[str, Any] | None:
    row = db.query_one(
        "SELECT server_id, node_id, month_key, bias_gb, last_cdt_gb, last_cdt_change_ts, "
        "last_tx_gb, last_tx_active_ts, watermark_gb, calibrated_at, calibration_kind, "
        "ring_json, updated_at FROM probe_calibrations WHERE server_id=?",
        (int(server_id),),
    )
    return dict(row) if row is not None else None


def upsert_probe_calibration(server_id: int, data: dict[str, Any]) -> None:
    db.execute(
        "INSERT INTO probe_calibrations("
        "server_id, node_id, month_key, bias_gb, last_cdt_gb, last_cdt_change_ts, "
        "last_tx_gb, last_tx_active_ts, watermark_gb, calibrated_at, calibration_kind, "
        "ring_json, updated_at"
        ") VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?) "
        "ON CONFLICT(server_id) DO UPDATE SET "
        "node_id=excluded.node_id, month_key=excluded.month_key, bias_gb=excluded.bias_gb, "
        "last_cdt_gb=excluded.last_cdt_gb, last_cdt_change_ts=excluded.last_cdt_change_ts, "
        "last_tx_gb=excluded.last_tx_gb, last_tx_active_ts=excluded.last_tx_active_ts, "
        "watermark_gb=excluded.watermark_gb, calibrated_at=excluded.calibrated_at, "
        "calibration_kind=excluded.calibration_kind, ring_json=excluded.ring_json, "
        "updated_at=excluded.updated_at",
        (
            int(server_id),
            int(data.get("node_id") or 0),
            str(data.get("month_key") or ""),
            float(data.get("bias_gb") or 0.0),
            float(data.get("last_cdt_gb") or 0.0),
            int(data.get("last_cdt_change_ts") or 0),
            float(data.get("last_tx_gb") or 0.0),
            int(data.get("last_tx_active_ts") or 0),
            float(data.get("watermark_gb") or 0.0),
            int(data.get("calibrated_at") or 0),
            str(data.get("calibration_kind") or ""),
            str(data.get("ring_json") or "[]"),
            int(data.get("updated_at") or int(time.time())),
        ),
    )


def delete_probe_calibration(server_id: int) -> None:
    db.execute("DELETE FROM probe_calibrations WHERE server_id=?", (int(server_id),))


def clear_probe_calibrations() -> None:
    db.execute("DELETE FROM probe_calibrations")


def traffic_trend(
    servers: list[dict[str, Any]],
    hours: int = 24,
    points: int = 24,
    now_ts: int | None = None,
) -> dict[str, Any]:
    """按时间桶聚合过去 N 小时的真实 CDT 流量走势（同账号同流量池自动去重）。

    借鉴 monitor-probe 的服务端分桶抽样思想：把明细压缩成固定 points 个桶下发，
    前端 Hero 曲线直接画真实消耗走势，同时给出 24h 新增流量与估算速率（GB/h）。
    样本不足 2 个时间点时返回空 points，前端自动回退为各实例用量分布曲线。
    """
    if not servers:
        return {"hours": hours, "points": [], "delta_gb": 0.0, "burn_rate_gbh": 0.0, "threshold_pct": 90.0}

    now = int(now_ts if now_ts is not None else time.time())
    span_secs = max(3600, int(hours) * 3600)
    buckets = max(6, min(int(points), 48))
    since = now - span_secs

    def _pool_key(srv: dict[str, Any]) -> tuple[str, float, float]:
        reg = str(srv.get("region_id") or "").strip()
        is_cn = reg.startswith("cn-") and not reg.startswith("cn-hongkong")
        pool = "china" if is_cn else "international"
        ak = str(srv.get("access_key_id") or srv.get("access_key_masked") or f"srv-{srv['id']}")
        quota = float(srv.get("quota_gb") or (20.0 if is_cn else 200.0))
        thr = float(srv.get("threshold_gb") or quota * 0.9)
        return f"{ak}:{pool}", quota, thr

    server_pool: dict[int, str] = {}
    pool_meta: dict[str, list[float]] = {}
    for srv in servers:
        sid = int(srv["id"])
        pkey, quota, thr = _pool_key(srv)
        server_pool[sid] = pkey
        if pkey not in pool_meta:
            pool_meta[pkey] = [quota, thr]
        else:
            pool_meta[pkey][0] = max(pool_meta[pkey][0], quota)
            pool_meta[pkey][1] = min(pool_meta[pkey][1], thr)

    total_quota = sum(v[0] for v in pool_meta.values())
    total_thr = sum(v[1] for v in pool_meta.values())
    threshold_pct = round((total_thr / total_quota) * 100, 1) if total_quota > 0 else 90.0

    # 取窗口内所有采样 + 窗口前每个实例的最后一条基线采样（用于起始桶前向填充）
    rows = db.query(
        "SELECT server_id, ts, used FROM traffic_samples WHERE ts >= ? ORDER BY ts ASC, id ASC",
        (since,),
    )
    if len(rows) < 2:
        return {
            "hours": hours,
            "points": [],
            "delta_gb": 0.0,
            "burn_rate_gbh": 0.0,
            "threshold_pct": threshold_pct,
        }

    # 仅保留当前仍存在的实例采样
    filtered = [r for r in rows if int(r["server_id"]) in server_pool]
    distinct_ts = {int(r["ts"]) for r in filtered}
    if len(distinct_ts) < 2:
        return {
            "hours": hours,
            "points": [],
            "delta_gb": 0.0,
            "burn_rate_gbh": 0.0,
            "threshold_pct": threshold_pct,
        }

    seed_rows = db.query(
        """
        SELECT s.server_id, s.used
        FROM traffic_samples s
        INNER JOIN (
            SELECT server_id, MAX(ts) AS max_ts
            FROM traffic_samples
            WHERE ts < ?
            GROUP BY server_id
        ) latest ON s.server_id = latest.server_id AND s.ts = latest.max_ts
        """,
        (since,),
    )
    pool_state: dict[str, float] = {}
    for r in seed_rows:
        pkey = server_pool.get(int(r["server_id"]))
        if pkey:
            pool_state[pkey] = max(pool_state.get(pkey, 0.0), float(r["used"] or 0.0))

    # 窗口起点若无历史前序采样，则从最早一条样本时间起步，避免前半段拉成假平线
    first_ts = int(filtered[0]["ts"])
    start_ts = since if pool_state else first_ts
    effective_span = max(60, now - start_ts)
    step = effective_span / (buckets - 1)

    idx = 0
    n_rows = len(filtered)
    series: list[dict[str, Any]] = []
    for b in range(buckets):
        edge = int(start_ts + b * step) if b < buckets - 1 else now
        while idx < n_rows and int(filtered[idx]["ts"]) <= edge:
            r = filtered[idx]
            pkey = server_pool[int(r["server_id"])]
            pool_state[pkey] = float(r["used"] or 0.0)
            idx += 1
        used_sum = round(sum(pool_state.values()), 2)
        pct = round(min(100.0, (used_sum / total_quota) * 100.0), 1) if total_quota > 0 else 0.0
        series.append({"ts": edge, "used_gb": used_sum, "pct": pct})

    first_used = series[0]["used_gb"]
    last_used = series[-1]["used_gb"]
    delta_gb = round(max(0.0, last_used - first_used), 2)
    elapsed_hours = max(effective_span / 3600.0, 1.0 / 60.0)
    burn_rate = round(delta_gb / elapsed_hours, 2) if delta_gb > 0 else 0.0

    return {
        "hours": hours,
        "points": series,
        "delta_gb": delta_gb,
        "burn_rate_gbh": burn_rate,
        "threshold_pct": threshold_pct,
    }


def server_traffic_history(
    server: dict[str, Any],
    hours: int = 168,
    points: int | None = None,
    tz_offset_seconds: int = 8 * 3600,
    now_ts: int | None = None,
    range_key: str = "",
    retain_days: int = 90,
) -> dict[str, Any]:
    """聚合单台实例的历史流量曲线、双口径消耗速率、月底预测与阈值触达 ETA。

    支持 5 个分析窗口（range_key）：
      - 24h   ：近 24 小时（捕捉突发跑量 / 异常泄漏，下表展示 2 小时时段分布）
      - 7d    ：近 7 天（周级作息与高频轮班，下表展示近 7 日每日新增）
      - month ：本月自然月账期（1 日 00:00 至今，对齐阿里云 CDT 清零周期，核心默认视图）
      - 30d   ：近 30 天（覆盖双日/周/半月/月轮班完整周期）
      - 90d   ：近 90 天（覆盖近 3 个完整账期，下表展示按月总消耗对比）

    科学口径：
      - 自动处理月初 CDT 归零与窗口起点线性插值；
      - 同时计算「自然日均速率（计入换班停机，用于日历 ETA 与月底预测）」和
        「在线实际速率（仅计 Running 时段，用于衡量真实带宽负载）」与在线占比。
    """
    import calendar as _calendar

    server_id = int(server["id"])
    now = int(now_ts if now_ts is not None else time.time())
    tz = dt.timezone(dt.timedelta(seconds=tz_offset_seconds))
    now_dt = dt.datetime.fromtimestamp(now, tz=tz)

    # 计算当前自然月账期边界（阿里云 CDT 按自然月 1 日 00:00 重置）
    month_start_dt = dt.datetime(now_dt.year, now_dt.month, 1, 0, 0, 0, tzinfo=tz)
    days_in_month = _calendar.monthrange(now_dt.year, now_dt.month)[1]
    next_month_dt = month_start_dt + dt.timedelta(days=days_in_month)
    month_start_ts = int(month_start_dt.timestamp())
    next_reset_ts = int(next_month_dt.timestamp())
    month_total_secs = max(3600, next_reset_ts - month_start_ts)
    month_elapsed_pct = round(min(100.0, max(0.0, (now - month_start_ts) / month_total_secs * 100.0)), 1)
    days_left_in_month = round(max(0.0, (next_reset_ts - now) / 86400.0), 1)

    rkey = (range_key or "").strip().lower()
    if rkey == "24h":
        span_hours = 24
        since = now - 24 * 3600
        default_buckets = 24
    elif rkey == "7d":
        span_hours = 168
        since = now - 168 * 3600
        default_buckets = 42
    elif rkey == "month":
        since = month_start_ts
        span_hours = max(1, int(math.ceil((now - since) / 3600.0)))
        default_buckets = min(45, max(16, int((now - since) / 86400.0) * 2))
    elif rkey == "30d":
        span_hours = 720
        since = now - 720 * 3600
        default_buckets = 45
    elif rkey == "90d":
        span_hours = 2160
        since = now - 2160 * 3600
        default_buckets = 45
    else:
        span_hours = max(1, min(int(hours), 2160))
        since = now - span_hours * 3600
        if span_hours <= 24:
            rkey = "24h"
            default_buckets = 24
        elif span_hours <= 168:
            rkey = "7d"
            default_buckets = 42
        elif span_hours <= 744:
            rkey = "30d"
            default_buckets = 45
        else:
            rkey = "90d"
            default_buckets = 45

    buckets = max(6, min(int(points if points is not None else default_buckets), 60))

    quota_gb = float(server.get("quota_gb") or 200.0)
    threshold_gb = float(server.get("threshold_gb") or quota_gb * 0.9)
    current_gb = float(server.get("traffic_used")) if server.get("traffic_used") is not None else 0.0
    threshold_used_pct = round(min(999.0, (current_gb / threshold_gb) * 100.0), 1) if threshold_gb > 0 else 0.0

    rows = db.query(
        "SELECT ts, used, est_used, status FROM traffic_samples WHERE server_id=? AND ts>=? ORDER BY ts ASC, id ASC",
        (server_id, since),
    )
    items = [dict(r) for r in rows]

    seed = db.query_one(
        "SELECT ts, used, est_used, status FROM traffic_samples WHERE server_id=? AND ts<? ORDER BY ts DESC, id DESC LIMIT 1",
        (server_id, since),
    )

    def _day_key(ts_val: int) -> str:
        return dt.datetime.fromtimestamp(ts_val, tz=tz).strftime("%Y-%m-%d")

    def _month_key(ts_val: int) -> str:
        return dt.datetime.fromtimestamp(ts_val, tz=tz).strftime("%Y-%m")

    def _is_billing_reset(prev_u: float, cur_u: float, prev_ts_val: int, cur_ts_val: int) -> bool:
        """区分真实跨月/账期清零与同秒并发/陈旧快照导致的微小数值回退。"""
        if cur_u >= prev_u:
            return False
        drop = prev_u - cur_u
        if drop >= 1.0 and cur_u <= prev_u * 0.5:
            return True
        if _month_key(cur_ts_val) != _month_key(prev_ts_val):
            if cur_u <= prev_u * 0.5:
                return True
            if drop >= 1.0 and (cur_ts_val - prev_ts_val) >= 3600:
                return True
            return False
        if dt.datetime.fromtimestamp(cur_ts_val, tz=tz).day == 1 and drop >= 0.1 and cur_u <= prev_u * 0.5:
            return True
        return False

    def _empty_result() -> dict[str, Any]:
        remaining = round(max(0.0, threshold_gb - current_gb), 2)
        reached = server.get("traffic_used") is not None and current_gb >= threshold_gb
        return {
            "server_id": server_id,
            "range": rkey,
            "hours": span_hours,
            "retain_days": retain_days,
            "sample_count": len(items),
            "current_gb": round(current_gb, 2),
            "quota_gb": round(quota_gb, 2),
            "threshold_gb": round(threshold_gb, 2),
            "threshold_used_pct": threshold_used_pct,
            "remaining_gb": remaining,
            "delta_gb": 0.0,
            "burn_rate_gbh": 0.0,
            "burn_rate_day": 0.0,
            "active_hours": 0.0,
            "duty_ratio_pct": 0.0,
            "active_rate_gbh": 0.0,
            "active_rate_day": 0.0,
            "month_start_ts": month_start_ts,
            "next_reset_ts": next_reset_ts,
            "month_elapsed_pct": month_elapsed_pct,
            "days_left_in_month": days_left_in_month,
            "projected_month_end_gb": round(current_gb, 1),
            "verdict": "reached" if reached else "insufficient",
            "eta_hours": 0.0 if reached else None,
            "eta_ts": now if reached else None,
            "eta_state": "reached" if reached else "insufficient",
            "has_probe_series": False,
            "max_lag_gap_gb": 0.0,
            "points": [],
            "daily": [],
            "breakdown": {"mode": "daily", "unit": "GB", "avg_gb": 0.0, "peak": None, "items": []},
        }

    if len(items) < 2 and seed is None:
        return _empty_result()
    if not items:
        return _empty_result()

    # 窗口起点边界线性插值（跳过超过 48 小时断档的陈旧基线，且跨自然月清零时归零起步）
    first_ts = int(items[0]["ts"])
    if seed is not None and (first_ts - int(seed["ts"])) > 48 * 3600:
        seed = None

    prev_status = str(seed["status"] or "") if seed is not None else str(items[0]["status"] or "")
    prev_est: float | None = None
    if seed is not None:
        t0, u0 = int(seed["ts"]), float(seed["used"] or 0.0)
        u1 = float(items[0]["used"] or 0.0)
        if first_ts >= since and first_ts > t0 and u1 >= u0:
            frac = max(0.0, min(1.0, (since - t0) / (first_ts - t0)))
            prev_used = u0 + (u1 - u0) * frac
            if seed["est_used"] is not None:
                e0 = max(u0, float(seed["est_used"]))
                e1 = max(u1, float(items[0]["est_used"])) if items[0]["est_used"] is not None else e0
                prev_est = max(prev_used, e0 + (e1 - e0) * frac) if e1 >= e0 else max(prev_used, e0)
        elif rkey == "month" and _is_billing_reset(u0, u1, t0, first_ts):
            # 本月账期视角：1 日 00:00 阿里云 CDT 清零，起点按 0 GB 计，避免把上月累计值画在月初
            prev_used = 0.0
            prev_est = None
        else:
            prev_used = u0
            if seed["est_used"] is not None:
                prev_est = max(prev_used, float(seed["est_used"]))
        start_ts = since
    else:
        prev_used = float(items[0]["used"] or 0.0)
        if items[0]["est_used"] is not None:
            prev_est = max(prev_used, float(items[0]["est_used"]))
        start_ts = first_ts

    last_sample_t = int(items[-1]["ts"])
    if last_sample_t <= start_ts and len(items) < 2:
        return _empty_result()

    sample_events: list[tuple[int, float, float | None, float, str, bool]] = []
    daily_delta: dict[str, float] = {}
    daily_peak: dict[str, float] = {}
    monthly_delta: dict[str, float] = {}
    hourly2_delta: dict[int, float] = {}
    total_delta = 0.0
    active_secs = 0.0
    baseline_used = prev_used
    baseline_est = prev_est
    prev_t = start_ts
    prev_sample_t = int(seed["ts"]) if seed is not None else first_ts
    prev_st_iter = prev_status

    for idx_i, row in enumerate(items):
        ts_val = int(row["ts"])
        used_val = float(row["used"] or 0.0)
        est_raw = row.get("est_used")
        st_val = str(row["status"] or "")
        is_reset = False
        if idx_i == 0 and seed is None:
            seg = 0.0
            eff_used = used_val
        elif used_val >= prev_used:
            seg = used_val - prev_used
            eff_used = used_val
        elif _is_billing_reset(prev_used, used_val, prev_sample_t, ts_val):
            # 跨月清零：新月从 0 涨到 used_val
            seg = used_val
            eff_used = used_val
            is_reset = True
        else:
            # 同账期内偶发微小回退（如历史同秒并发乱序或陈旧快照）：忽略倒挂避免误算清零
            seg = 0.0
            eff_used = prev_used

        est_val = max(eff_used, float(est_raw)) if est_raw is not None else None

        dt_sec = max(0, ts_val - prev_t)
        if prev_st_iter == "Running" or (not prev_st_iter and st_val == "Running"):
            active_secs += dt_sec

        total_delta += seg
        dkey = _day_key(ts_val)
        daily_delta[dkey] = daily_delta.get(dkey, 0.0) + seg
        daily_peak[dkey] = max(daily_peak.get(dkey, 0.0), eff_used)
        mkey = _month_key(ts_val)
        monthly_delta[mkey] = monthly_delta.get(mkey, 0.0) + seg

        if rkey == "24h":
            h2 = (dt.datetime.fromtimestamp(ts_val, tz=tz).hour // 2) * 2
            hourly2_delta[h2] = hourly2_delta.get(h2, 0.0) + seg

        sample_events.append((ts_val, eff_used, est_val, seg, st_val, is_reset))
        prev_used = eff_used
        prev_t = ts_val
        prev_sample_t = ts_val
        if st_val:
            prev_st_iter = st_val

    # 补齐末尾采样点到 now 之间的在线时长估算
    if now > prev_t and str(server.get("instance_status") or prev_st_iter) == "Running":
        active_secs += min(now - prev_t, 3600)

    effective_span = max(60, now - start_ts)
    step = effective_span / (buckets - 1)

    cur_used = baseline_used
    cur_est = baseline_est
    cur_status = prev_status
    ev_idx = 0
    n_ev = len(sample_events)
    series: list[dict[str, Any]] = []

    for b in range(buckets):
        edge = int(start_ts + b * step) if b < buckets - 1 else now
        bucket_delta = 0.0
        while ev_idx < n_ev and sample_events[ev_idx][0] <= edge:
            _, u_val, e_val, seg_val, st_val, ev_reset = sample_events[ev_idx]
            if (ev_reset or u_val < cur_used - 1.0) and e_val is None:
                # 跨月清零且无新探针采样：不把上月高估算带进新月
                cur_est = None
            cur_used = u_val
            if e_val is not None:
                cur_est = max(cur_used, e_val)
            elif cur_est is not None:
                cur_est = max(cur_used, cur_est)
            if st_val:
                cur_status = st_val
            bucket_delta += seg_val
            ev_idx += 1
        series.append(
            {
                "ts": edge,
                "used_gb": round(cur_used, 2),
                "est_used_gb": round(cur_est, 2) if cur_est is not None else None,
                "delta_gb": round(bucket_delta, 3),
                "status": cur_status,
                "active": cur_status == "Running",
            }
        )

    # 构造每日列表（兼容旧字段 daily，并作为 7d / month / 30d 的下表柱状图）
    today_date = now_dt.date()
    if rkey == "month":
        day_count = max(1, (today_date - month_start_dt.date()).days + 1)
    elif rkey == "30d":
        day_count = 30
    elif rkey == "7d":
        day_count = 7
    else:
        day_count = max(1, min(7, (span_hours + 23) // 24))

    daily_list: list[dict[str, Any]] = []
    for offset in range(day_count - 1, -1, -1):
        d = today_date - dt.timedelta(days=offset)
        dkey = d.isoformat()
        daily_list.append(
            {
                "date": dkey,
                "label": d.strftime("%m-%d"),
                "delta_gb": round(daily_delta.get(dkey, 0.0), 2),
                "peak_gb": round(daily_peak.get(dkey, 0.0), 2),
            }
        )

    # 自适应下表 breakdown：24h 按 2 小时分布；7d/month/30d 按日分布；90d 按自然月分布
    if rkey == "24h":
        bd_mode = "hourly"
        raw_items = [
            {"key": f"{h:02d}", "label": f"{h:02d}h", "delta_gb": round(hourly2_delta.get(h, 0.0), 2)}
            for h in range(0, 24, 2)
        ]
    elif rkey == "90d":
        bd_mode = "monthly"
        months: list[tuple[int, int]] = []
        y, m = now_dt.year, now_dt.month
        for _ in range(3):
            months.append((y, m))
            m -= 1
            if m == 0:
                m = 12
                y -= 1
        months.reverse()
        raw_items = []
        for yy, mm in months:
            mk = f"{yy:04d}-{mm:02d}"
            raw_items.append(
                {
                    "key": mk,
                    "label": f"{mm} 月",
                    "delta_gb": round(monthly_delta.get(mk, 0.0), 2),
                }
            )
    else:
        bd_mode = "daily"
        raw_items = [
            {"key": d["date"], "label": d["label"], "delta_gb": d["delta_gb"]}
            for d in daily_list
        ]

    max_bd = max((it["delta_gb"] for it in raw_items), default=0.0)
    peak_bucket: dict[str, Any] | None = None
    bd_items: list[dict[str, Any]] = []
    for it in raw_items:
        is_peak = max_bd > 0 and it["delta_gb"] == max_bd and peak_bucket is None
        if is_peak:
            peak_bucket = {"key": it["key"], "label": it["label"], "delta_gb": it["delta_gb"]}
        bd_items.append({**it, "is_peak": is_peak})
    non_zero = [it["delta_gb"] for it in bd_items if it["delta_gb"] > 0]
    avg_bd = round(sum(non_zero) / len(non_zero), 2) if non_zero else 0.0

    # 双口径消耗速率：自然日均（计入轮班周期）vs 在线实速（仅计 Running 时长）
    obs_span_secs = max(60, (last_sample_t - start_ts) if seed is not None else (last_sample_t - first_ts))
    obs_hours = max(obs_span_secs / 3600.0, 1.0 / 60.0)
    active_hours = round(min(obs_hours, active_secs / 3600.0), 1)
    duty_ratio_pct = round(min(100.0, (active_hours / obs_hours) * 100.0), 1) if obs_hours > 0 else 0.0

    burn_rate_gbh = round(total_delta / obs_hours, 3) if total_delta > 0 else 0.0
    burn_rate_day = round(burn_rate_gbh * 24.0, 2)
    active_rate_gbh = round(total_delta / active_hours, 3) if (total_delta > 0 and active_hours >= 0.05) else burn_rate_gbh
    active_rate_day = round(active_rate_gbh * 24.0, 2)

    latest_used = current_gb if server.get("traffic_used") is not None else cur_used
    remaining_gb = round(max(0.0, threshold_gb - latest_used), 2)
    projected_month_end_gb = round(latest_used + burn_rate_day * days_left_in_month, 1)

    if latest_used >= threshold_gb:
        eta_hours: float | None = 0.0
        eta_ts: int | None = now
        eta_state = "reached"
        verdict = "reached"
    elif burn_rate_gbh >= 0.005:
        raw_eta = remaining_gb / burn_rate_gbh
        if raw_eta <= 24.0 * 365.0:
            eta_hours = round(raw_eta, 1)
            eta_ts = int(now + raw_eta * 3600.0)
            eta_state = "critical" if raw_eta <= 12.0 else ("warn" if raw_eta <= 48.0 else "ok")
        else:
            eta_hours = None
            eta_ts = None
            eta_state = "idle"
        if eta_hours is not None and eta_hours < days_left_in_month * 24.0:
            verdict = "will_exceed"
        elif threshold_gb > 0 and projected_month_end_gb >= threshold_gb * 0.85:
            verdict = "tight"
        else:
            verdict = "safe"
    else:
        eta_hours = None
        eta_ts = None
        eta_state = "idle"
        verdict = "safe"

    has_probe_series = any(p["est_used_gb"] is not None for p in series)
    max_lag_gap_gb = round(
        max(((p["est_used_gb"] - p["used_gb"]) for p in series if p["est_used_gb"] is not None), default=0.0),
        2,
    )

    return {
        "server_id": server_id,
        "range": rkey,
        "hours": span_hours,
        "retain_days": retain_days,
        "sample_count": len(items),
        "current_gb": round(latest_used, 2),
        "quota_gb": round(quota_gb, 2),
        "threshold_gb": round(threshold_gb, 2),
        "threshold_used_pct": round(min(999.0, (latest_used / threshold_gb) * 100.0), 1) if threshold_gb > 0 else 0.0,
        "remaining_gb": remaining_gb,
        "delta_gb": round(total_delta, 2),
        "burn_rate_gbh": burn_rate_gbh,
        "burn_rate_day": burn_rate_day,
        "active_hours": active_hours,
        "duty_ratio_pct": duty_ratio_pct,
        "active_rate_gbh": active_rate_gbh,
        "active_rate_day": active_rate_day,
        "month_start_ts": month_start_ts,
        "next_reset_ts": next_reset_ts,
        "month_elapsed_pct": month_elapsed_pct,
        "days_left_in_month": days_left_in_month,
        "projected_month_end_gb": projected_month_end_gb,
        "verdict": verdict,
        "eta_hours": eta_hours,
        "eta_ts": eta_ts,
        "eta_state": eta_state,
        "has_probe_series": has_probe_series,
        "max_lag_gap_gb": max_lag_gap_gb,
        "points": series,
        "daily": daily_list,
        "breakdown": {
            "mode": bd_mode,
            "unit": "GB",
            "avg_gb": avg_bd,
            "peak": peak_bucket,
            "items": bd_items,
        },
    }


# --------------------------------------------------------------------------
# keepalives（单机保活）
# --------------------------------------------------------------------------

def list_keepalives() -> list[dict[str, Any]]:
    rows = db.query(
        "SELECT k.id, k.server_id, k.enabled, k.created_at, k.start_time, k.end_time, "
        "k.start_day, k.end_day, s.label, s.instance_status, s.stop_mode, "
        "s.stopped_mode, s.public_ip, s.traffic_used, s.quota_gb, s.threshold_gb, "
        "s.instance_id, s.region_id, s.site, s.status_checked_at "
        "FROM keepalives k JOIN servers s ON s.id=k.server_id ORDER BY k.id"
    )
    return [dict(row) for row in rows]


def get_keepalive(keepalive_id: int) -> dict[str, Any] | None:
    row = db.query_one("SELECT * FROM keepalives WHERE id=?", (keepalive_id,))
    return dict(row) if row else None


def keepalive_server_ids() -> set[int]:
    return {int(row["server_id"]) for row in db.query("SELECT server_id FROM keepalives WHERE enabled=1")}


def keepalive_schedules() -> dict[int, dict[str, Any]]:
    """server_id → 运行窗口。确认器每 5 秒一轮，别为每条事件单独查一次库。"""
    return {
        int(row["server_id"]): dict(row)
        for row in db.query(
            "SELECT server_id, enabled, start_time, end_time, start_day, end_day FROM keepalives"
        )
    }


def add_keepalive(
    server_id: int,
    enabled: bool = True,
    *,
    start_time: str = "",
    end_time: str = "",
    start_day: int = 0,
    end_day: int = 0,
) -> int:
    if db.query_one("SELECT 1 FROM servers WHERE id=?", (server_id,)) is None:
        raise ValueError("服务器不存在")
    enabled_val = 1 if enabled else 0
    # 原子 upsert：以前是「先查再插」，并发两个请求会同时撞上 server_id 的
    # UNIQUE 约束报 500。ON CONFLICT 覆盖开关与时间窗，不动 created_at。
    db.execute(
        "INSERT INTO keepalives(server_id, enabled, start_time, end_time, start_day, end_day, created_at) "
        "VALUES(?,?,?,?,?,?,?) "
        "ON CONFLICT(server_id) DO UPDATE SET enabled=excluded.enabled, "
        "start_time=excluded.start_time, end_time=excluded.end_time, "
        "start_day=excluded.start_day, end_day=excluded.end_day",
        (server_id, enabled_val, start_time, end_time, int(start_day), int(end_day), int(time.time())),
    )
    # 重新加入 / 改了窗口，旧的休止标记就作废
    _clear_keepalive_flags(server_id)
    row = db.query_one("SELECT id FROM keepalives WHERE server_id=?", (server_id,))
    return int(row["id"]) if row else 0


def _clear_keepalive_flags(server_id: int) -> None:
    """清掉这台机器的保活临时标记。暂停 / 移出 / 改窗口后必须清：

    keepalive_rest 留着，下一轮巡检会以为「还在休止时段」而不发「窗口恢复」；
    keepalive_resume_pending 留着，下次中断会被当成「窗口到点的延续」而不推通知。
    """
    db.execute(
        "DELETE FROM flags WHERE key IN (?,?,?)",
        (
            f"keepalive_rest:{server_id}",
            f"keepalive_rest_fail:{server_id}",
            f"keepalive_resume_pending:{server_id}",
        ),
    )


def set_keepalive_enabled(keepalive_id: int, enabled: bool) -> None:
    db.execute("UPDATE keepalives SET enabled=? WHERE id=?", (1 if enabled else 0, keepalive_id))
    if not enabled:
        row = db.query_one("SELECT server_id FROM keepalives WHERE id=?", (keepalive_id,))
        if row is not None:
            _clear_keepalive_flags(int(row["server_id"]))


def update_keepalive(
    keepalive_id: int,
    *,
    enabled: bool = True,
    start_time: str = "",
    end_time: str = "",
    start_day: int = 0,
    end_day: int = 0,
) -> None:
    """改开关与运行窗口。server_id 不可改 —— 换机器就是删一条再加一条。"""
    db.execute(
        "UPDATE keepalives SET enabled=?, start_time=?, end_time=?, start_day=?, end_day=? "
        "WHERE id=?",
        (
            1 if enabled else 0,
            start_time,
            end_time,
            int(start_day),
            int(end_day),
            keepalive_id,
        ),
    )


def delete_keepalive(keepalive_id: int) -> None:
    # 只删保活任务本身。DNS 绑定是用户在 DNS 页显式建立的，不跟着一起清 ——
    # 一台机器可能同时挂着别的用途的域名，删个保活就把人家的解析抹了太粗暴。
    row = db.query_one("SELECT server_id FROM keepalives WHERE id=?", (keepalive_id,))
    db.execute("DELETE FROM keepalives WHERE id=?", (keepalive_id,))
    if row is not None:
        _clear_keepalive_flags(int(row["server_id"]))


# --------------------------------------------------------------------------
# DNS 记录 + 绑定
# --------------------------------------------------------------------------

def list_dns_records() -> list[dict[str, Any]]:
    # 手动排序优先：拖过的按 sort_order 升序，没拖过的（0）按登记顺序跟在后面。
    return [
        dict(row)
        for row in db.query(
            "SELECT * FROM dns_records "
            "ORDER BY CASE WHEN sort_order=0 THEN rowid + 1000000 ELSE sort_order END, rowid"
        )
    ]


def reorder_dns_records(ordered: list[str]) -> None:
    """按给定顺序持久化记录排序：sort_order 从 1 开始递增。

    ordered 必须是「完整的有序记录名列表」；没列出来的记录 sort_order 清零，
    回退到登记顺序排在后面。不存在的记录名直接忽略，不会写脏数据。
    """
    if not ordered:
        return
    known = {str(row["record"]) for row in db.query("SELECT record FROM dns_records")}
    # 一个都不认识就直接返回：别把整张表的排序清零了当副作用
    if not any(str(record) in known for record in ordered):
        return
    conn = db.connect()
    conn.execute("BEGIN")
    try:
        conn.execute("UPDATE dns_records SET sort_order=0")
        for index, record in enumerate(ordered, start=1):
            name = str(record)
            if name not in known:
                continue
            conn.execute(
                "UPDATE dns_records SET sort_order=? WHERE record=?",
                (index, name),
            )
        conn.execute("COMMIT")
    except Exception:
        conn.execute("ROLLBACK")
        raise


def get_dns_record(record: str) -> dict[str, Any] | None:
    row = db.query_one("SELECT * FROM dns_records WHERE record=?", (record,))
    return dict(row) if row else None


def ensure_dns_record(record: str, record_type: str = "A") -> None:
    """登记一条记录名。已存在时什么都不改，绑定与状态都保留。"""
    now = int(time.time())
    rtype = "AAAA" if str(record_type or "A").upper() == "AAAA" else "A"
    db.execute(
        "INSERT INTO dns_records(record, record_type, updated_at) VALUES(?, ?, ?) "
        "ON CONFLICT(record) DO NOTHING",
        (record, rtype, now),
    )


def set_dns_record_type(record: str, record_type: str) -> None:
    rtype = "AAAA" if str(record_type or "A").upper() == "AAAA" else "A"
    db.execute(
        "UPDATE dns_records SET record_type=?, last_ip='', last_status='', last_at=0, updated_at=? WHERE record=?",
        (rtype, int(time.time()), record),
    )


def delete_dns_record(record: str) -> None:
    db.execute("DELETE FROM dns_records WHERE record=?", (record,))


def bind_dns_record(record: str, kind: str, target: int) -> None:
    """把记录绑到某个目标上。

    一条记录同时只能属于一个目标；反过来一个目标可以挂多条记录 ——
    一台机器用几个域名（www、api…）就绑几条，彼此互不影响。
    """
    db.execute(
        "UPDATE dns_records SET target_kind=?, target_id=?, updated_at=? WHERE record=?",
        (kind, target if kind else 0, int(time.time()), record),
    )


def unbind_dns_record(record: str) -> None:
    """解除绑定，记录本身留在 DNS 页（状态也保留，等下次被别的目标接手）。"""
    db.execute(
        "UPDATE dns_records SET target_kind='', target_id=0, last_ip='', last_status='', "
        "last_at=0, updated_at=? WHERE record=?",
        (int(time.time()), record),
    )


def dns_records_of(kind: str, target: int) -> list[str]:
    """这个目标当前占着哪些记录（按界面上的显示顺序）；没绑返回空列表。"""
    if not kind or not target:
        return []
    rows = db.query(
        "SELECT record FROM dns_records WHERE target_kind=? AND target_id=? "
        "ORDER BY CASE WHEN sort_order=0 THEN rowid + 1000000 ELSE sort_order END, rowid",
        (kind, target),
    )
    return [str(row["record"]) for row in rows]


def dns_record_of(kind: str, target: int) -> str:
    """这个目标当前占着的第一条记录；没绑返回空串。

    只用于「有没有绑」这种是非判断和界面展示，同步走 dns_records_of() 拿全量。
    """
    names = dns_records_of(kind, target)
    return names[0] if names else ""


def set_dns_state(record: str, ip: str, status: str, at: int | None = None) -> None:
    db.execute(
        "UPDATE dns_records SET last_ip=?, last_status=?, last_at=? WHERE record=?",
        (ip, status, int(at if at is not None else time.time()), record),
    )


# --------------------------------------------------------------------------
# 换班组 + 成员
# --------------------------------------------------------------------------

def list_groups() -> list[dict[str, Any]]:
    groups = [dict(row) for row in db.query("SELECT * FROM shift_groups ORDER BY id")]
    if not groups:
        return groups
    rows = db.query(
        "SELECT m.id, m.group_id, m.server_id, m.position, m.hours, m.enabled, "
        "m.slot_name, m.start_time, m.end_time, m.days, "
        "s.label, s.instance_id, s.region_id, s.site, s.instance_status, s.stop_mode, s.stopped_mode, "
        "s.public_ip, s.public_ipv6, s.traffic_used, s.quota_gb, s.threshold_gb, s.status_checked_at "
        "FROM shift_members m LEFT JOIN servers s ON s.id=m.server_id "
        "ORDER BY m.group_id, m.position"
    )
    by_gid: dict[int, list[dict[str, Any]]] = {}
    for row in rows:
        item = dict(row)
        by_gid.setdefault(int(item["group_id"]), []).append(item)
    for group in groups:
        group["members"] = by_gid.get(int(group["id"]), [])
    return groups


def get_group(group_id: int) -> dict[str, Any] | None:
    row = db.query_one("SELECT * FROM shift_groups WHERE id=?", (group_id,))
    if row is None:
        return None
    group = dict(row)
    group["members"] = list_members(group_id)
    return group


def list_members(group_id: int) -> list[dict[str, Any]]:
    rows = db.query(
        "SELECT m.id, m.group_id, m.server_id, m.position, m.hours, m.enabled, "
        "m.slot_name, m.start_time, m.end_time, m.days, "
        "s.label, s.instance_id, s.region_id, s.site, s.instance_status, s.stop_mode, s.stopped_mode, "
        "s.public_ip, s.public_ipv6, s.traffic_used, s.quota_gb, s.threshold_gb, s.status_checked_at "
        "FROM shift_members m LEFT JOIN servers s ON s.id=m.server_id "
        "WHERE m.group_id=? ORDER BY m.position",
        (group_id,),
    )
    return [dict(row) for row in rows]


def _group_conflict(members: list[dict[str, Any]], group_id: int) -> str:
    """同一台服务器不能同时编进两个**启用**的换班组。

    两个启用组会把对方成员当成「非当班 → 该停机」，每轮对账互相启停，谁也静不
    下来，卡片状态来回跳。停用的组不参与，那是「先配好、暂不启用」的正常状态。
    """
    ids = {int(m["server_id"]) for m in members if m.get("enabled")}
    if not ids:
        return ""
    rows = db.query(
        "SELECT g.name, m.server_id FROM shift_groups g "
        "JOIN shift_members m ON m.group_id = g.id "
        "WHERE g.enabled=1 AND g.id<>? AND m.enabled=1",
        (group_id,),
    )
    for row in rows:
        server_id = int(row["server_id"])
        if server_id not in ids:
            continue
        server = get_server(server_id)
        label = str((server or {}).get("label") or f"#{server_id}")
        return (
            f"「{label}」已在换班组「{row['name']}」里，"
            "同一台服务器不能同时编进两个启用的换班组"
        )
    return ""


def upsert_group(payload: dict[str, Any]) -> int:
    group_id = int(payload.get("id") or 0)
    name = str(payload.get("name") or "").strip() or "换班组"
    enabled = 1 if payload.get("enabled", True) else 0
    failover = 1 if payload.get("failover_enabled", True) else 0
    # 排班周期：day = 一天一轮（按小时 / 固定时刻表），month = 一月一轮（按天）。
    # 没传就沿用库里的旧值，别把一月一轮的组顺手改回一天一轮。
    if "cycle" in payload:
        cycle = "month" if str(payload.get("cycle") or "").strip() == "month" else "day"
    else:
        row = db.query_one("SELECT cycle FROM shift_groups WHERE id=?", (group_id,))
        cycle = str((row["cycle"] if row else "") or "day")
    month_cycle = cycle == "month"
    # 域名绑定已经挪到 DNS 页，这里只管老字段：没传就保持原值，别被整表提交清空
    existing_group = (
        db.query_one(
            "SELECT ddns_record, pipeline_mode, prewarm_sec, drain_sec, health_check_json, canary_domain "
            "FROM shift_groups WHERE id=?",
            (group_id,),
        )
        if group_id
        else None
    )
    if "ddns_record" in payload:
        ddns_record = str(payload.get("ddns_record") or "").strip()
    else:
        ddns_record = str(existing_group["ddns_record"] or "") if existing_group else ""

    if "pipeline_mode" in payload:
        raw_mode = str(payload.get("pipeline_mode") or "legacy").strip().lower()
        pipeline_mode = "zero_downtime" if raw_mode == "zero_downtime" else "legacy"
    else:
        pipeline_mode = (
            str(existing_group["pipeline_mode"] or "legacy") if existing_group else "legacy"
        )

    if "prewarm_sec" in payload and payload.get("prewarm_sec") is not None:
        try:
            prewarm_sec = max(0, min(600, int(payload.get("prewarm_sec"))))
        except (TypeError, ValueError) as exc:
            raise ValueError("提前预热秒数必须是 0–600 的整数") from exc
    else:
        prewarm_sec = int(existing_group["prewarm_sec"]) if existing_group else 180

    if "drain_sec" in payload and payload.get("drain_sec") is not None:
        try:
            drain_sec = max(0, min(600, int(payload.get("drain_sec"))))
        except (TypeError, ValueError) as exc:
            raise ValueError("旧机排空秒数必须是 0–600 的整数") from exc
    else:
        drain_sec = int(existing_group["drain_sec"]) if existing_group else 120

    if "health_check" in payload:
        health_check_json = readiness.validate_config(payload.get("health_check"))
    elif "health_check_json" in payload:
        health_check_json = readiness.validate_config(payload.get("health_check_json"))
    else:
        health_check_json = (
            str(existing_group["health_check_json"] or "") if existing_group else ""
        )

    if "canary_domain" in payload:
        canary_domain = str(payload.get("canary_domain") or "").strip()
    else:
        canary_domain = str(existing_group["canary_domain"] or "") if existing_group else ""

    raw_members = payload.get("members") or []
    members: list[dict[str, Any]] = []
    seen: set[int] = set()
    for index, item in enumerate(raw_members):
        server_id = int(item.get("server_id") or 0)
        if not server_id:
            continue
        if server_id in seen:
            raise ValueError("同一台服务器不能在组里出现两次")
        seen.add(server_id)
        hours = float(item.get("hours") or 0)
        days = int(item.get("days") or 0)
        # 一月一轮按天数排，工时只是给界面看的估计值，不参与校验；
        # 按时长轮换支持 0.5–720 小时（最长 30 天，满足 24h / 48h / 72h / 7天 / 15天 等灵活轮班）
        if not month_cycle and (hours <= 0 or hours > 720):
            raise ValueError("每台的运行时长应在 0–720 小时（30 天）之间")
        if month_cycle and days < 0:
            raise ValueError("每台的天数不能是负数")
        slot_name = str(item.get("slot_name") or "").strip()
        start_time = str(item.get("start_time") or "").strip()
        end_time = str(item.get("end_time") or "").strip()
        if month_cycle:
            # 按月轮换没有小时边界，起止时刻没有意义，直接清空免得存脏数据
            start_time = ""
            end_time = ""
        # 时刻要么都空（走老 hours 累加），要么都填且格式合法
        if (start_time and not end_time) or (end_time and not start_time):
            raise ValueError("班次起止时刻要成对填写")
        if start_time and not is_hhmm(start_time):
            raise ValueError(f"起始时刻「{start_time}」格式应为 HH:MM")
        if end_time and not is_hhmm(end_time):
            raise ValueError(f"结束时刻「{end_time}」格式应为 HH:MM")
        members.append(
            {
                "server_id": server_id,
                "position": index,
                "hours": hours,
                "days": days,
                "enabled": 1 if item.get("enabled", True) else 0,
                "slot_name": slot_name,
                "start_time": start_time,
                "end_time": end_time,
            }
        )

    if len(members) < 2:
        raise ValueError("换班组至少需要两台服务器")
    if month_cycle:
        # 一个月最多 31 天：合计超过就一定有人整月不上班，保存时就拦住。
        # 天数全空时按 31 天平摊（除不尽的余数给最后一位），由这里补成具体值。
        #
        # 只算启用的成员：停用的成员引擎根本不会给他排日子（active_members 会过滤），
        # 让他的天数参与校验，就会出现「界面上算出来 1–10 / 11–20 / 21–31，实际只排了
        # 1–10 / 11–31」这种表里不一。
        for member in members:
            if not member["enabled"]:
                member["days"] = 0
        live = [m for m in members if m["enabled"]]
        if any(m["days"] > 0 for m in live) and any(m["days"] <= 0 for m in live):
            raise ValueError("一月一轮的组，每台启用的成员都要填天数")
        if live and all(m["days"] <= 0 for m in live):
            base = max(1, 31 // len(live))
            for index, member in enumerate(live):
                member["days"] = base if index < len(live) - 1 else max(1, 31 - base * (len(live) - 1))
        total_days = sum(m["days"] for m in live)
        if total_days > 31:
            raise ValueError(f"合计 {total_days} 天，超过一个月最多 31 天")
        if total_days <= 0:
            raise ValueError("至少需要一台启用的成员，且天数大于 0")
    elif sum(m["hours"] for m in members if m["enabled"]) <= 0:
        raise ValueError("至少需要一台启用的成员，且时长大于 0")
    if enabled:
        conflict = _group_conflict(members, group_id)
        if conflict:
            raise ValueError(conflict)

    custom_anchor = int(payload.get("anchor_at") or 0)
    now_ts = int(time.time())
    conn = db.connect()
    conn.execute("BEGIN")
    try:
        if group_id:
            if conn.execute("SELECT 1 FROM shift_groups WHERE id=?", (group_id,)).fetchone() is None:
                raise ValueError("换班组不存在")
            # 成员构成变了就重置轮换起点，避免时序错乱
            old = conn.execute(
                "SELECT server_id, hours, days, slot_name, start_time, end_time "
                "FROM shift_members WHERE group_id=? ORDER BY position",
                (group_id,),
            ).fetchall()
            old_cycle = str(
                (
                    conn.execute("SELECT cycle FROM shift_groups WHERE id=?", (group_id,)).fetchone()
                    or {"cycle": "day"}
                )["cycle"]
                or "day"
            )
            old_signature = [
                (
                    row["server_id"],
                    row["hours"],
                    row["days"],
                    row["slot_name"],
                    row["start_time"],
                    row["end_time"],
                )
                for row in old
            ]
            new_signature = [
                (
                    m["server_id"],
                    m["hours"],
                    m["days"],
                    m["slot_name"],
                    m["start_time"],
                    m["end_time"],
                )
                for m in members
            ]
            conn.execute(
                "UPDATE shift_groups SET name=?, enabled=?, failover_enabled=?, ddns_record=?, cycle=?, "
                "pipeline_mode=?, prewarm_sec=?, drain_sec=?, health_check_json=?, canary_domain=? "
                "WHERE id=?",
                (
                    name,
                    enabled,
                    failover,
                    ddns_record,
                    cycle,
                    pipeline_mode,
                    prewarm_sec,
                    drain_sec,
                    health_check_json,
                    canary_domain,
                    group_id,
                ),
            )
            if custom_anchor > 0:
                conn.execute(
                    "UPDATE shift_groups SET anchor_at=? WHERE id=?", (custom_anchor, group_id)
                )
            elif old_signature != new_signature or old_cycle != cycle:
                conn.execute(
                    "UPDATE shift_groups SET anchor_at=? WHERE id=?", (now_ts, group_id)
                )
            conn.execute("DELETE FROM shift_members WHERE group_id=?", (group_id,))
        else:
            initial_anchor = custom_anchor if custom_anchor > 0 else now_ts
            cur = conn.execute(
                "INSERT INTO shift_groups(name, enabled, failover_enabled, ddns_record, cycle, "
                "pipeline_mode, prewarm_sec, drain_sec, health_check_json, canary_domain, "
                "anchor_at, created_at) VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
                (
                    name,
                    enabled,
                    failover,
                    ddns_record,
                    cycle,
                    pipeline_mode,
                    prewarm_sec,
                    drain_sec,
                    health_check_json,
                    canary_domain,
                    initial_anchor,
                    now_ts,
                ),
            )
            group_id = int(cur.lastrowid or 0)

        for member in members:
            conn.execute(
                "INSERT INTO shift_members(group_id, server_id, position, hours, enabled, "
                "slot_name, start_time, end_time, days) VALUES(?,?,?,?,?,?,?,?,?)",
                (
                    group_id,
                    member["server_id"],
                    member["position"],
                    member["hours"],
                    member["enabled"],
                    member["slot_name"],
                    member["start_time"],
                    member["end_time"],
                    member["days"],
                ),
            )
        conn.execute("COMMIT")
        return group_id
    except Exception:
        conn.execute("ROLLBACK")
        raise


def delete_group(group_id: int) -> None:
    conn = db.connect()
    conn.execute("BEGIN")
    try:
        conn.execute("DELETE FROM shift_members WHERE group_id=?", (group_id,))
        conn.execute("DELETE FROM shift_runs WHERE group_id=?", (group_id,))
        conn.execute("DELETE FROM shift_groups WHERE id=?", (group_id,))
        conn.execute(
            "UPDATE dns_records SET target_kind='', target_id=0, last_ip='', "
            "last_status='', last_at=0, updated_at=? "
            "WHERE target_kind='group' AND target_id=?",
            (int(time.time()), group_id),
        )
        conn.execute("COMMIT")
    except Exception:
        conn.execute("ROLLBACK")
        raise


def reset_group_anchor(group_id: int) -> None:
    db.execute("UPDATE shift_groups SET anchor_at=? WHERE id=?", (int(time.time()), group_id))


# --------------------------------------------------------------------------
# 流量均衡组
# --------------------------------------------------------------------------

BALANCE_INTERVALS = (60, 180, 360, 720, 1440)
BALANCE_OFF_ACTIONS = ("keep", "stop")


def list_balance_groups() -> list[dict[str, Any]]:
    groups = [dict(row) for row in db.query("SELECT * FROM balance_groups ORDER BY id")]
    if not groups:
        return groups
    rows = db.query(
        "SELECT m.id, m.group_id, m.server_id, m.position, m.off_action, m.enabled, "
        "s.label, s.instance_id, s.region_id, s.site, s.instance_status, s.stop_mode, "
        "s.stopped_mode, s.public_ip, s.public_ipv6, s.traffic_used, s.quota_gb, s.threshold_gb, "
        "s.status_checked_at, s.traffic_checked_at "
        "FROM balance_members m LEFT JOIN servers s ON s.id=m.server_id "
        "ORDER BY m.group_id, m.position"
    )
    by_gid: dict[int, list[dict[str, Any]]] = {}
    for row in rows:
        item = dict(row)
        by_gid.setdefault(int(item["group_id"]), []).append(item)
    for group in groups:
        group["members"] = by_gid.get(int(group["id"]), [])
    return groups


def get_balance_group(group_id: int) -> dict[str, Any] | None:
    row = db.query_one("SELECT * FROM balance_groups WHERE id=?", (group_id,))
    if row is None:
        return None
    group = dict(row)
    group["members"] = list_balance_members(group_id)
    return group


def list_balance_members(group_id: int) -> list[dict[str, Any]]:
    rows = db.query(
        "SELECT m.id, m.group_id, m.server_id, m.position, m.off_action, m.enabled, "
        "s.label, s.instance_id, s.region_id, s.site, s.instance_status, s.stop_mode, "
        "s.stopped_mode, s.public_ip, s.public_ipv6, s.traffic_used, s.quota_gb, s.threshold_gb, "
        "s.status_checked_at, s.traffic_checked_at "
        "FROM balance_members m LEFT JOIN servers s ON s.id=m.server_id "
        "WHERE m.group_id=? ORDER BY m.position",
        (group_id,),
    )
    return [dict(row) for row in rows]


def upsert_balance_group(payload: dict[str, Any]) -> int:
    group_id = int(payload.get("id") or 0)
    name = str(payload.get("name") or "").strip() or "均衡组"
    enabled = 1 if payload.get("enabled", True) else 0
    failover = 1 if payload.get("failover_enabled", True) else 0
    try:
        interval = int(payload.get("interval_minutes") or 60)
    except (TypeError, ValueError):
        raise ValueError("评估周期必须是一个整数分钟") from None
    if interval not in BALANCE_INTERVALS:
        raise ValueError("评估周期只能选 1、3、6、12、24 小时")
    try:
        diff_gb = float(payload.get("diff_gb") or 10)
    except (TypeError, ValueError):
        raise ValueError("差值阈值必须是数字") from None
    if not math.isfinite(diff_gb) or diff_gb < 1 or diff_gb > 200:
        raise ValueError("差值阈值应在 1–200 GB 之间")
    try:
        min_duty = int(payload.get("min_duty_minutes") or 30)
    except (TypeError, ValueError):
        raise ValueError("最短当班必须是整数分钟") from None
    if min_duty < 5 or min_duty > 1440:
        raise ValueError("最短当班应在 5–1440 分钟之间")

    existing_bal = (
        db.query_one(
            "SELECT drain_sec, health_check_json FROM balance_groups WHERE id=?", (group_id,)
        )
        if group_id
        else None
    )
    if "drain_sec" in payload and payload.get("drain_sec") is not None:
        try:
            bal_drain_sec = max(0, min(600, int(payload.get("drain_sec"))))
        except (TypeError, ValueError) as exc:
            raise ValueError("旧机排空秒数必须是 0–600 的整数") from exc
    else:
        bal_drain_sec = int(existing_bal["drain_sec"]) if existing_bal else 0

    if "health_check" in payload:
        bal_hc_json = readiness.validate_config(payload.get("health_check"))
    elif "health_check_json" in payload:
        bal_hc_json = readiness.validate_config(payload.get("health_check_json"))
    else:
        bal_hc_json = str(existing_bal["health_check_json"] or "") if existing_bal else ""

    raw_members = payload.get("members") or []
    members: list[dict[str, Any]] = []
    seen: set[int] = set()
    for index, item in enumerate(raw_members):
        server_id = int(item.get("server_id") or 0)
        if not server_id:
            continue
        if server_id in seen:
            raise ValueError("同一台服务器不能在组里出现两次")
        seen.add(server_id)
        action = str(item.get("off_action") or "keep").strip()
        if action not in BALANCE_OFF_ACTIONS:
            raise ValueError("下班动作只能是「保持运行」或「停机」")
        members.append(
            {
                "server_id": server_id,
                "position": index,
                "off_action": action,
                "enabled": 1 if item.get("enabled", True) else 0,
            }
        )
    if len(members) < 2:
        raise ValueError("流量均衡组至少要有 2 台实例")

    conn = db.connect()
    conn.execute("BEGIN")
    try:
        if group_id:
            conn.execute(
                "UPDATE balance_groups SET name=?, enabled=?, failover_enabled=?, "
                "interval_minutes=?, diff_gb=?, min_duty_minutes=?, drain_sec=?, health_check_json=? "
                "WHERE id=?",
                (
                    name,
                    enabled,
                    failover,
                    interval,
                    diff_gb,
                    min_duty,
                    bal_drain_sec,
                    bal_hc_json,
                    group_id,
                ),
            )
        else:
            cur = conn.execute(
                "INSERT INTO balance_groups(name, enabled, failover_enabled, interval_minutes, "
                "diff_gb, min_duty_minutes, drain_sec, health_check_json, created_at) "
                "VALUES(?,?,?,?,?,?,?,?,?)",
                (
                    name,
                    enabled,
                    failover,
                    interval,
                    diff_gb,
                    min_duty,
                    bal_drain_sec,
                    bal_hc_json,
                    int(time.time()),
                ),
            )
            group_id = int(cur.lastrowid)
        conn.execute("DELETE FROM balance_members WHERE group_id=?", (group_id,))
        for member in members:
            conn.execute(
                "INSERT INTO balance_members(group_id, server_id, position, off_action, enabled) "
                "VALUES(?,?,?,?,?)",
                (group_id, member["server_id"], member["position"], member["off_action"],
                 member["enabled"]),
            )
        conn.execute("COMMIT")
        return group_id
    except Exception:
        conn.execute("ROLLBACK")
        raise


def delete_balance_group(group_id: int) -> None:
    conn = db.connect()
    conn.execute("BEGIN")
    try:
        conn.execute("DELETE FROM balance_members WHERE group_id=?", (group_id,))
        conn.execute("DELETE FROM balance_state WHERE group_id=?", (group_id,))
        conn.execute("DELETE FROM balance_groups WHERE id=?", (group_id,))
        conn.execute(
            "UPDATE dns_records SET target_kind='', target_id=0, last_ip='', "
            "last_status='', last_at=0, updated_at=? "
            "WHERE target_kind='balance' AND target_id=?",
            (int(time.time()), group_id),
        )
        conn.execute("COMMIT")
    except Exception:
        conn.execute("ROLLBACK")
        raise


def get_balance_state(group_id: int) -> dict[str, Any] | None:
    row = db.query_one("SELECT * FROM balance_state WHERE group_id=?", (group_id,))
    return dict(row) if row else None


def balance_awaiting_ids() -> list[int]:
    """正处于「开机 / 切换 / 等成员到位」的均衡组。

    加速通道每 10 秒问一次，只靠这条查询判断要不要动 —— 不把整张组表连成员
    一起读出来，空闲时开销就是一个主键索引上的小查询。

    settling 也要算：域名已经切完、正在等成员停机到位，报告还没发。漏了它，
    「等待 N 台到位」就只能等下一轮日常巡检（默认 60 秒）才推进。
    清单要和 balance.AWAITING_PHASES 保持一致（那边反过来不能 import 本模块）。
    """
    rows = db.query(
        "SELECT group_id FROM balance_state "
        "WHERE phase IN ('starting','switching','settling')"
    )
    return [int(row["group_id"]) for row in rows]


def upsert_balance_state(group_id: int, **fields: Any) -> dict[str, Any]:
    current = get_balance_state(group_id) or {
        "group_id": group_id,
        "duty_server_id": 0,
        "prev_duty_id": 0,
        "phase": "idle",
        "stage": "",
        "slot_base_gb": 0.0,
        "cycle_key": "",
        "event_id": 0,
        "last_switch_at": 0,
        "next_eval_at": 0,
        "attempts": 0,
        "note": "",
        "settle": "",
        "draining_server_id": 0,
        "drain_until": 0,
        "updated_at": 0,
    }
    current.update({key: value for key, value in fields.items() if value is not None})
    current["updated_at"] = int(time.time())
    db.execute(
        "INSERT INTO balance_state(group_id, duty_server_id, prev_duty_id, phase, stage, "
        "slot_base_gb, cycle_key, event_id, last_switch_at, next_eval_at, attempts, note, "
        "settle, draining_server_id, drain_until, updated_at) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?) "
        "ON CONFLICT(group_id) DO UPDATE SET duty_server_id=excluded.duty_server_id, "
        "prev_duty_id=excluded.prev_duty_id, phase=excluded.phase, stage=excluded.stage, "
        "slot_base_gb=excluded.slot_base_gb, cycle_key=excluded.cycle_key, "
        "event_id=excluded.event_id, last_switch_at=excluded.last_switch_at, "
        "next_eval_at=excluded.next_eval_at, attempts=excluded.attempts, "
        "note=excluded.note, settle=excluded.settle, draining_server_id=excluded.draining_server_id, "
        "drain_until=excluded.drain_until, updated_at=excluded.updated_at",
        (
            group_id,
            int(current.get("duty_server_id") or 0),
            int(current.get("prev_duty_id") or 0),
            str(current.get("phase") or "idle"),
            str(current.get("stage") or ""),
            float(current.get("slot_base_gb") or 0),
            str(current.get("cycle_key") or ""),
            int(current.get("event_id") or 0),
            int(current.get("last_switch_at") or 0),
            int(current.get("next_eval_at") or 0),
            int(current.get("attempts") or 0),
            str(current.get("note") or ""),
            str(current.get("settle") or ""),
            int(current.get("draining_server_id") or 0),
            int(current.get("drain_until") or 0),
            int(current.get("updated_at") or 0),
        ),
    )
    return current


# --------------------------------------------------------------------------
# shift runs
# --------------------------------------------------------------------------

def get_run(group_id: int, slot: str) -> dict[str, Any] | None:
    row = db.query_one("SELECT * FROM shift_runs WHERE group_id=? AND slot=?", (group_id, slot))
    return dict(row) if row else None


# 换班「正常」阶段：note 是异常原因（熔断 / 超限停机），回到这些阶段就该清掉，
# 否则界面上会一直挂着「全部成员流量超限」，而同一张卡片写着「已就绪、当班运行中」。
_HEALTHY_PHASES = (
    "pending",
    "prewarming",
    "switching",
    "draining",
    "settled",
    "failover",
    "manual",
    "rolled_back",
)


def list_inflight_runs() -> list[dict[str, Any]]:
    """查询容器重启后仍处于在途阶段（预热 / 切换 / 排空）的换班记录。"""
    rows = db.query(
        "SELECT r.* FROM shift_runs r "
        "JOIN shift_groups g ON g.id=r.group_id "
        "WHERE g.enabled=1 AND r.phase IN ('prewarming','switching','draining') "
        "ORDER BY r.updated_at DESC"
    )
    return [dict(row) for row in rows]


def latest_group_run(group_id: int) -> dict[str, Any] | None:
    """获取某换班组最近更新的一条 shift_runs 记录。"""
    row = db.query_one(
        "SELECT * FROM shift_runs WHERE group_id=? ORDER BY updated_at DESC LIMIT 1",
        (int(group_id),),
    )
    return dict(row) if row else None


def upsert_run(group_id: int, slot: str, **fields: Any) -> dict[str, Any]:
    now = int(time.time())
    if str(fields.get("phase") or "") in _HEALTHY_PHASES and "note" not in fields:
        fields["note"] = ""
    # started_at 是本班次「从什么时候开始处理」的锚点（换班超时按它算）。
    # 默认只在建行时写一次；抢占恢复那一处会显式传值，表示重新计时。
    reset_started = "started_at" in fields
    started_at = int(fields.pop("started_at")) if reset_started else now

    columns = ["group_id", "slot", "started_at", "updated_at", *fields.keys()]
    values: list[Any] = [group_id, slot, started_at, now, *fields.values()]
    # 以前是「先 INSERT 再 UPDATE」两条语句，中间崩掉会留一条只有 group_id/slot
    # 的空 run。合成一条原子 upsert：冲突时只覆盖本次带的字段 + updated_at，
    # 不动 started_at（每次对账都刷它，换班超时就永远等不到了）。
    update_keys = [*fields.keys(), "updated_at"]
    if reset_started:
        update_keys.insert(0, "started_at")
    updates = ", ".join(f"{key}=excluded.{key}" for key in update_keys)
    db.execute(
        f"INSERT INTO shift_runs({', '.join(columns)}) "
        f"VALUES({', '.join('?' * len(columns))}) "
        f"ON CONFLICT(group_id, slot) DO UPDATE SET {updates}",
        values,
    )
    return get_run(group_id, slot) or {}


def recent_runs(limit: int = 30) -> list[dict[str, Any]]:
    rows = db.query(
        "SELECT r.*, g.name AS group_name FROM shift_runs r "
        "LEFT JOIN shift_groups g ON g.id=r.group_id "
        "ORDER BY r.updated_at DESC LIMIT ?",
        (limit,),
    )
    return [dict(row) for row in rows]


def standby_ids(run: dict[str, Any]) -> list[int]:
    try:
        return [int(value) for value in json.loads(run.get("standby_server_ids") or "[]")]
    except Exception:
        return []


# --------------------------------------------------------------------------
# events
# --------------------------------------------------------------------------

def add_event(
    kind: str,
    title: str,
    detail: str = "",
    level: str = "info",
    group_id: int = 0,
    server_id: int = 0,
    status: str = "done",
    pending_status: str = "",
    pending_kind: str = "",
) -> int:
    """写入一条事件。返回事件 ID，供后续 add_event_progress 追加过程。

    status 取值：done（一次成型，历史事件）/ running（进行中）/ error（失败）。
    pending_status：异步事件待确认的目标状态（如 Stopped/Running），空串表示无需轮询。
    pending_kind：异步事件类型（manual/keepalive），确认器据此决定到位后是否补发通知。

    一次性事件（done / error）没有后续轮次往里追加进度，这里把 detail 按行拆成
    过程条目补上，保证**任何**事件点开都能看到「它做了什么」，不只是标题加一句摘要。
    """
    now = int(time.time())
    event_id = db.insert(
        "INSERT INTO events(ts, level, kind, group_id, server_id, title, detail, "
        "status, finished_at, pending_status, pending_kind, pending_ts) "
        "VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
        (
            now,
            level,
            kind,
            group_id,
            server_id,
            title,
            detail,
            status,
            now if status != "running" else 0,
            pending_status if status == "running" else "",
            pending_kind if status == "running" else "",
            # 等待从这个时刻开始算（与 ts 相同）；retarget_event 改挂目标时会刷新
            now if status == "running" else 0,
        ),
    )
    if status != "running" and detail:
        for line in detail.splitlines():
            text = line.strip().lstrip("·-").strip()
            if text:
                add_event_progress(event_id, text)
    return event_id


def list_pending_events() -> list[dict[str, Any]]:
    """所有「进行中且需要轮询确认」的事件：确认器线程据此查状态、打完成标志。"""
    rows = db.query(
        "SELECT * FROM events WHERE status='running' AND pending_status<>'' "
        "ORDER BY id"
    )
    events = [dict(row) for row in rows]
    for event in events:
        event["progress"] = _parse_progress(event.get("progress"))
    return events


def pending_manual_exists(server_id: int, target_status: str) -> bool:
    """这台机器是否已有一条进行中、待确认到同一目标状态的手动开关机事件。

    用于幂等：手动开关机是异步的（下发指令后由确认器轮询到位），快速连点会
    重复下发启停指令并产生多条转圈事件，这里在下发前拦一道。
    """
    row = db.query_one(
        "SELECT 1 FROM events WHERE server_id=? AND status='running' "
        "AND pending_kind='manual' AND pending_status=?",
        (server_id, target_status),
    )
    return row is not None


def pending_event(server_id: int, pending_kind: str) -> dict[str, Any] | None:
    """这台机器还在等确认的那条事件（按类型取最新一条），没有返回 None。

    单机保活重试开机时用它复用同一条事件追加进度：一台机器一直起不来，
    不该每次重试都新开一条「保活拉起」。
    """
    row = db.query_one(
        "SELECT * FROM events WHERE server_id=? AND status='running' "
        "AND pending_kind=? ORDER BY id DESC LIMIT 1",
        (server_id, pending_kind),
    )
    return dict(row) if row else None


def running_pending_events(pending_kind: str) -> list[dict[str, Any]]:
    """所有「进行中」且带指定 pending_kind 的事件（巡检告警的收尾清理用）。"""
    rows = db.query(
        "SELECT * FROM events WHERE status='running' AND pending_kind=? ORDER BY id",
        (pending_kind,),
    )
    return [dict(row) for row in rows]


# 单个事件最多保留的进度条数，超出丢弃最旧的，防止长期卡住的事件把进度撑爆
PROGRESS_MAX_STEPS = 50


def add_event_progress(event_id: int, text: str, *, once: bool = False) -> None:
    """往事件的过程日志追加一条，并刷新 updated 时间戳（用 ts 近似当 updated_at）。

    相邻两条 text 相同就跳过，避免换班每轮 reconcile 反复追加同一条进度刷屏。
    once=True 时整条事件内出现过就不再追加（换班跨多轮，中间插了别的步骤后
    同一条进度还会再冒出来一次，用这个开关彻底去重）。
    单事件进度条数封顶 PROGRESS_MAX_STEPS，超出丢最旧的。
    """
    if not event_id:
        return
    # 读-改-写放进锁内：确认线程与对账线程会同时追加同一条事件的进度，无锁时
    # 两个线程都读到旧进度、各自 append 后覆盖写，后写者把先写者的进度挤掉。
    with _event_lock:
        now = int(time.time())
        row = db.query_one("SELECT progress FROM events WHERE id=?", (event_id,))
        if row is None:
            return
        try:
            progress = json.loads(row["progress"] or "[]")
        except Exception:
            progress = []
        if progress and progress[-1].get("text") == text:
            return
        if once and any(step.get("text") == text for step in progress):
            return
        progress.append({"ts": now, "text": text})
        if len(progress) > PROGRESS_MAX_STEPS:
            progress = progress[-PROGRESS_MAX_STEPS:]
        db.execute(
            "UPDATE events SET progress=? WHERE id=?",
            (json.dumps(progress, ensure_ascii=False), event_id),
        )


def get_event(event_id: int) -> dict[str, Any] | None:
    """取单条事件（含 progress）。查不到返回 None。"""
    if not event_id:
        return None
    row = db.query_one("SELECT * FROM events WHERE id=?", (int(event_id),))
    if row is None:
        return None
    event = dict(row)
    event["progress"] = _parse_progress(event.get("progress"))
    return event


def finish_event(event_id: int, status: str = "done", detail: str = "") -> None:
    """标记事件结束。status：done / error。"""
    if not event_id:
        return
    sets = ["status=?", "finished_at=?"]
    params: list[Any] = [status, int(time.time())]
    if detail:
        sets.append("detail=?")
        params.append(detail)
    params.append(event_id)
    # 只收尾「进行中」的事件：确认线程与对账线程可能同时 finish 同一条事件，
    # 加条件避免后到者把已收尾事件的状态/详情再覆盖一次（如 done 被改回 error）。
    db.execute(
        f"UPDATE events SET {', '.join(sets)} WHERE id=? AND status='running'",
        params,
    )


def update_event(
    event_id: int, *, title: str = "", detail: str = "", kind: str = "", level: str = ""
) -> None:
    """改写一条事件的标题 / 摘要 / 类型 / 级别（如「换班进行中」→「换班完成」），保留原 ts 与进度。"""
    if not event_id:
        return
    sets: list[str] = []
    params: list[Any] = []
    if title:
        sets.append("title=?")
        params.append(title)
    if detail:
        sets.append("detail=?")
        params.append(detail)
    if kind:
        sets.append("kind=?")
        params.append(kind)
    if level:
        sets.append("level=?")
        params.append(level)
    if not sets:
        return
    params.append(event_id)
    db.execute(f"UPDATE events SET {', '.join(sets)} WHERE id=?", params)


def retarget_event(event_id: int, pending_status: str, pending_kind: str) -> None:
    """把一条还在转的事件改成「等另一个目标状态」。

    典型场景：保活拉起事件转到一半，运行窗口关了 —— 它等的 Running 已经没意义，
    应当改等 Stopped（停机到位再收尾），而不是就地写一句「已暂停」了事。

    pending_ts 一起刷新：超时按「开始等这个目标」的时刻算。这条事件可能已经转了
    几小时（机器一直起不来），沿用原来的 ts 会让确认器下一轮直接把新目标判成
    「超时未确认」—— 停机指令刚下发就报失败，过程和结果全丢了。
    """
    if not event_id:
        return
    db.execute(
        "UPDATE events SET pending_status=?, pending_kind=?, pending_ts=? WHERE id=?",
        (pending_status, pending_kind, int(time.time()), event_id),
    )


def running_events(group_id: int, kinds: tuple[str, ...]) -> list[dict[str, Any]]:
    """这个组里还挂着「进行中」的事件（按类型筛）。

    用于防止流程被覆盖后留下一条永远转圈的旧事件。
    """
    if not kinds:
        return []
    placeholders = ",".join("?" * len(kinds))
    rows = db.query(
        f"SELECT * FROM events WHERE group_id=? AND status='running' "
        f"AND kind IN ({placeholders}) ORDER BY id DESC",
        (int(group_id), *kinds),
    )
    return [dict(row) for row in rows]


def list_events(
    limit: int = 200, kind: str = "", level: str = "", group_id: int = 0
) -> list[dict[str, Any]]:
    sql = "SELECT * FROM events WHERE 1=1"
    params: list[Any] = []
    if kind:
        sql += " AND kind=?"
        params.append(kind)
    if level:
        sql += " AND level=?"
        params.append(level)
    if group_id:
        sql += " AND group_id=?"
        params.append(group_id)
    sql += " ORDER BY id DESC LIMIT ?"
    params.append(limit)
    events = [dict(row) for row in db.query(sql, params)]
    for event in events:
        event["progress"] = _parse_progress(event.get("progress"))
    return events


def latest_event_id(kind: str, group_id: int = 0, max_age: int = 3600) -> int:
    """最近一条某类事件的 ID，用来给「已经记过的事件」补一条收尾进度。

    超限停机是两轮完成的：先记「已强制节省停机」，等实例真停稳了下一轮才发报告。
    报告那一步要追加到前一轮那条事件上，这里按类型 + 换班组取最近一条；
    加个时间窗，免得停用很久之后重新超限时写到一条陈年事件上。
    """
    sql = "SELECT id FROM events WHERE kind=? AND ts>=?"
    params: list[Any] = [kind, int(time.time()) - max_age]
    if group_id:
        sql += " AND group_id=?"
        params.append(group_id)
    sql += " ORDER BY id DESC LIMIT 1"
    row = db.query_one(sql, params)
    return int(row["id"]) if row else 0


def latest_server_event(
    server_id: int, kinds: tuple[str, ...], max_age: int = 600
) -> dict[str, Any] | None:
    """某台机器最近一条指定类型的事件，用来把后到的结果补回已收尾的事件。

    单机保活出窗口是两轮完成的：确认器先收尾「单机保活暂停」，巡检下一轮才真正
    下发停机。要更新的是那条已经 done 的事件，`pending_event()` 只找 running 的，
    所以单独给一个按 server + kind 取的查询。max_age 同样防写到陈年事件上。
    """
    if not kinds:
        return None
    placeholders = ",".join("?" for _ in kinds)
    params: list[Any] = [server_id, *kinds, int(time.time()) - max_age]
    row = db.query_one(
        f"SELECT * FROM events WHERE server_id=? AND kind IN ({placeholders}) AND ts>=? "
        "ORDER BY id DESC LIMIT 1",
        tuple(params),
    )
    return dict(row) if row else None


def _parse_progress(raw: str) -> list[dict[str, Any]]:
    if not raw:
        return []
    try:
        data = json.loads(raw)
        return data if isinstance(data, list) else []
    except Exception:
        return []


def prune_events(days: int, sample_days: int = 90) -> None:
    now = int(time.time())
    cutoff = now - days * 86400
    # 还在 running 的事件不删：保活 / 换班事件本来就允许跨天，一台机器持续起不来
    # （长期欠费 / 长期无库存）时，事件可以合法地挂上十几天；按 ts 一刀切会把它
    # 在界面上凭空删掉，「已尝试 N 次」也从 1 重新数。
    db.execute("DELETE FROM events WHERE ts<? AND status<>'running'", (cutoff,))
    # flags 里既有 per-slot 的一次性去重键，也有「已让位」「已熔断」这类长期状态，
    # 统一按 90 天兜底清理，别跟着事件保留期一起删
    db.execute("DELETE FROM flags WHERE created_at<?", (now - max(days, 90) * 86400,))
    # shift_runs 必须留得比「最长班次」久：抢占恢复要靠上一轮 phase 判断，
    # 提前删掉会让重启后的当班被当成新班次，重复推一条换班完成
    db.execute("DELETE FROM shift_runs WHERE updated_at<?", (now - 30 * 86400,))
    # traffic_samples 默认保留 90 天（近 3 个完整 CDT 自然月账期），兼顾月轮班分析与低磁盘占用
    keep_days = max(7, min(int(sample_days), 365))
    db.execute("DELETE FROM traffic_samples WHERE ts<?", (now - keep_days * 86400,))
