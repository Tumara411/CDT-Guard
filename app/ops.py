"""运维增强模块：加密配置备份与恢复、批量实例导入、Prometheus 指标导出。"""

from __future__ import annotations

import base64
import csv
import hashlib
import io
import json
import os
import re
import time
from typing import Any
from urllib.parse import urlparse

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


# --------------------------------------------------------------------------
# ECS 失联自保保险丝（Dead-Man Local Fuse，#2 死人开关 + #3 本地兜底合一）
# --------------------------------------------------------------------------

_FUSE_ACTIONS = ("block_outbound", "rate_limit", "poweroff")
_FUSE_TRIGGER_MODES = ("threshold", "timeout")
_SAFE_TOKEN_RE = re.compile(r"^[A-Za-z0-9._-]{4,128}$")
_UNSAFE_URL_RE = re.compile(r"""[\s'"`$;|&<>\\]""")


def _validate_fuse_url(raw: str) -> tuple[str, str, int]:
    """校验面板地址并提取 (clean_url, host, port)，杜绝 Shell 注入。"""
    url = str(raw or "").strip().rstrip("/")
    if not url or _UNSAFE_URL_RE.search(url):
        raise ValueError("CDT Guard 地址包含非法字符或空格")
    parsed = urlparse(url)
    if parsed.scheme not in ("http", "https") or not parsed.hostname:
        raise ValueError("CDT Guard 地址必须以 http:// 或 https:// 开头并包含主机名")
    host = parsed.hostname
    if _UNSAFE_URL_RE.search(host):
        raise ValueError("主机名包含非法字符")
    port = parsed.port or (443 if parsed.scheme == "https" else 80)
    if not 1 <= port <= 65535:
        raise ValueError("端口号无效")
    return url, host, port


