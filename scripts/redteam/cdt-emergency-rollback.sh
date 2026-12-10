#!/usr/bin/env bash
# CDT Guard 秒级一键应急回滚脚本（优先走原生原子回滚 API；失败可一键直打 Cloudflare 逃生）
# 用法:
#   GUARD_URL="https://guard.example.com" GUARD_USER="admin" GUARD_PASS="***" \
#   GROUP_ID=1 OLD_SERVER_ID=1 ./scripts/redteam/cdt-emergency-rollback.sh
#
# 控制机失联直打 Cloudflare 逃生用法:
#   CF_ESCAPE=1 CF_ZONE_ID="..." CF_RECORD_ID="..." CF_TOKEN="..." DOMAIN="proxy.example.com" OLD_IP="1.2.3.4" \
#   ./scripts/redteam/cdt-emergency-rollback.sh
set -euo pipefail

if [ "${CF_ESCAPE:-0}" = "1" ]; then
  echo "[ESCAPE] 绕过 CDT Guard，直接回写 Cloudflare DNS -> ${OLD_IP}..."
  curl -fsS -X PATCH "https://api.cloudflare.com/client/v4/zones/${CF_ZONE_ID}/dns_records/${CF_RECORD_ID}" \
    -H "Authorization: Bearer ${CF_TOKEN}" \
    -H "Content-Type: application/json" \
    --data "{\"type\":\"A\",\"name\":\"${DOMAIN}\",\"content\":\"${OLD_IP}\",\"ttl\":${CF_TTL:-60},\"proxied\":${CF_PROXIED:-false}}"
  echo ""
  exit 0
fi

COOKIE_JAR=$(mktemp)
trap 'rm -f "$COOKIE_JAR"' EXIT

echo "[1/2] 登录 CDT Guard 获取管理员会话与 CSRF..."
curl -fsS -c "$COOKIE_JAR" -H "Content-Type: application/json" \
  -d "{\"username\":\"${GUARD_USER}\",\"password\":\"${GUARD_PASS}\"}" \
  "${GUARD_URL}/api/v1/auth/login" >/dev/null

CSRF=$(awk '$6=="cdt_mgmt_csrf"{print $7}' "$COOKIE_JAR")
[ -n "$CSRF" ] || { echo "ERROR: 未获取到 cdt_mgmt_csrf"; exit 1; }

echo "[2/2] 调用原生原子回滚接口 POST /api/v1/groups/${GROUP_ID}/rollback..."
BODY="{\"target_server_id\":${OLD_SERVER_ID:-0},\"quarantine_minutes\":${QUARANTINE_MIN:-120},\"reason\":\"emergency_script_rollback\"}"
curl -fsS -b "$COOKIE_JAR" \
  -H "Content-Type: application/json" \
  -H "X-CDT-CSRF: ${CSRF}" \
  -X POST "${GUARD_URL}/api/v1/groups/${GROUP_ID}/rollback" \
  -d "$BODY"
echo ""
