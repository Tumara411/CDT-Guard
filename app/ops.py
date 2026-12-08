"""运维增强模块：加密配置备份与恢复、批量实例导入、Prometheus 指标导出。"""

from __future__ import annotations

import base64
import csv
import hashlib
import io
import json
import os
import time
from typing import Any

from cryptography.hazmat.primitives.ciphers.aead import AESGCM

from . import db, ddns, repo, settings

BACKUP_FORMAT = "cdt-guard-backup"
_ACCEPTED_BACKUP_FORMATS = frozenset({BACKUP_FORMAT, "cdt-management-backup"})
BACKUP_VERSION = 1
BACKUP_KDF_ROUNDS = 260_000

# 导出时排除的敏感账号/内部状态键，避免恢复到新环境时锁死当前管理员
_BACKUP_SKIP_SETTINGS = frozenset({"admin_username", "admin_password", "initialized", "session_epoch"})


def _derive_key(passphrase: str, salt: bytes, rounds: int = BACKUP_KDF_ROUNDS) -> bytes:
    return hashlib.pbkdf2_hmac("sha256", passphrase.encode("utf-8"), salt, rounds, dklen=32)


def export_backup(passphrase: str) -> dict[str, Any]:
    """导出使用口令加密（PBKDF2-SHA256 + AES-256-GCM）的全量配置快照。

    包含实例（含明文凭据，在加密载荷内安全传输）、保活、换班组、均衡组、DNS 绑定与系统设置；
    可跨机器、跨不同 master.key 直接恢复。
    """
    pwd = str(passphrase or "")
    if len(pwd) < 8:
        raise ValueError("备份口令至少需要 8 个字符")

    servers_raw = repo.list_servers(decrypt_secret=True)
    servers_out: list[dict[str, Any]] = []
    for s in servers_raw:
        servers_out.append(
            {
                "old_id": int(s["id"]),
                "label": s.get("label") or "",
                "access_key_id": s.get("access_key_id") or "",
                "access_key_secret": s.get("access_key_secret") or "",
                "region_id": s.get("region_id") or "",
                "site": s.get("site") or "china",
                "instance_id": s.get("instance_id") or "",
                "quota_gb": s.get("quota_gb"),
                "threshold_gb": s.get("threshold_gb"),
                "remark": s.get("remark") or "",
                "stop_mode": s.get("stop_mode") or "StopCharging",
                "force_stop": bool(s.get("force_stop")),
                "monitor_node_id": int(s.get("monitor_node_id") or 0),
            }
        )

    keepalives_out = [
        {
            "server_id": int(k["server_id"]),
            "enabled": bool(k.get("enabled")),
            "start_time": k.get("start_time") or "",
            "end_time": k.get("end_time") or "",
            "start_day": int(k.get("start_day") or 0),
            "end_day": int(k.get("end_day") or 0),
        }
        for k in repo.list_keepalives()
    ]

    groups_out = [
        {
            "old_id": int(g["id"]),
            "name": g.get("name") or "",
            "enabled": bool(g.get("enabled")),
            "failover_enabled": bool(g.get("failover_enabled")),
            "cycle": g.get("cycle") or "day",
            "members": [
                {
                    "server_id": int(m["server_id"]),
                    "position": int(m.get("position") or 0),
                    "hours": float(m.get("hours") or 12),
                    "days": int(m.get("days") or 0),
                    "enabled": bool(m.get("enabled", True)),
                    "slot_name": m.get("slot_name") or "",
                    "start_time": m.get("start_time") or "",
                    "end_time": m.get("end_time") or "",
                }
                for m in g.get("members") or []
            ],
        }
        for g in repo.list_groups()
    ]

    balances_out = [
        {
            "old_id": int(g["id"]),
            "name": g.get("name") or "",
            "enabled": bool(g.get("enabled")),
            "failover_enabled": bool(g.get("failover_enabled")),
            "interval_minutes": int(g.get("interval_minutes") or 60),
            "diff_gb": float(g.get("diff_gb") or 10),
            "members": [
                {
                    "server_id": int(m["server_id"]),
                    "position": int(m.get("position") or 0),
                    "off_action": m.get("off_action") or "keep",
                    "enabled": bool(m.get("enabled", True)),
                }
                for m in g.get("members") or []
            ],
        }
        for g in repo.list_balance_groups()
    ]

    dns_out = [
        {
            "record": r["record"],
            "record_type": ddns.normalize_record_type(r.get("record_type")),
            "target_kind": r.get("target_kind") or "",
            "target_id": int(r.get("target_id") or 0),
        }
        for r in repo.list_dns_records()
    ]

    all_settings = repo.get_settings()
    settings_out = {
        k: v for k, v in all_settings.items() if k not in _BACKUP_SKIP_SETTINGS
    }

    plain_payload = {
        "exported_at": int(time.time()),
        "app_version": settings.VERSION,
        "servers": servers_out,
        "keepalives": keepalives_out,
        "groups": groups_out,
        "balances": balances_out,
        "dns_records": dns_out,
        "settings": settings_out,
    }
    raw = json.dumps(plain_payload, ensure_ascii=False).encode("utf-8")
    salt = os.urandom(16)
    nonce = os.urandom(12)
    key = _derive_key(pwd, salt, BACKUP_KDF_ROUNDS)
    ct = AESGCM(key).encrypt(nonce, raw, BACKUP_FORMAT.encode("utf-8"))

    return {
        "format": BACKUP_FORMAT,
        "version": BACKUP_VERSION,
        "created_at": plain_payload["exported_at"],
        "kdf": "pbkdf2_sha256",
        "rounds": BACKUP_KDF_ROUNDS,
        "salt": base64.b64encode(salt).decode("ascii"),
        "nonce": base64.b64encode(nonce).decode("ascii"),
        "ciphertext": base64.b64encode(ct).decode("ascii"),
    }


