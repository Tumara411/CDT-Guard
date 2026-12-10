#!/usr/bin/env bash
# CDT Guard 多 Resolver DNS 收敛 + 负缓存 + 双栈 A/AAAA 裂脑监测
# 用法: ./scripts/redteam/verify_dns_convergence.sh canary-shift.example.com NEW_IPV4 [NEW_IPV6] [AUTH_NS]
set -euo pipefail

DOMAIN="$1"
NEW_V4="$2"
NEW_V6="${3:-}"
AUTH_NS="${4:-$(dig +short NS "$(echo "$DOMAIN" | awk -F. '{print $(NF-1)"."$NF}')" | head -n1)}"

RESOLVERS=("${AUTH_NS}" "1.1.1.1" "8.8.8.8" "223.5.5.5" "119.29.29.29")
declare -A FIRST_SEEN
T0=$(date +%s)
echo "=== DNS Convergence Watch: ${DOMAIN} -> v4=${NEW_V4} v6=${NEW_V6:-none} ==="

for _ in $(seq 1 300); do
  ELAPSED=$(( $(date +%s) - T0 ))
  ALL_OK=1
  LINE=$(printf "[+%03ds]" "$ELAPSED")
  for R in "${RESOLVERS[@]}"; do
    [ -z "$R" ] && continue
    OUT4=$(dig +noall +answer +comments +time=2 +tries=1 "@${R}" "${DOMAIN}" A 2>/dev/null || true)
    RCODE=$(printf '%s' "$OUT4" | awk '/status:/{gsub(",",""); print $6; exit}')
    ANS4=$(printf '%s' "$OUT4" | awk '$4=="A"{print $5; exit}')
    TTL4=$(printf '%s' "$OUT4" | awk '$4=="A"{print $2; exit}')
    TAG="${ANS4:-EMPTY}(ttl=${TTL4:-?})"
    if [ "${RCODE:-}" != "NOERROR" ]; then
      TAG="NEG_CACHE_RISK:${RCODE:-TIMEOUT}"
      ALL_OK=0
    elif [ "$ANS4" = "$NEW_V4" ]; then
      [ -z "${FIRST_SEEN[$R]:-}" ] && FIRST_SEEN[$R]="$ELAPSED"
    else
      ALL_OK=0
    fi
    if [ -n "$NEW_V6" ]; then
      ANS6=$(dig +short +time=2 +tries=1 "@${R}" "${DOMAIN}" AAAA 2>/dev/null | head -n1 || true)
      if [ "$ANS4" = "$NEW_V4" ] && [ "$ANS6" != "$NEW_V6" ]; then
        TAG="${TAG}|SPLIT_V6:${ANS6:-EMPTY}"
        ALL_OK=0
      fi
    fi
    LINE="${LINE} ${R}=${TAG}"
  done
  echo "$LINE"
  [ "$ALL_OK" -eq 1 ] && [ "$ELAPSED" -ge 30 ] && break
  sleep 1
done

echo "=== First Convergence Seconds ==="
for R in "${!FIRST_SEEN[@]}"; do
  echo "  ${R}: ${FIRST_SEEN[$R]}s"
done
