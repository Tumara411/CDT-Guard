"""ECS 失联自保保险丝（Dead-Man Local Fuse，零第三方依赖、零 AK/SK 落盘）。"""

from __future__ import annotations

import base64
import re
from typing import Any
from urllib.parse import urlencode, urlparse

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
      - 首次必须至少成功握手 1 次建立权威锚点后才布防，防止手滑填错地址或 Token 误锁机；
      - 1 分钟轻量 cron 检测：纯超时模式遵守用户设定的宽限分钟数，而「达线熔断」在失联满 3 分钟且本地估算撞线时立刻止损；
      - 防恢复误解封：本地保留 PEAK_EST_GB 峰值，阈值熔断后即便管理端重启恢复、云端账单仍滞后，也绝不贸然解封放行，
        直至跨月清零、云端停机、阈值上调或人工 --reset；
      - 防火墙规则自检自愈：若实例重启或 Docker/UFW 重载冲掉链规则，1 分钟内自动补回；
      - 放行 SSH、DNS、内网/Tailscale 与域名解析出的全部 IPv4/IPv6 心跳目标，纯 POSIX sh 兼容 Alpine / Debian / Ubuntu。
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
    if not 3 <= grace <= 1440:
        raise ValueError("失联宽限时间应在 3–1440 分钟之间")
    fast_grace = min(3, grace)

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
# 触发策略：{"失联满 " + str(fast_grace) + " 分钟且本地估算撞线即快熔断（未达线不干预）" if mode == "threshold" else "连续失联满 " + str(grace) + " 分钟直接触发"}
# 保护动作：{"阻断非 SSH 出向（防恢复误解封 · 防火墙重启自愈）" if act == "block_outbound" else ("出向限速 " + rate_str + " Mbps（防恢复误解限）" if act == "rate_limit" else "软停机 poweroff")}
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
FAST_THRESHOLD_GRACE='{fast_grace}'
SSH_PORT='{sport}'
RATE_MBPS='{rate_str}'
STEP_MINUTES='1'

STATE_DIR='/var/lib/cdt-guard-fuse'
STATE_FILE="$STATE_DIR/state.env"
LOCK_FILE="$STATE_DIR/fuse.lock"
GUARD_IP_FILE="$STATE_DIR/guard.ips"
GUARD_IP6_FILE="$STATE_DIR/guard.ips6"
TRIP_FILE="$STATE_DIR/tripped"
TC_FILE="$STATE_DIR/tc_active"
LOG_FILE='/var/log/cdt-guard-fuse.log'

mkdir -p "$STATE_DIR"
chmod 700 "$STATE_DIR" 2>/dev/null || true

# 进程互斥锁：兼容 Alpine BusyBox 与 Debian/Ubuntu util-linux（均支持 -n / -x，不用 -w）
if [ -z "${{CDT_FUSE_LOCKED:-}}" ] && command -v flock >/dev/null 2>&1; then
  CDT_FUSE_LOCKED=1 export CDT_FUSE_LOCKED
  if [ $# -eq 0 ]; then
    exec flock -n "$LOCK_FILE" "$0" || exit 0
  else
    exec flock -x "$LOCK_FILE" "$0" "$@"
  fi
fi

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
    out=$(curl -fsS --connect-timeout 6 --max-time 10 -H "Authorization: Bearer $API_TOKEN" "$1" 2>/dev/null) && {{ printf '%s' "$out"; return 0; }}
    curl -4 -fsS --connect-timeout 6 --max-time 10 -H "Authorization: Bearer $API_TOKEN" "$1" 2>/dev/null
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

json_str() {{
  printf '%s' "$1" | awk -v k="\\"$2\\"" '{{
    i = index($0, k);
    if (!i) exit;
    s = substr($0, i + length(k));
    sub(/^[[:space:]]*:[[:space:]]*"/, "", s);
    j = index(s, "\\"");
    if (j > 1) print substr(s, 1, j - 1);
  }}'
}}

resolve_guard_ips() {{
  case "$GUARD_HOST" in
    *[!0-9.]*)
      ips=''
      if command -v getent >/dev/null 2>&1; then
        ips=$(getent ahostsv4 "$GUARD_HOST" 2>/dev/null | awk '!seen[$1]++ && $1 ~ /^[0-9]+\\.[0-9]+\\.[0-9]+\\.[0-9]+$/ {{print $1; if(++n>=8) exit}}')
      fi
      if [ -z "$ips" ] && command -v nslookup >/dev/null 2>&1; then
        ips=$(nslookup "$GUARD_HOST" 2>/dev/null | awk '/^Address/ && !/127\\.0\\.0\\.1/ {{print $NF}}' | grep -E '^[0-9]+\\.[0-9]+\\.[0-9]+\\.[0-9]+$' | awk '!seen[$0]++{{print; if(++n>=8) exit}}')
      fi
      if [ -n "$ips" ]; then
        printf '%s\\n' "$ips" > "$GUARD_IP_FILE"
        printf '%s\\n' "$ips"
        return 0
      fi
      [ -r "$GUARD_IP_FILE" ] && cat "$GUARD_IP_FILE" 2>/dev/null || true
      ;;
    *)
      printf '%s\\n' "$GUARD_HOST" > "$GUARD_IP_FILE"
      printf '%s\\n' "$GUARD_HOST"
      ;;
  esac
}}