def import_backup(envelope: dict[str, Any], passphrase: str, mode: str = "merge") -> dict[str, Any]:
    """解密并导入加密备份。mode='merge'（追加合并）或 'replace'（先清空再恢复）。"""
    fmt = envelope.get("format") if isinstance(envelope, dict) else None
    if not isinstance(envelope, dict) or fmt not in _ACCEPTED_BACKUP_FORMATS:
        raise ValueError("备份文件格式无效")
    pwd = str(passphrase or "")
    if not pwd:
        raise ValueError("请输入备份口令")
    if mode not in ("merge", "replace"):
        raise ValueError("恢复模式只能是 merge 或 replace")

    try:
        rounds = int(envelope.get("rounds") or BACKUP_KDF_ROUNDS)
        if not 10_000 <= rounds <= 1_000_000:
            raise ValueError("备份参数异常")
        salt = base64.b64decode(str(envelope["salt"]))
        nonce = base64.b64decode(str(envelope["nonce"]))
        ct = base64.b64decode(str(envelope["ciphertext"]))
        key = _derive_key(pwd, salt, rounds)
        raw = AESGCM(key).decrypt(nonce, ct, str(fmt).encode("utf-8"))
        data = json.loads(raw.decode("utf-8"))
    except ValueError:
        raise
    except Exception as exc:  # noqa: BLE001
        raise ValueError("备份解密失败，请检查口令或文件是否完整") from exc

    if mode == "replace":
        conn = db.connect()
        conn.execute("BEGIN")
        try:
            for tbl in (
                "keepalives",
                "shift_members",
                "shift_runs",
                "shift_groups",
                "balance_members",
                "balance_state",
                "balance_groups",
                "dns_records",
                "traffic_samples",
                "servers",
            ):
                conn.execute(f"DELETE FROM {tbl}")
            conn.execute("COMMIT")
        except Exception:
            conn.execute("ROLLBACK")
            raise

    # 1) 恢复设置（跳过管理员认证相关键）
    settings_in = data.get("settings") or {}
    if isinstance(settings_in, dict):
        safe_settings = {
            str(k): str(v)
            for k, v in settings_in.items()
            if k not in _BACKUP_SKIP_SETTINGS and v is not None
        }
        if safe_settings:
            repo.set_settings(safe_settings)

    # 2) 恢复服务器并建立 old_id -> new_id 映射（合并模式下按 instance_id + access_key_id 复用）
    existing_by_key: dict[tuple[str, str], int] = {
        (str(s.get("access_key_id") or ""), str(s.get("instance_id") or "")): int(s["id"])
        for s in repo.list_servers()
        if s.get("instance_id")
    }
    server_map: dict[int, int] = {}
    servers_restored = 0
    for item in data.get("servers") or []:
        old_id = int(item.get("old_id") or 0)
        key_pair = (str(item.get("access_key_id") or ""), str(item.get("instance_id") or ""))
        payload = {k: v for k, v in item.items() if k != "old_id"}
        if mode == "merge" and key_pair[1] and key_pair in existing_by_key:
            payload["id"] = existing_by_key[key_pair]
        new_id = repo.upsert_server(payload)
        if old_id:
            server_map[old_id] = new_id
        servers_restored += 1

    # 3) 恢复单机保活
    keepalives_restored = 0
    for item in data.get("keepalives") or []:
        sid = server_map.get(int(item.get("server_id") or 0))
        if not sid:
            continue
        repo.add_keepalive(
            sid,
            bool(item.get("enabled", True)),
            start_time=str(item.get("start_time") or ""),
            end_time=str(item.get("end_time") or ""),
            start_day=int(item.get("start_day") or 0),
            end_day=int(item.get("end_day") or 0),
        )
        keepalives_restored += 1

    # 4) 恢复换班组
    group_map: dict[int, int] = {}
    groups_restored = 0
    for item in data.get("groups") or []:
        old_gid = int(item.get("old_id") or 0)
        members = []
        for m in item.get("members") or []:
            sid = server_map.get(int(m.get("server_id") or 0))
            if not sid:
                continue
            members.append({**m, "server_id": sid})
        if not members:
            continue
        new_gid = repo.upsert_group(
            {
                "name": item.get("name") or "换班组",
                "enabled": bool(item.get("enabled", True)),
                "failover_enabled": bool(item.get("failover_enabled", True)),
                "cycle": item.get("cycle") or "day",
                "members": members,
            }
        )
        if old_gid:
            group_map[old_gid] = new_gid
        groups_restored += 1

    # 5) 恢复均衡组
    balance_map: dict[int, int] = {}
    balances_restored = 0
    for item in data.get("balances") or []:
        old_bid = int(item.get("old_id") or 0)
        members = []
        for m in item.get("members") or []:
            sid = server_map.get(int(m.get("server_id") or 0))
            if not sid:
                continue
            members.append({**m, "server_id": sid})
        if len(members) < 2:
            continue
        new_bid = repo.upsert_balance_group(
            {
                "name": item.get("name") or "均衡组",
                "enabled": bool(item.get("enabled", True)),
                "failover_enabled": bool(item.get("failover_enabled", True)),
                "interval_minutes": int(item.get("interval_minutes") or 60),
                "diff_gb": float(item.get("diff_gb") or 10),
                "members": members,
            }
        )
        if old_bid:
            balance_map[old_bid] = new_bid
        balances_restored += 1

    # 6) 恢复 DNS 记录与绑定
    dns_restored = 0
    dns_names: list[str] = []
    for item in data.get("dns_records") or []:
        rec = str(item.get("record") or "").strip()
        if not ddns.is_valid_record(rec):
            continue
        rtype = ddns.normalize_record_type(item.get("record_type"))
        repo.ensure_dns_record(rec, record_type=rtype)
        dns_names.append(rec)
        kind = str(item.get("target_kind") or "")
        old_tid = int(item.get("target_id") or 0)
        new_tid = 0
        if kind == "server":
            new_tid = server_map.get(old_tid, 0)
        elif kind == "group":
            new_tid = group_map.get(old_tid, 0)
        elif kind == "balance":
            new_tid = balance_map.get(old_tid, 0)
        if kind and new_tid:
            repo.bind_dns_record(rec, kind, new_tid)
        dns_restored += 1

    if dns_names:
        cur_records = ddns.records(repo.get_settings())
        merged_names = list(dict.fromkeys([*cur_records, *dns_names]))
        repo.set_settings(
            {
                "ddns_records": json.dumps(merged_names, ensure_ascii=False),
                "ddns_record": merged_names[0],
            }
        )

    return {
        "servers": servers_restored,
        "keepalives": keepalives_restored,
        "groups": groups_restored,
        "balances": balances_restored,
        "dns_records": dns_restored,
        "mode": mode,
    }