def build_fuse_script(
    server: dict[str, Any],
    *,
    guard_url: str,
    api_token: str = "",
    action: str = "block_outbound",
    trigger_mode: str = "threshold",
    grace_minutes: int = 15,
    ssh_port: int = 22,
    rate_mbps: float = 1.0,
) -> dict[str, Any]:
    """生成纯 POSIX sh 的 ECS 失联自保保险丝脚本与一键安装/卸载命令。

    核心安全护栏：
      - 零阿里云 AK/SK 落盘，仅使用 CDT Guard 只读 API Token 轮询 /api/v1/fuse/heartbeat/{id}；
      - 首次必须至少成功握手 1 次建立官方 CDT 锚点后才布防，防止手滑填错地址或 Token 误锁机；
      - 阻断非 SSH 出向时强制放行 SSH 回包、DNS、私网/Tailscale 与 CDT Guard 心跳目标，
        使用独立链 CDT_GUARD_FUSE（或独立 nftables 表），CDT Guard 恢复上线即自动解封自愈；
      - 纯 POSIX sh + cron（每 3 分钟），兼容 Alpine Linux (BusyBox) 与 Debian / Ubuntu / CentOS。
    """
    clean_url, host, port = _validate_fuse_url(guard_url)
    act = str(action or "block_outbound").strip()
    if act not in _FUSE_ACTIONS:
        raise ValueError("熔断动作仅支持 block_outbound / rate_limit / poweroff")
    mode = str(trigger_mode or "threshold").strip()
    if mode not in _FUSE_TRIGGER_MODES:
        raise ValueError("触发策略仅支持 threshold / timeout")

    try:
        grace = int(grace_minutes)
    except (TypeError, ValueError):
        raise ValueError("失联宽限分钟数必须是整数") from None
    if not 6 <= grace <= 1440:
        raise ValueError("失联宽限时间应在 6–1440 分钟之间")

    try:
        sport = int(ssh_port)
    except (TypeError, ValueError):
        raise ValueError("SSH 端口必须是整数") from None
    if not 1 <= sport <= 65535:
        raise ValueError("SSH 端口应在 1–65535 之间")

    try:
        rate = round(float(rate_mbps), 2)
    except (TypeError, ValueError):
        raise ValueError("限速值必须是数字") from None
    if not 0.2 <= rate <= 100.0:
        raise ValueError("限速值应在 0.2–100 Mbps 之间")

    tok = str(api_token or "").strip()
    if tok:
        if not _SAFE_TOKEN_RE.match(tok):
            raise ValueError("API Token 格式不正确（仅允许字母、数字与 ._-）")
    else:
        tok = "YOUR_READONLY_TOKEN"

    sid = int(server["id"])
    label_safe = re.sub(r"[\r\n'\"`$\\]", "", str(server.get("label") or f"ECS-{sid}")).strip() or f"ECS-{sid}"
    rate_str = f"{rate:g}"

    script = f"""#!/bin/sh
# CDT Guard ECS 失联自保保险丝（Dead-Man Local Fuse）
# 目标实例：{label_safe} (server_id={sid})
# 默认策略：{"失联满 " + str(grace) + " 分钟且估算流量撞上官方停机阈值" if mode == "threshold" else "连续失联满 " + str(grace) + " 分钟直接触发"}
# 保护动作：{"阻断非 SSH 出向（恢复自动解封）" if act == "block_outbound" else ("出向限速 " + rate_str + " Mbps（恢复自动解限）" if act == "rate_limit" else "软停机 poweroff")}
# 手动运维：--test（立刻测试心跳） | --status（查看状态） | --reset（立刻解封/解限）
set -u

GUARD_URL='{clean_url}'
GUARD_HOST='{host}'
GUARD_PORT='{port}'
API_TOKEN='{tok}'
SERVER_ID='{sid}'
ACTION='{act}'
TRIGGER_MODE='{mode}'
GRACE_MINUTES='{grace}'
SSH_PORT='{sport}'
RATE_MBPS='{rate_str}'
STEP_MINUTES='3'

STATE_DIR='/var/lib/cdt-guard-fuse'
STATE_FILE="$STATE_DIR/state.env"
GUARD_IP_FILE="$STATE_DIR/guard.ip"
TRIP_FILE="$STATE_DIR/tripped"
TC_FILE="$STATE_DIR/tc_active"
LOG_FILE='/var/log/cdt-guard-fuse.log'

mkdir -p "$STATE_DIR"
chmod 700 "$STATE_DIR" 2>/dev/null || true

log_msg() {{
  ts=$(date '+%Y-%m-%d %H:%M:%S' 2>/dev/null || echo 'now')
  printf '%s %s\\n' "$ts" "$1" >> "$LOG_FILE" 2>/dev/null || true
  if [ -f "$LOG_FILE" ]; then
    lines=$(wc -l < "$LOG_FILE" 2>/dev/null || echo 0)
    if [ "$lines" -gt 400 ] 2>/dev/null; then
      tail -n 200 "$LOG_FILE" > "$LOG_FILE.tmp" 2>/dev/null && mv "$LOG_FILE.tmp" "$LOG_FILE" 2>/dev/null || true
    fi
  fi
}}

detect_iface() {{
  dev=''
  if command -v ip >/dev/null 2>&1; then
    dev=$(ip route show default 2>/dev/null | awk '{{for(i=1;i<=NF;i++) if($i=="dev"){{print $(i+1); exit}}}}')
  fi
  if [ -z "$dev" ] && [ -r /proc/net/route ]; then
    dev=$(awk '$2=="00000000"{{print $1; exit}}' /proc/net/route 2>/dev/null)
  fi
  [ -n "$dev" ] && printf '%s' "$dev" || printf '%s' 'eth0'
}}

read_tx_bytes() {{
  f="/sys/class/net/$1/statistics/tx_bytes"
  if [ -r "$f" ]; then
    cat "$f" 2>/dev/null || echo 0
  else
    echo 0
  fi
}}

http_get() {{
  if command -v curl >/dev/null 2>&1; then
    curl -fsS --connect-timeout 6 --max-time 10 -H "Authorization: Bearer $API_TOKEN" "$1" 2>/dev/null
  elif command -v wget >/dev/null 2>&1; then
    wget -qO- -T 10 --header="Authorization: Bearer $API_TOKEN" "$1" 2>/dev/null
  else
    return 127
  fi
}}

json_num() {{
  printf '%s' "$1" | awk -v k="\\"$2\\"" '{{
    i = index($0, k);
    if (!i) exit;
    s = substr($0, i + length(k));
    sub(/^[[:space:]]*:[[:space:]]*/, "", s);
    if (match(s, /^-?[0-9]+(\\.[0-9]+)?/)) print substr(s, RSTART, RLENGTH);
  }}'
}}

resolve_guard_ip() {{
  case "$GUARD_HOST" in
    *[!0-9.]*)
      ip4=''
      if command -v getent >/dev/null 2>&1; then
        ip4=$(getent ahostsv4 "$GUARD_HOST" 2>/dev/null | awk 'NR==1{{print $1}}')
      fi
      if [ -z "$ip4" ] && command -v nslookup >/dev/null 2>&1; then
        ip4=$(nslookup "$GUARD_HOST" 2>/dev/null | awk '/^Address/{{a=$NF}} END{{print a}}' | grep -E '^[0-9]+\\.[0-9]+\\.[0-9]+\\.[0-9]+$' | head -n 1)
      fi
      if [ -n "$ip4" ]; then
        printf '%s\\n' "$ip4" > "$GUARD_IP_FILE"
        printf '%s' "$ip4"
        return 0
      fi
      [ -r "$GUARD_IP_FILE" ] && cat "$GUARD_IP_FILE" 2>/dev/null || true
      ;;
    *)
      printf '%s\\n' "$GUARD_HOST" > "$GUARD_IP_FILE"
      printf '%s' "$GUARD_HOST"
      ;;
  esac
}}

clear_fuse() {{
  iface="$1"
  if command -v iptables >/dev/null 2>&1; then
    while iptables -C OUTPUT -o "$iface" -j CDT_GUARD_FUSE 2>/dev/null; do
      iptables -D OUTPUT -o "$iface" -j CDT_GUARD_FUSE 2>/dev/null || break
    done
    iptables -F CDT_GUARD_FUSE 2>/dev/null || true
    iptables -X CDT_GUARD_FUSE 2>/dev/null || true
  fi
  if command -v ip6tables >/dev/null 2>&1; then
    while ip6tables -C OUTPUT -o "$iface" -j CDT_GUARD_FUSE 2>/dev/null; do
      ip6tables -D OUTPUT -o "$iface" -j CDT_GUARD_FUSE 2>/dev/null || break
    done
    ip6tables -F CDT_GUARD_FUSE 2>/dev/null || true
    ip6tables -X CDT_GUARD_FUSE 2>/dev/null || true
  fi
  if command -v nft >/dev/null 2>&1; then
    nft delete table inet cdt_guard_fuse 2>/dev/null || true
  fi
  if command -v tc >/dev/null 2>&1 && [ -f "$TC_FILE" ]; then
    tc qdisc del dev "$iface" root 2>/dev/null || true
    rm -f "$TC_FILE"
  fi
  rm -f "$TRIP_FILE"
}}

apply_block_outbound() {{
  iface="$1"
  clear_fuse "$iface"
  gip=$(resolve_guard_ip)
  if command -v iptables >/dev/null 2>&1; then
    iptables -N CDT_GUARD_FUSE 2>/dev/null || true
    iptables -F CDT_GUARD_FUSE
    iptables -A CDT_GUARD_FUSE -p tcp --sport "$SSH_PORT" -j ACCEPT
    iptables -A CDT_GUARD_FUSE -p udp --dport 53 -j ACCEPT
    iptables -A CDT_GUARD_FUSE -p tcp --dport 53 -j ACCEPT
    iptables -A CDT_GUARD_FUSE -p icmp -j ACCEPT
    iptables -A CDT_GUARD_FUSE -d 10.0.0.0/8 -j ACCEPT
    iptables -A CDT_GUARD_FUSE -d 172.16.0.0/12 -j ACCEPT
    iptables -A CDT_GUARD_FUSE -d 192.168.0.0/16 -j ACCEPT
    iptables -A CDT_GUARD_FUSE -d 100.64.0.0/10 -j ACCEPT
    case "$GUARD_HOST" in
      100.*)
        iptables -A CDT_GUARD_FUSE -p udp --sport 41641 -j ACCEPT
        iptables -A CDT_GUARD_FUSE -p udp --dport 41641 -j ACCEPT
        ;;
    esac
    if [ -n "$gip" ]; then
      iptables -A CDT_GUARD_FUSE -d "$gip" -p tcp --dport "$GUARD_PORT" -j ACCEPT
    fi
    iptables -A CDT_GUARD_FUSE -j REJECT --reject-with icmp-admin-prohibited 2>/dev/null || iptables -A CDT_GUARD_FUSE -j DROP
    iptables -I OUTPUT 1 -o "$iface" -j CDT_GUARD_FUSE
    if command -v ip6tables >/dev/null 2>&1; then
      ip6tables -N CDT_GUARD_FUSE 2>/dev/null || true
      ip6tables -F CDT_GUARD_FUSE
      ip6tables -A CDT_GUARD_FUSE -p tcp --sport "$SSH_PORT" -j ACCEPT
      ip6tables -A CDT_GUARD_FUSE -p udp --dport 53 -j ACCEPT
      ip6tables -A CDT_GUARD_FUSE -p tcp --dport 53 -j ACCEPT
      ip6tables -A CDT_GUARD_FUSE -p ipv6-icmp -j ACCEPT
      ip6tables -A CDT_GUARD_FUSE -j DROP
      ip6tables -I OUTPUT 1 -o "$iface" -j CDT_GUARD_FUSE
    fi
    date +%s > "$TRIP_FILE"
    log_msg "FUSE_TRIPPED action=block_outbound backend=iptables iface=$iface guard_ip=$gip"
    return 0
  elif command -v nft >/dev/null 2>&1; then
    grule=''
    [ -n "$gip" ] && grule="ip daddr $gip tcp dport $GUARD_PORT accept;"
    tsrule=''
    case "$GUARD_HOST" in
      100.*) tsrule='udp sport 41641 accept; udp dport 41641 accept;' ;;
    esac
    nft -f - <<EOF_NFT
table inet cdt_guard_fuse {{
  chain output {{
    type filter hook output priority 0; policy accept;
    oifname != "$iface" accept;
    tcp sport $SSH_PORT accept;
    udp dport 53 accept;
    tcp dport 53 accept;
    ip protocol icmp accept;
    ip6 nexthdr icmpv6 accept;
    ip daddr {{ 10.0.0.0/8, 172.16.0.0/12, 192.168.0.0/16, 100.64.0.0/10 }} accept;
    $tsrule
    $grule
    drop;
  }}
}}
EOF_NFT
    date +%s > "$TRIP_FILE"
    log_msg "FUSE_TRIPPED action=block_outbound backend=nft iface=$iface guard_ip=$gip"
    return 0
  elif command -v tc >/dev/null 2>&1; then
    log_msg "WARN iptables/nft 不可用，降级为 tc 限速保护"
    apply_rate_limit "$iface"
    return $?
  else
    log_msg "ERROR 缺少 iptables/nft/tc，无法阻断非 SSH 出向（Alpine 请装 apk add iptables，Debian 请装 apt install -y iptables）"
    return 1
  fi
}}

apply_rate_limit() {{
  iface="$1"
  if command -v tc >/dev/null 2>&1; then
    tc qdisc replace dev "$iface" root tbf rate "${{RATE_MBPS}}mbit" burst 32kbit latency 400ms
    touch "$TC_FILE"
    date +%s > "$TRIP_FILE"
    log_msg "FUSE_TRIPPED action=rate_limit rate=${{RATE_MBPS}}mbit iface=$iface"
    return 0
  fi
  log_msg "ERROR 缺少 tc 命令（Alpine: apk add iproute2-tc；Debian/Ubuntu: apt install -y iproute2）"
  return 1
}}

apply_fuse_action() {{
  iface="$1"
  case "$ACTION" in
    block_outbound) apply_block_outbound "$iface" ;;
    rate_limit) apply_rate_limit "$iface" ;;
    poweroff)
      date +%s > "$TRIP_FILE"
      log_msg "FUSE_TRIPPED action=poweroff"
      sync 2>/dev/null || true
      poweroff 2>/dev/null || shutdown -h now 2>/dev/null || true
      ;;
  esac
}}

load_state() {{
  HAS_ANCHOR=0
  ANCHOR_CDT_GB=0
  THRESHOLD_GB=0
  LAST_TX_BYTES=0
  OFFLINE_ADDED_BYTES=0
  MISSES=0
  [ -r "$STATE_FILE" ] && . "$STATE_FILE"
}}

save_state() {{
  cat > "$STATE_FILE" <<EOF_ST
HAS_ANCHOR=$HAS_ANCHOR
ANCHOR_CDT_GB=$ANCHOR_CDT_GB
THRESHOLD_GB=$THRESHOLD_GB
LAST_TX_BYTES=$LAST_TX_BYTES
OFFLINE_ADDED_BYTES=$OFFLINE_ADDED_BYTES
MISSES=$MISSES
EOF_ST
}}

IFACE=$(detect_iface)

case "${{1:-}}" in
  --reset)
    clear_fuse "$IFACE"
    load_state
    MISSES=0
    OFFLINE_ADDED_BYTES=0
    LAST_TX_BYTES=$(read_tx_bytes "$IFACE")
    save_state
    log_msg "MANUAL_RESET iface=$IFACE"
    echo "✓ 已解除本地失联保护并重置计数（网卡：$IFACE）"
    exit 0
    ;;
  --status)
    load_state
    tripped='未触发'
    [ -f "$TRIP_FILE" ] && tripped="已熔断（$(cat "$TRIP_FILE" 2>/dev/null)）"
    fw='缺失（请安装 iptables）'
    command -v iptables >/dev/null 2>&1 && fw='iptables' || {{ command -v nft >/dev/null 2>&1 && fw='nftables'; }}
    [ "$ACTION" = 'rate_limit' ] && command -v tc >/dev/null 2>&1 && fw='tc'
    est_gb=$(awk -v a="$ANCHOR_CDT_GB" -v b="$OFFLINE_ADDED_BYTES" 'BEGIN{{printf "%.2f", a + b / 1073741824.0}}')
    echo "网卡：$IFACE | 执行引擎：$fw | 状态：$tripped"
    echo "锚定官方 CDT：${{ANCHOR_CDT_GB}} GB | 失联估算总计：${{est_gb}} GB / 阈值 ${{THRESHOLD_GB}} GB | 连续失联：$((MISSES * STEP_MINUTES)) 分钟（宽限 ${{GRACE_MINUTES}} 分钟）"
    exit 0
    ;;
  --test)
    fw='未检测到 iptables/nft'
    command -v iptables >/dev/null 2>&1 && fw='iptables' || {{ command -v nft >/dev/null 2>&1 && fw='nftables'; }}
    [ "$ACTION" = 'rate_limit' ] && {{ command -v tc >/dev/null 2>&1 && fw='tc' || fw='未检测到 tc'; }}
    body=$(http_get "$GUARD_URL/api/v1/fuse/heartbeat/$SERVER_ID" || true)
    if printf '%s' "$body" | grep -q '"ok"[[:space:]]*:[[:space:]]*true'; then
      cdt=$(json_num "$body" 'estimated_total_gb')
      [ -z "$cdt" ] && cdt=$(json_num "$body" 'official_cdt_gb')
      thr=$(json_num "$body" 'threshold_gb')
      resolve_guard_ip >/dev/null 2>&1 || true
      HAS_ANCHOR=1
      ANCHOR_CDT_GB=${{cdt:-0}}
      THRESHOLD_GB=${{thr:-0}}
      LAST_TX_BYTES=$(read_tx_bytes "$IFACE")
      OFFLINE_ADDED_BYTES=0
      MISSES=0
      save_state
      echo "✓ 心跳成功并已锚定：网卡=$IFACE · 引擎=$fw · 当前=${{ANCHOR_CDT_GB}} GB / 阈值=${{THRESHOLD_GB}} GB"
      exit 0
    else
      echo "✗ 心跳失败：请检查地址（$GUARD_URL）与只读 API Token 是否正确（当前网卡=$IFACE · 引擎=$fw）"
      exit 1
    fi
    ;;
esac

load_state
CUR_TX=$(read_tx_bytes "$IFACE")
body=$(http_get "$GUARD_URL/api/v1/fuse/heartbeat/$SERVER_ID" || true)

if printf '%s' "$body" | grep -q '"ok"[[:space:]]*:[[:space:]]*true'; then
  cdt=$(json_num "$body" 'estimated_total_gb')
  [ -z "$cdt" ] && cdt=$(json_num "$body" 'official_cdt_gb')
  thr=$(json_num "$body" 'threshold_gb')
  resolve_guard_ip >/dev/null 2>&1 || true
  if [ -f "$TRIP_FILE" ]; then
    clear_fuse "$IFACE"
    log_msg "RECOVERED CDT Guard 重新上线，已自动解除本地熔断并交还控制权"
  fi
  HAS_ANCHOR=1
  ANCHOR_CDT_GB=${{cdt:-0}}
  THRESHOLD_GB=${{thr:-0}}
  LAST_TX_BYTES="$CUR_TX"
  OFFLINE_ADDED_BYTES=0
  MISSES=0
  save_state
  exit 0
fi

# 首次尚未成功握手建立锚点前绝不误触发，防止配置手滑锁机
if [ "$HAS_ANCHOR" != "1" ]; then
  log_msg "WARN 尚未建立初始官方锚点，本次心跳失败暂不布防（请运行 --test 核查配置）"
  exit 0
fi

MISSES=$((MISSES + 1))
STEP_BYTES=$(awk -v cur="$CUR_TX" -v prev="$LAST_TX_BYTES" 'BEGIN{{printf "%.0f", (cur >= prev ? cur - prev : cur)}}')
OFFLINE_ADDED_BYTES=$(awk -v acc="$OFFLINE_ADDED_BYTES" -v st="$STEP_BYTES" 'BEGIN{{printf "%.0f", acc + st}}')
LAST_TX_BYTES="$CUR_TX"
EST_GB=$(awk -v a="$ANCHOR_CDT_GB" -v b="$OFFLINE_ADDED_BYTES" 'BEGIN{{printf "%.3f", a + b / 1073741824.0}}')
OFFLINE_MIN=$((MISSES * STEP_MINUTES))
save_state

if [ "$OFFLINE_MIN" -lt "$GRACE_MINUTES" ]; then
  exit 0
fi

SHOULD_TRIP=0
if [ "$TRIGGER_MODE" = "timeout" ]; then
  SHOULD_TRIP=1
else
  SHOULD_TRIP=$(awk -v est="$EST_GB" -v thr="$THRESHOLD_GB" 'BEGIN{{print (thr > 0 && est >= thr) ? 1 : 0}}')
fi

if [ "$SHOULD_TRIP" = "1" ] && [ ! -f "$TRIP_FILE" ]; then
  log_msg "TRIP_DECISION mode=$TRIGGER_MODE offline_min=$OFFLINE_MIN est_gb=$EST_GB thr_gb=$THRESHOLD_GB"
  apply_fuse_action "$IFACE"
fi
"""

    b64 = base64.b64encode(script.encode("utf-8")).decode("ascii")
    install_cmd = (
        f"mkdir -p /usr/local/bin && printf '%s' '{b64}' | base64 -d > /usr/local/bin/cdt-guard-fuse.sh && "
        "chmod 700 /usr/local/bin/cdt-guard-fuse.sh && "
        "(crontab -l 2>/dev/null | grep -v 'cdt-guard-fuse.sh'; "
        "echo '*/3 * * * * /usr/local/bin/cdt-guard-fuse.sh >/dev/null 2>&1') | crontab - && "
        "/usr/local/bin/cdt-guard-fuse.sh --test"
    )
    uninstall_cmd = (
        "([ -x /usr/local/bin/cdt-guard-fuse.sh ] && /usr/local/bin/cdt-guard-fuse.sh --reset || true) && "
        "((crontab -l 2>/dev/null | grep -v 'cdt-guard-fuse.sh' || true) | crontab - 2>/dev/null || true) && "
        "rm -rf /usr/local/bin/cdt-guard-fuse.sh /var/lib/cdt-guard-fuse /var/log/cdt-guard-fuse.log"
    )
    return {
        "server_id": sid,
        "label": label_safe,
        "action": act,
        "trigger_mode": mode,
        "grace_minutes": grace,
        "ssh_port": sport,
        "rate_mbps": rate,
        "filename": "cdt-guard-fuse.sh",
        "script": script,
        "install_cmd": install_cmd,
        "uninstall_cmd": uninstall_cmd,
    }