resolve_guard_ips6() {{
  case "$GUARD_HOST" in
    *:*)
      printf '%s\\n' "$GUARD_HOST" > "$GUARD_IP6_FILE"
      printf '%s\\n' "$GUARD_HOST"
      ;;
    *[!0-9.]*)
      ips6=''
      if command -v getent >/dev/null 2>&1; then
        ips6=$(getent ahostsv6 "$GUARD_HOST" 2>/dev/null | awk '!seen[$1]++ && $1 ~ /:/ {{print $1; if(++n>=4) exit}}')
      fi
      if [ -n "$ips6" ]; then
        printf '%s\\n' "$ips6" > "$GUARD_IP6_FILE"
        printf '%s\\n' "$ips6"
        return 0
      fi
      [ -r "$GUARD_IP6_FILE" ] && cat "$GUARD_IP6_FILE" 2>/dev/null || true
      ;;
    *) ;;
  esac
}}

is_fuse_active() {{
  iface="$1"
  case "$ACTION" in
    block_outbound)
      if command -v iptables >/dev/null 2>&1; then
        iptables -C OUTPUT -o "$iface" -j CDT_GUARD_FUSE >/dev/null 2>&1 && return 0
      fi
      if command -v nft >/dev/null 2>&1; then
        nft list table inet cdt_guard_fuse >/dev/null 2>&1 && return 0
      fi
      [ -f "$TC_FILE" ] && return 0
      return 1
      ;;
    rate_limit)
      [ -f "$TC_FILE" ] && command -v tc >/dev/null 2>&1 && tc qdisc show dev "$iface" 2>/dev/null | grep -q 'tbf' && return 0
      return 1
      ;;
    poweroff)
      [ -f "$TRIP_FILE" ] && return 0
      return 1
      ;;
  esac
  return 1
}}

