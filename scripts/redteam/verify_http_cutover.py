#!/usr/bin/env python3
"""CDT Guard 红队持续并发验收：Keep-Alive 连接池 + 强制短连接双模压测（零第三方依赖）。

用法示例（覆盖切前 60s + 切换过程 + 切后 180s = 6,000 样本，可真实检出 0.1% 级丢包与 RST）：
  python3 scripts/redteam/verify_http_cutover.py \
    --url https://canary-shift.example.com/healthz \
    --duration 300 --rps 20 --max-err-pct 0.1
"""

from __future__ import annotations

import argparse
import collections
import http.client
import socket
import ssl
import statistics
import sys
import threading
import time
from urllib.parse import urlparse


def parse_args() -> argparse.Namespace:
    p = argparse.ArgumentParser(description="CDT Red-Team Keep-Alive + Fresh HTTP Cutover Verifier")
    p.add_argument("--url", required=True, help="目标 URL（建议先用灰度影子域名）")
    p.add_argument("--duration", type=int, default=300, help="总压测秒数（建议 ≥300s 覆盖完整 Drain）")
    p.add_argument("--rps", type=int, default=20, help="目标总 RPS（一半 Keep-Alive，一半短连接）")
    p.add_argument("--timeout", type=float, default=3.0, help="单次请求超时秒数")
    p.add_argument("--max-err-pct", type=float, default=0.1, help="放行错误率红线（%）")
    p.add_argument("--max-blackout", type=int, default=0, help="允许的最长连续全错黑洞秒数")
    p.add_argument("--insecure", action="store_true", help="忽略自签名 TLS 证书校验")
    return p.parse_args()


def main() -> None:
    args = parse_args()
    u = urlparse(args.url)
    is_tls = u.scheme == "https"
    host = u.hostname or ""
    port = u.port or (443 if is_tls else 80)
    path = (u.path or "/") + (f"?{u.query}" if u.query else "")
    ctx = ssl.create_default_context() if is_tls else None
    if ctx is not None and args.insecure:
        ctx.check_hostname = False
        ctx.verify_mode = ssl.CERT_NONE

    lock = threading.Lock()
    stats: collections.Counter[str] = collections.Counter()
    latencies: list[float] = []
    sec_buckets: dict[int, collections.Counter[str]] = collections.defaultdict(collections.Counter)
    nodes_seen: collections.Counter[str] = collections.Counter()
    stop_at = time.monotonic() + args.duration

    def classify_exc(e: Exception) -> str:
        s = f"{type(e).__name__}: {e}".lower()
        if isinstance(e, socket.gaierror) or "name or service" in s:
            return "DNS_ERR"
        if isinstance(e, (TimeoutError, socket.timeout)) or "timed out" in s:
            return "TIMEOUT"
        if isinstance(e, ssl.SSLError):
            return "TLS_ERR"
        if isinstance(e, ConnectionRefusedError) or "refused" in s:
            return "CONN_REFUSED"
        if isinstance(e, (http.client.RemoteDisconnected, ConnectionResetError, BrokenPipeError)) or "reset" in s:
            return "KEEPALIVE_RST"
        return type(e).__name__

    def worker(pool: str, wrps: float) -> None:
        conn: http.client.HTTPConnection | None = None
        peer_ip = ""
        interval = 1.0 / max(0.5, wrps)
        next_t = time.monotonic()
        while time.monotonic() < stop_at:
            t0 = time.monotonic()
            ok, err_type, node = False, "", ""
            try:
                if pool == "fresh" or conn is None:
                    if conn is not None:
                        try:
                            conn.close()
                        except Exception:
                            pass
                    conn = (
                        http.client.HTTPSConnection(host, port, timeout=args.timeout, context=ctx)
                        if is_tls
                        else http.client.HTTPConnection(host, port, timeout=args.timeout)
                    )
                hdrs = {
                    "Host": u.netloc,
                    "Connection": "keep-alive" if pool == "keepalive" else "close",
                    "User-Agent": f"cdt-redteam-{pool}/1.0",
                }
                conn.request("GET", path, headers=hdrs)
                resp = conn.getresponse()
                resp.read()
                if conn.sock:
                    try:
                        peer_ip = conn.sock.getpeername()[0]
                    except Exception:
                        pass
                node = resp.getheader("X-Backend-Node") or ""
                if 200 <= resp.status < 300:
                    ok = True
                else:
                    err_type = f"HTTP_{resp.status}"
                if pool == "fresh" or resp.will_close:
                    conn.close()
                    conn = None
            except Exception as exc:  # noqa: BLE001
                err_type = classify_exc(exc)
                try:
                    if conn is not None:
                        conn.close()
                except Exception:
                    pass
                conn = None

            ms = (time.monotonic() - t0) * 1000.0
            sec = int(time.time())
            with lock:
                stats["total"] += 1
                stats[f"{pool}_total"] += 1
                if ok:
                    stats["ok"] += 1
                    latencies.append(ms)
                    sec_buckets[sec]["ok"] += 1
                    if peer_ip:
                        nodes_seen[f"{peer_ip}({node or '-'})"] += 1
                else:
                    stats["err"] += 1
                    stats[f"err:{pool}:{err_type}"] += 1
                    sec_buckets[sec]["err"] += 1

            next_t += interval
            sl = next_t - time.monotonic()
            if sl > 0:
                time.sleep(sl)
            else:
                next_t = time.monotonic()

    per_w = max(0.5, args.rps / 8.0)
    threads = [threading.Thread(target=worker, args=("keepalive", per_w), daemon=True) for _ in range(4)] + [
        threading.Thread(target=worker, args=("fresh", per_w), daemon=True) for _ in range(4)
    ]
    for t in threads:
        t.start()

    last_printed = int(time.time())
    while time.monotonic() < stop_at:
        time.sleep(1.0)
        now_s = int(time.time()) - 1
        if now_s > last_printed:
            with lock:
                b = sec_buckets.get(now_s, collections.Counter())
                o, e = b.get("ok", 0), b.get("err", 0)
            ts = time.strftime("%H:%M:%S", time.localtime(now_s))
            mark = " <<< FAIL" if e > 0 else ""
            print(f"[{ts}] ok={o:3d} err={e:3d}{mark}", flush=True)
            last_printed = now_s
    for t in threads:
        t.join(timeout=5)

    total, ok, err = stats["total"], stats["ok"], stats["err"]
    err_pct = (err / total * 100.0) if total else 100.0
    p50 = statistics.median(latencies) if latencies else 0.0
    p99 = sorted(latencies)[int(len(latencies) * 0.99)] if latencies else 0.0
    max_blk = cur_blk = 0
    for s in sorted(sec_buckets):
        if sec_buckets[s]["err"] > 0 and sec_buckets[s]["ok"] == 0:
            cur_blk += 1
            max_blk = max(max_blk, cur_blk)
        else:
            cur_blk = 0

    print("\n=== RED-TEAM HTTP VERDICT ===")
    print(
        f"Total={total} OK={ok} Err={err} ErrRate={err_pct:.4f}% "
        f"P50={p50:.1f}ms P99={p99:.1f}ms MaxFullBlackout={max_blk}s"
    )
    print("Backends hit:", dict(nodes_seen))
    print("Error breakdown:", {k: v for k, v in stats.items() if k.startswith("err:")})
    passed = (total >= 1000) and (err_pct <= args.max_err_pct) and (max_blk <= args.max_blackout)
    print("RESULT:", "PASS" if passed else "FAIL")
    sys.exit(0 if passed else 1)


if __name__ == "__main__":
    main()