def _parse_bool(val: Any) -> bool:
    if isinstance(val, bool):
        return val
    return str(val or "").strip().lower() in ("1", "true", "yes", "on")


def batch_import_servers(payload: dict[str, Any]) -> dict[str, Any]:
    """批量导入服务器实例。支持 payload.items（JSON 列表）或 payload.csv（CSV 文本）。"""
    rows: list[dict[str, Any]] = []
    if isinstance(payload.get("items"), list):
        rows = [item for item in payload["items"] if isinstance(item, dict)]
    elif isinstance(payload.get("csv"), str) and payload["csv"].strip():
        reader = csv.DictReader(io.StringIO(payload["csv"].strip()))
        for row in reader:
            cleaned = {str(k or "").strip(): (v or "").strip() for k, v in row.items() if k}
            if any(cleaned.values()):
                rows.append(cleaned)
    else:
        raise ValueError("请提供 items 数组或 csv 文本")

    if not rows:
        raise ValueError("导入列表为空")
    if len(rows) > 200:
        raise ValueError("单次最多批量导入 200 台实例")

    created: list[dict[str, Any]] = []
    errors: list[dict[str, Any]] = []
    for index, raw in enumerate(rows, start=1):
        try:
            item: dict[str, Any] = {
                "label": raw.get("label") or raw.get("name") or "",
                "access_key_id": raw.get("access_key_id") or raw.get("ak") or "",
                "access_key_secret": raw.get("access_key_secret") or raw.get("sk") or "",
                "region_id": raw.get("region_id") or raw.get("region") or "",
                "instance_id": raw.get("instance_id") or "",
                "site": raw.get("site") or "china",
                "remark": raw.get("remark") or "",
                "stop_mode": raw.get("stop_mode") or "StopCharging",
                "force_stop": _parse_bool(raw.get("force_stop")),
            }
            if raw.get("quota_gb") not in (None, ""):
                item["quota_gb"] = float(raw["quota_gb"])
            if raw.get("threshold_gb") not in (None, ""):
                item["threshold_gb"] = float(raw["threshold_gb"])
            sid = repo.upsert_server(item)
            created.append({"row": index, "id": sid, "label": item["label"] or item["instance_id"]})
        except Exception as exc:  # noqa: BLE001
            errors.append({"row": index, "label": str(raw.get("label") or raw.get("instance_id") or f"第 {index} 行"), "error": str(exc)})

    return {"created": created, "errors": errors, "total": len(rows)}