clear_fuse() {{
  iface="$1"
  if command -v iptables >/dev/null 2>&1; then
    while iptables -C OUTPUT -o "$iface" -j CDT_GUARD_FUSE 2>/dev/null; do
      iptables -D OUTPUT -o "$iface" -j CDT_GUARD_FUSE 2>/dev/null || break
    done
    if iptables -L DOCKER-USER >/dev/null 2>&1; then
      while iptables -C DOCKER-USER -o "$iface" -j CDT_GUARD_FUSE 2>/dev/null; do
        iptables -D DOCKER-USER -o "$iface" -j CDT_GUARD_FUSE 2>/dev/null || break
      done
    fi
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
  gips=$(resolve_guard_ips)
  gips6=$(resolve_guard_ips6)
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
    for gip in $gips; do
      [ -n "$gip" ] && iptables -A CDT_GUARD_FUSE -d "$gip" -p tcp --dport "$GUARD_PORT" -j ACCEPT
    done
    iptables -A CDT_GUARD_FUSE -j REJECT --reject-with icmp-admin-prohibited 2>/dev/null || iptables -A CDT_GUARD_FUSE -j DROP
    iptables -I OUTPUT 1 -o "$iface" -j CDT_GUARD_FUSE
    # Docker 容器代理出向走 FORWARD/DOCKER-USER，同步挂载防容器绕过宿主机限流/熔断
    if iptables -L DOCKER-USER >/dev/null 2>&1; then
      iptables -I DOCKER-USER 1 -o "$iface" -j CDT_GUARD_FUSE 2>/dev/null || true
    fi
    if command -v ip6tables >/dev/null 2>&1; then
      ip6tables -N CDT_GUARD_FUSE 2>/dev/null || true
      ip6tables -F CDT_GUARD_FUSE
      ip6tables -A CDT_GUARD_FUSE -p tcp --sport "$SSH_PORT" -j ACCEPT
      ip6tables -A CDT_GUARD_FUSE -p udp --dport 53 -j ACCEPT
      ip6tables -A CDT_GUARD_FUSE -p tcp --dport 53 -j ACCEPT
      ip6tables -A CDT_GUARD_FUSE -p ipv6-icmp -j ACCEPT
      for gip6 in $gips6; do
        [ -n "$gip6" ] && ip6tables -A CDT_GUARD_FUSE -d "$gip6" -p tcp --dport "$GUARD_PORT" -j ACCEPT
      done
      ip6tables -A CDT_GUARD_FUSE -j DROP
      ip6tables -I OUTPUT 1 -o "$iface" -j CDT_GUARD_FUSE
    fi
    date +%s > "$TRIP_FILE"
    log_msg "FUSE_TRIPPED action=block_outbound backend=iptables iface=$iface guard_ips=$(printf '%s' "$gips" | tr '\\n' ',')"
    return 0
  elif command -v nft >/dev/null 2>&1; then
    grules=''
    for gip in $gips; do
      [ -n "$gip" ] && grules="$grules ip daddr $gip tcp dport $GUARD_PORT accept;"
    done
    for gip6 in $gips6; do
      [ -n "$gip6" ] && grules="$grules ip6 daddr $gip6 tcp dport $GUARD_PORT accept;"
    done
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
    $grules
    drop;
  }}
}}
EOF_NFT
    date +%s > "$TRIP_FILE"
    log_msg "FUSE_TRIPPED action=block_outbound backend=nft iface=$iface"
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
  PEAK_EST_GB=0
  LAST_SERVER_CDT_GB=0
  LAST_MONTH=''
  THRESHOLD_GB=0
  LAST_TX_BYTES=0
  OFFLINE_ADDED_BYTES=0
  MISSES=0
  TRIP_REASON=''
  [ -r "$STATE_FILE" ] && . "$STATE_FILE"
}}

save_state() {{
  tmp_state="$STATE_FILE.tmp.$$"
  cat > "$tmp_state" <<EOF_ST
HAS_ANCHOR=$HAS_ANCHOR
ANCHOR_CDT_GB=$ANCHOR_CDT_GB
PEAK_EST_GB=$PEAK_EST_GB
LAST_SERVER_CDT_GB=$LAST_SERVER_CDT_GB
LAST_MONTH='$LAST_MONTH'
THRESHOLD_GB=$THRESHOLD_GB
LAST_TX_BYTES=$LAST_TX_BYTES
OFFLINE_ADDED_BYTES=$OFFLINE_ADDED_BYTES
MISSES=$MISSES
TRIP_REASON='$TRIP_REASON'
EOF_ST
  mv -f "$tmp_state" "$STATE_FILE"
}}

IFACE=$(detect_iface)

