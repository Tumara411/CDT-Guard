#!/usr/bin/env python3
"""CDT Guard 代理隧道长流红队验收脚本。

通过本地代理端口（SOCKS5 / HTTP）持续发起 8–10 秒限速长流，刻意跨越换班切流与旧机停机瞬间，
真实捕捉旧机提前断流、UDP/TCP 静默黑洞与最大连续断连秒数。

用法示例：
  python3 scripts/redteam/verify_proxy_stream.py \
    --proxy socks5h://127.0.0.1:10808 \
    --duration 300 --max-breaks 1
"""

from __future__ import annotations

import argparse
import subprocess
import sys
import time


def parse_args() -> argparse.Namespace:
    p = argparse.ArgumentParser(description="CDT Red-Team Proxy Long-Stream Cutover Verifier")
    p.add_argument("--proxy", default="socks5h://127.0.0.1:10808", help="本地代理地址（socks5h:// 或 http://）")
    p.add_argument(
        "--target",
        default="https://speed.cloudflare.com/__down?bytes=4000000",
        help="流式测速目标（4MB @ 500KB/s ≈ 8s/条）",
    )
    p.add_argument("--rate", default="500k", help="单条流限速，拉长单连接生命周期")
    p.add_argument("--duration", type=int, default=300, help="总监测秒数")
    p.add_argument("--max-breaks", type=int, default=1, help="纯 DNS 模式下允许的最大断流次数（双静态域 fallback 应为 0）")
    return p.parse_args()


def main() -> None:
    args = parse_args()
    end_at = time.time() + args.duration
    ok = fail = 0
    max_down = 0.0
    down_since: float | None = None

    print(f"=== Proxy Long-Stream Watch: proxy={args.proxy} duration={args.duration}s ===", flush=True)
    while time.time() < end_at:
        t0 = time.monotonic()
        r = subprocess.run(
            [
                "curl",
                "-fsS",
                "--proxy",
                args.proxy,
                "--limit-rate",
                args.rate,
                "--connect-timeout",
                "3",
                "--max-time",
                "16",
                "-o",
                "/dev/null",
                "-w",
                "%{http_code} %{speed_download} %{time_connect}",
                args.target,
            ],
            capture_output=True,
            text=True,
        )
        dt = time.monotonic() - t0
        ts = time.strftime("%H:%M:%S")
        if r.returncode == 0 and r.stdout.startswith("200"):
            ok += 1
            if down_since is not None:
                max_down = max(max_down, time.time() - down_since)
                down_since = None
            print(f"[{ts}] STREAM_OK dur={dt:.1f}s meta={r.stdout.strip()}", flush=True)
        else:
            fail += 1
            if down_since is None:
                down_since = time.time()
            print(
                f"[{ts}] STREAM_BREAK rc={r.returncode} dur={dt:.1f}s err={r.stderr.strip()[:120]}",
                flush=True,
            )

    if down_since is not None:
        max_down = max(max_down, time.time() - down_since)
    print(f"\n=== PROXY_STREAM_SUMMARY ok={ok} fail={fail} max_continuous_outage={max_down:.1f}s ===")
    passed = ok > 0 and fail <= args.max_breaks
    print("RESULT:", "PASS" if passed else "FAIL")
    sys.exit(0 if passed else 1)


if __name__ == "__main__":
    main()