def _prom_escape(value: str) -> str:
    return str(value).replace("\\", "\\\\").replace('"', '\\"').replace("\n", "\\n")


def render_prometheus_metrics() -> str:
    """导出标准 Prometheus Text Exposition 格式监控指标。"""
    servers = repo.list_servers()
    groups = repo.list_groups()
    balances = repo.list_balance_groups()
    keepalives = repo.list_keepalives()

    lines: list[str] = [
        "# HELP cdt_servers_total Total managed ECS instances.",
        "# TYPE cdt_servers_total gauge",
        f"cdt_servers_total {len(servers)}",
        "# HELP cdt_keepalives_total Total configured single-instance keepalives.",
        "# TYPE cdt_keepalives_total gauge",
        f"cdt_keepalives_total {len(keepalives)}",
        "# HELP cdt_shift_groups_total Total configured shift groups.",
        "# TYPE cdt_shift_groups_total gauge",
        f"cdt_shift_groups_total {len(groups)}",
        "# HELP cdt_balance_groups_total Total configured traffic balance groups.",
        "# TYPE cdt_balance_groups_total gauge",
        f"cdt_balance_groups_total {len(balances)}",
        "# HELP cdt_instance_running Whether the ECS instance is currently Running (1) or not (0).",
        "# TYPE cdt_instance_running gauge",
        "# HELP cdt_instance_traffic_used_gb Current monthly CDT outbound traffic in GB.",
        "# TYPE cdt_instance_traffic_used_gb gauge",
        "# HELP cdt_instance_traffic_quota_gb Configured monthly CDT traffic quota in GB.",
        "# TYPE cdt_instance_traffic_quota_gb gauge",
        "# HELP cdt_instance_traffic_threshold_gb Configured stop threshold in GB.",
        "# TYPE cdt_instance_traffic_threshold_gb gauge",
        "# HELP cdt_instance_monthly_cost Current billing cycle cost.",
        "# TYPE cdt_instance_monthly_cost gauge",
        "# HELP cdt_instance_balance_amount Account available balance.",
        "# TYPE cdt_instance_balance_amount gauge",
    ]

    for s in servers:
        labels = (
            f'id="{int(s["id"])}",'
            f'label="{_prom_escape(s.get("label") or "")}",'
            f'instance_id="{_prom_escape(s.get("instance_id") or "")}",'
            f'region="{_prom_escape(s.get("region_id") or "")}",'
            f'site="{_prom_escape(s.get("site") or "china")}"'
        )
        running = 1 if str(s.get("instance_status") or "") == "Running" else 0
        lines.append(f"cdt_instance_running{{{labels}}} {running}")
        if s.get("traffic_used") is not None:
            lines.append(f"cdt_instance_traffic_used_gb{{{labels}}} {float(s['traffic_used']):.4f}")
        if s.get("quota_gb") is not None:
            lines.append(f"cdt_instance_traffic_quota_gb{{{labels}}} {float(s['quota_gb']):.4f}")
        if s.get("threshold_gb") is not None:
            lines.append(f"cdt_instance_traffic_threshold_gb{{{labels}}} {float(s['threshold_gb']):.4f}")
        cur = _prom_escape(s.get("billing_currency") or "CNY")
        if s.get("monthly_cost") is not None:
            lines.append(f'cdt_instance_monthly_cost{{{labels},currency="{cur}"}} {float(s["monthly_cost"]):.4f}')
        if s.get("balance_amount") is not None:
            lines.append(f'cdt_instance_balance_amount{{{labels},currency="{cur}"}} {float(s["balance_amount"]):.4f}')

    return "\n".join(lines) + "\n"