case "${{1:-}}" in
  --boot-sync)
    # 开机即刻对齐锚点（消除 0–59s cron 盲窗与旧班次残留自锁）
    load_state
    CUR_TX=$(read_tx_bytes "$IFACE")
    body=$(http_get "$GUARD_URL/api/v1/fuse/heartbeat/$SERVER_ID" || true)
    if printf '%s' "$body" | grep -q '"ok"[[:space:]]*:[[:space:]]*true'; then
      cdt=$(json_num "$body" 'estimated_total_gb')
      [ -z "$cdt" ] && cdt=$(json_num "$body" 'official_cdt_gb')
      thr=$(json_num "$body" 'threshold_gb')
      bmon=$(json_str "$body" 'billing_month')
      cdt=${{cdt:-0}}
      thr=${{thr:-0}}
      resolve_guard_ips >/dev/null 2>&1 || true
      resolve_guard_ips6 >/dev/null 2>&1 || true
      if printf '%s' "$body" | grep -q '"allow_untrap"[[:space:]]*:[[:space:]]*true'; then
        clear_fuse "$IFACE"
        TRIP_REASON=''
        PEAK_EST_GB="$cdt"
      fi
      HAS_ANCHOR=1
      ANCHOR_CDT_GB="$cdt"
      LAST_SERVER_CDT_GB="$cdt"
      [ -n "$bmon" ] && LAST_MONTH="$bmon"
      THRESHOLD_GB="$thr"
      LAST_TX_BYTES="$CUR_TX"
      OFFLINE_ADDED_BYTES=0
      MISSES=0
      save_state
      log_msg "BOOT_SYNC iface=$IFACE cdt=$cdt thr=$thr"
    fi
    exit 0
    ;;
  --reset)
    clear_fuse "$IFACE"
    load_state
    MISSES=0
    OFFLINE_ADDED_BYTES=0
    PEAK_EST_GB="$ANCHOR_CDT_GB"
    TRIP_REASON=''
    LAST_TX_BYTES=$(read_tx_bytes "$IFACE")
    save_state
    log_msg "MANUAL_RESET iface=$IFACE"
    echo "✓ 已解除本地失联保护并重置计数（网卡：$IFACE）"
    exit 0
    ;;
  --status)
    load_state
    tripped='未触发'
    if [ -f "$TRIP_FILE" ] || [ -n "$TRIP_REASON" ]; then
      active='规则生效'
      is_fuse_active "$IFACE" || active='规则缺失待补'
      tripped="已熔断（原因=${{TRIP_REASON:-unknown}} · $active）"
    fi
    fw='缺失（请安装 iptables）'
    command -v iptables >/dev/null 2>&1 && fw='iptables' || {{ command -v nft >/dev/null 2>&1 && fw='nftables'; }}
    [ "$ACTION" = 'rate_limit' ] && command -v tc >/dev/null 2>&1 && fw='tc'
    est_gb=$(awk -v a="$ANCHOR_CDT_GB" -v b="$OFFLINE_ADDED_BYTES" -v p="$PEAK_EST_GB" 'BEGIN{{v=a + b / 1073741824.0; printf "%.2f", (v > p ? v : p)}}')
    echo "网卡：$IFACE | 执行引擎：$fw | 状态：$tripped"
    echo "锚定基准：${{ANCHOR_CDT_GB}} GB | 本地推算峰值：${{est_gb}} GB / 阈值 ${{THRESHOLD_GB}} GB | 连续失联：$((MISSES * STEP_MINUTES)) 分钟（撞线快熔断 ${{FAST_THRESHOLD_GRACE}}m · 超时宽限 ${{GRACE_MINUTES}}m）"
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
      bmon=$(json_str "$body" 'billing_month')
      resolve_guard_ips >/dev/null 2>&1 || true
      resolve_guard_ips6 >/dev/null 2>&1 || true
      HAS_ANCHOR=1
      ANCHOR_CDT_GB=${{cdt:-0}}
      PEAK_EST_GB=${{cdt:-0}}
      LAST_SERVER_CDT_GB=${{cdt:-0}}
      LAST_MONTH="$bmon"
      THRESHOLD_GB=${{thr:-0}}
      LAST_TX_BYTES=$(read_tx_bytes "$IFACE")
      OFFLINE_ADDED_BYTES=0
      MISSES=0
      TRIP_REASON=''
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
  hold=$(json_num "$body" 'hold_remaining')
  bmon=$(json_str "$body" 'billing_month')
  cdt=${{cdt:-0}}
  thr=${{thr:-0}}
  hold=${{hold:-0}}
  resolve_guard_ips >/dev/null 2>&1 || true
  resolve_guard_ips6 >/dev/null 2>&1 || true

  # 1) 跨月清零判定（账期月切换 或 云端自身读数大幅回落；绝不用本地峰值误判）：立刻无条件解封并重置峰值
  IS_MONTH_RESET=0
  if [ -n "$LAST_MONTH" ] && [ -n "$bmon" ] && [ "$bmon" != "$LAST_MONTH" ]; then
    IS_MONTH_RESET=1
  else
    IS_MONTH_RESET=$(awk -v ha="$HAS_ANCHOR" -v old="$LAST_SERVER_CDT_GB" -v cur="$cdt" 'BEGIN{{print (ha == 1 && old > 1.0 && cur < old - 1.0) ? 1 : 0}}')
  fi
  if [ "$IS_MONTH_RESET" = "1" ]; then
    if [ -f "$TRIP_FILE" ] || [ -n "$TRIP_REASON" ]; then
      clear_fuse "$IFACE"
      log_msg "RECOVERED 检测到跨月清零（$LAST_SERVER_CDT_GB -> $cdt GB / $LAST_MONTH -> $bmon），已自动解除本地熔断"
    fi
    HAS_ANCHOR=1
    ANCHOR_CDT_GB="$cdt"
    PEAK_EST_GB="$cdt"
    LAST_SERVER_CDT_GB="$cdt"
    LAST_MONTH="$bmon"
    THRESHOLD_GB="$thr"
    LAST_TX_BYTES="$CUR_TX"
    OFFLINE_ADDED_BYTES=0
    MISSES=0
    TRIP_REASON=''
    save_state
    exit 0
  fi

  # 2) 计算断联期间本地已累计的真实推算总量（防止管理端重启或账单滞后洗掉失联期间跑掉的流量）
  LOCAL_NOW_GB="$cdt"
  if [ "$HAS_ANCHOR" = "1" ] && {{ [ "$MISSES" -gt 0 ] || [ "$TRIP_REASON" = "threshold" ]; }}; then
    STEP_BYTES=$(awk -v cur="$CUR_TX" -v prev="$LAST_TX_BYTES" 'BEGIN{{printf "%.0f", (cur >= prev ? cur - prev : cur)}}')
    LOCAL_NOW_GB=$(awk -v a="$ANCHOR_CDT_GB" -v acc="$OFFLINE_ADDED_BYTES" -v st="$STEP_BYTES" -v p="$PEAK_EST_GB" 'BEGIN{{v=a + (acc + st) / 1073741824.0; printf "%.3f", (v > p ? v : p)}}')
  fi
  MERGED_GB=$(awk -v a="$cdt" -v b="$LOCAL_NOW_GB" 'BEGIN{{printf "%.3f", (a > b ? a : b)}}')

  # 3) 防恢复误解封：若是本地达线触发的熔断，且合并峰值仍 >= 阈值或云端正处于临时锁期，绝不提前放行！
  #    例外：当控制端心跳明确下发 allow_untrap=true（如新班次上线/人工回滚且官方 CDT 安全），
  #    允许主动解除旧班次残留自锁，避免新机或回滚机开机 1 分钟内反杀业务出向流量。
  ALLOW_UNTRAP=0
  printf '%s' "$body" | grep -q '"allow_untrap"[[:space:]]*:[[:space:]]*true' && ALLOW_UNTRAP=1
  if [ "$TRIP_REASON" = "threshold" ] && [ "$ALLOW_UNTRAP" != "1" ]; then
    STILL_OVER=$(awk -v m="$MERGED_GB" -v t="$thr" -v h="$hold" 'BEGIN{{print ((t > 0 && m >= t) || h > 0) ? 1 : 0}}')
    if [ "$STILL_OVER" = "1" ]; then
      if ! is_fuse_active "$IFACE"; then
        log_msg "SELF_HEAL 检测到熔断期防火墙规则丢失，正在立即补回"
        apply_fuse_action "$IFACE"
      fi
      HAS_ANCHOR=1
      ANCHOR_CDT_GB="$MERGED_GB"
      PEAK_EST_GB="$MERGED_GB"
      LAST_SERVER_CDT_GB="$cdt"
      [ -n "$bmon" ] && LAST_MONTH="$bmon"
      THRESHOLD_GB="$thr"
      LAST_TX_BYTES="$CUR_TX"
      OFFLINE_ADDED_BYTES=0
      MISSES=0
      save_state
      log_msg "HOLD_FUSE 管理端已恢复，但本地累计峰值 ${{MERGED_GB}} GB 仍达阈值 ${{thr}} GB，维持阻断待停机/跨月或 --reset"
      exit 0
    fi
  fi

  # 4) 允许安全解封（超时模式恢复 / 用户已调高阈值 / 正常未熔断）
  if [ -f "$TRIP_FILE" ] || [ -n "$TRIP_REASON" ]; then
    clear_fuse "$IFACE"
    log_msg "RECOVERED CDT Guard 重新上线且当前安全（${{MERGED_GB}} / ${{thr}} GB），已自动解除本地熔断"
  fi

  # 若刚从短暂失联恢复（MISSES > 0），保留 MERGED_GB 防止滞后账单抹掉失联流量；稳态心跳直接跟随云端校准值
  NEXT_ANCHOR="$cdt"
  if [ "$MISSES" -gt 0 ]; then
    NEXT_ANCHOR="$MERGED_GB"
  fi
  HAS_ANCHOR=1
  ANCHOR_CDT_GB="$NEXT_ANCHOR"
  PEAK_EST_GB="$NEXT_ANCHOR"
  LAST_SERVER_CDT_GB="$cdt"
  [ -n "$bmon" ] && LAST_MONTH="$bmon"
  THRESHOLD_GB="$thr"
  LAST_TX_BYTES="$CUR_TX"
  OFFLINE_ADDED_BYTES=0
  MISSES=0
  TRIP_REASON=''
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
EST_GB=$(awk -v a="$ANCHOR_CDT_GB" -v b="$OFFLINE_ADDED_BYTES" -v p="$PEAK_EST_GB" 'BEGIN{{v=a + b / 1073741824.0; printf "%.3f", (v > p ? v : p)}}')
PEAK_EST_GB="$EST_GB"
OFFLINE_MIN=$((MISSES * STEP_MINUTES))

SHOULD_TRIP=0
NEW_REASON="$TRIP_REASON"
OVER_THR=$(awk -v est="$EST_GB" -v thr="$THRESHOLD_GB" 'BEGIN{{print (thr > 0 && est >= thr) ? 1 : 0}}')
if [ "$OVER_THR" = "1" ] && [ "$OFFLINE_MIN" -ge "$FAST_THRESHOLD_GRACE" ]; then
  # 撞线快熔断：达线后连续失联满 FAST_THRESHOLD_GRACE（默认 3 分钟）立即止损，不白等 15 分钟
  SHOULD_TRIP=1
  NEW_REASON='threshold'
elif [ "$TRIGGER_MODE" = "timeout" ] && [ "$OFFLINE_MIN" -ge "$GRACE_MINUTES" ]; then
  SHOULD_TRIP=1
  [ -z "$NEW_REASON" ] && NEW_REASON='timeout'
fi

if [ "$SHOULD_TRIP" = "1" ]; then
  TRIP_REASON="$NEW_REASON"
  save_state
  if ! is_fuse_active "$IFACE"; then
    log_msg "TRIP_DECISION reason=$TRIP_REASON mode=$TRIGGER_MODE offline_min=$OFFLINE_MIN est_gb=$EST_GB thr_gb=$THRESHOLD_GB"
    apply_fuse_action "$IFACE"
  fi
else
  save_state
fi
"""

    b64 = base64.b64encode(script.encode("utf-8")).decode("ascii")
    install_cmd = (
        f"mkdir -p /usr/local/bin && printf '%s' '{b64}' | base64 -d > /usr/local/bin/cdt-guard-fuse.sh && "
        "chmod 700 /usr/local/bin/cdt-guard-fuse.sh && "
        "(crontab -l 2>/dev/null | grep -v 'cdt-guard-fuse.sh'; "
        "echo '@reboot sleep 5 && /usr/local/bin/cdt-guard-fuse.sh --boot-sync >/dev/null 2>&1'; "
        "echo '* * * * * /usr/local/bin/cdt-guard-fuse.sh >/dev/null 2>&1') | crontab - && "
        "/usr/local/bin/cdt-guard-fuse.sh --test"
    )
    installer_script = (
        "#!/bin/sh\n"
        "set -eu\n"
        "mkdir -p /usr/local/bin\n"
        "cat <<'__CDT_GUARD_FUSE_EOF__' > /usr/local/bin/cdt-guard-fuse.sh\n"
        f"{script.rstrip()}\n"
        "__CDT_GUARD_FUSE_EOF__\n"
        "chmod 700 /usr/local/bin/cdt-guard-fuse.sh\n"
        "(crontab -l 2>/dev/null | grep -v 'cdt-guard-fuse.sh'; "
        "echo '@reboot sleep 5 && /usr/local/bin/cdt-guard-fuse.sh --boot-sync >/dev/null 2>&1'; "
        "echo '* * * * * /usr/local/bin/cdt-guard-fuse.sh >/dev/null 2>&1') | crontab -\n"
        "/usr/local/bin/cdt-guard-fuse.sh --test\n"
    )
    qparams: dict[str, Any] = {}
    if act != "block_outbound":
        qparams["action"] = act
    if mode != "threshold":
        qparams["trigger_mode"] = mode
    if grace != 15:
        qparams["grace_minutes"] = grace
    if sport != 22:
        qparams["ssh_port"] = sport
    if act == "rate_limit" and rate != 1.0:
        qparams["rate_mbps"] = rate_str
    qstr = f"?{urlencode(qparams)}" if qparams else ""
    short_install_cmd = (
        f'curl -fsSL -H "Authorization: Bearer {tok}" '
        f'"{clean_url}/api/v1/fuse/install/{sid}{qstr}" | sh'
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
        "fast_threshold_grace": fast_grace,
        "ssh_port": sport,
        "rate_mbps": rate,
        "filename": "cdt-guard-fuse.sh",
        "script": script,
        "installer_script": installer_script,
        "short_install_cmd": short_install_cmd,
        "install_cmd": install_cmd,
        "uninstall_cmd": uninstall_cmd,
    }
