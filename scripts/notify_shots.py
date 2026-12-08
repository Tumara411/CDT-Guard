"""README 通知示例图生成器（「墨池 · Claude」浅色宣纸 & 深色暖咖双主题）。

全部内容直接调用真实的 app/messages.py 与 app/notify.py 生成，绝不手写假文案，
保证示例图与线上推送 100% 一致。

步骤：
    1) python scripts/notify_shots.py   → 生成 test-data/notify/showcase-{light,dark}.html
    2) node scripts/notify_shots.cjs    → 渲染为 docs/screenshots/notify-showcase-{light,dark}.png
"""

from __future__ import annotations

import html as html_lib
import os
import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

os.environ.setdefault("CDT_DATA_DIR", str(ROOT / "test-data"))
os.environ.setdefault("CDT_DRY_RUN", "1")

from app import messages, notify  # noqa: E402

OUT = ROOT / "test-data" / "notify"
_RULE_RE = re.compile(r"^[─━\-]{6,}$")


def _server(
    label: str,
    instance_id: str,
    ip: str,
    region: str,
    quota: float,
    used: float,
    status: str = "Running",
    stopped_mode: str = "",
) -> dict:
    return {
        "id": int(instance_id[-2:]) if instance_id[-2:].isdigit() else 0,
        "label": label,
        "instance_id": instance_id,
        "public_ip": ip,
        "region_id": region,
        "quota_gb": quota,
        "traffic_used": used,
        "threshold_gb": round(quota * 0.94, 1),
        "instance_status": status,
        "stopped_mode": stopped_mode,
    }


MAIN = _server("香港-主力", "i-j6c8a001", "47.243.12.32", "cn-hongkong", 200, 148.62)
BACKUP = _server("香港-备用", "i-j6c8a002", "47.243.13.33", "cn-hongkong", 200, 121.35, "Stopped", "StopCharging")
THIRD = _server("新加坡-二线", "i-t4n9b003", "47.243.14.34", "ap-southeast-1", 200, 96.08, "Stopped", "StopCharging")
MAIN_OVER = _server("香港-主力", "i-j6c8a001", "47.243.12.32", "cn-hongkong", 200, 189.40, "Stopped", "StopCharging")
BACKUP_OVER = _server("香港-备用", "i-j6c8a002", "47.243.13.33", "cn-hongkong", 200, 191.20, "Stopped", "KeepCharging")
THIRD_LIVE = _server("新加坡-二线", "i-t4n9b003", "47.243.14.34", "ap-southeast-1", 200, 96.08)
KEEPALIVE_OVER = _server("香港-保活机", "i-j6c8k004", "47.243.15.35", "cn-hongkong", 200, 189.40, "Stopped", "StopCharging")
BAL_A = _server("新加坡-均衡A", "i-t4n9e006", "47.243.17.37", "ap-southeast-1", 200, 62.40)
BAL_B = _server("新加坡-均衡B", "i-t4n9e007", "47.243.18.38", "ap-southeast-1", 200, 148.62, "Running", "")


def _render_editorial_body(message: notify.Message) -> str:
    raw = str(message.fields.get("body_html") or message.html or "").replace("\r\n", "\n").strip()
    out: list[str] = []
    for line in raw.splitlines():
        if _RULE_RE.match(line.strip()):
            out.append('<div class="rule"></div>')
            continue
        if line.startswith("  "):
            parts = re.split(r"\s{2,}", line.strip(), maxsplit=1)
            if len(parts) == 2:
                out.append(f'<div class="kv"><span class="k">{parts[0]}</span><span class="v">{parts[1]}</span></div>')
                continue
        out.append(f'<div class="ln">{line}</div>')
    return "\n".join(out)


def _render_tg_card(message: notify.Message, clock: str, channel_label: str = "Telegram Bot") -> str:
    tone = str(message.fields.get("tone") or "info")
    badge = html_lib.escape(str(message.fields.get("badge") or "通知"))
    mark = messages.TONE_MARK.get(tone, "◆")
    title = html_lib.escape(message.title)
    body = _render_editorial_body(message)
    return f"""
    <article class="card tone-{tone}">
      <div class="stripe"></div>
      <header class="card-head">
        <span class="dot"></span>
        <div class="who">
          <strong>CDT-Management</strong>
          <span>{html_lib.escape(channel_label)}</span>
        </div>
        <span class="badge">{badge}</span>
        <span class="time">{clock}</span>
      </header>
      <div class="card-body">
        <h3 class="msg-title"><span class="mark">{mark}</span>{title}</h3>
        {body}
      </div>
    </article>"""


def _render_bark_card(message: notify.Message, clock: str, level_badge: str) -> str:
    tone = str(message.fields.get("tone") or "danger")
    title = html_lib.escape(message.title)
    bark_lines = [html_lib.escape(ln) for ln in notify.format_bark_body(message).splitlines()]
    body_html = "<br>".join(bark_lines)
    return f"""
    <article class="card bark tone-{tone}">
      <div class="bark-top">
        <span class="bark-icon">CDT</span>
        <div class="who">
          <strong>Bark · iOS 锁屏推送</strong>
          <span>{html_lib.escape(level_badge)}</span>
        </div>
        <span class="time">{clock}</span>
      </div>
      <div class="bark-title">{title}</div>
      <div class="bark-body">{body_html}</div>
    </article>"""


def _render_email_card(message: notify.Message, clock: str) -> str:
    tone = str(message.fields.get("tone") or "info")
    badge = html_lib.escape(str(message.fields.get("badge") or "简报"))
    title = html_lib.escape(message.title)
    body = _render_editorial_body(message)
    return f"""
    <article class="card mail tone-{tone}">
      <div class="stripe"></div>
      <header class="card-head">
        <span class="dot"></span>
        <div class="who">
          <strong>SMTP · HTML 编辑风邮件</strong>
          <span>发件人 noreply@cdt.ops</span>
        </div>
        <span class="badge">{badge}</span>
        <span class="time">{clock}</span>
      </header>
      <div class="card-body">
        <h3 class="msg-title">{title}</h3>
        {body}
      </div>
      <footer class="mail-foot">由 CDT-Management 自动巡检发送 · 暖宣纸邮件模板</footer>
    </article>"""


PAGE_TEMPLATE = """<!doctype html>
<html lang="zh-CN" data-theme="{theme}">
<head>
<meta charset="utf-8">
<title>CDT-Management 多渠道通知总览（{theme}）</title>
<style>
  :root {{
    --bg: #F5F4F1;
    --card: #FDFCFA;
    --inset: #F7F5F0;
    --code-bg: #ECE8E1;
    --line: rgba(38, 37, 35, 0.12);
    --ink: #262523;
    --ink-soft: #4A4742;
    --muted: #78726A;
    --ok: #5F8A52;
    --ok-soft: rgba(95, 138, 82, 0.13);
    --warn: #C8623F;
    --warn-soft: rgba(200, 98, 63, 0.13);
    --danger: #C53B3B;
    --danger-soft: rgba(197, 59, 59, 0.12);
    --info: #4F7EA6;
    --info-soft: rgba(79, 126, 166, 0.13);
    --mono: ui-monospace, 'SF Mono', Menlo, Consolas, monospace;
    --sans: -apple-system, BlinkMacSystemFont, 'SF Pro Text', 'Segoe UI', 'PingFang SC', 'Microsoft YaHei', sans-serif;
  }}
  [data-theme="dark"] {{
    --bg: #1A1917;
    --card: #232120;
    --inset: #2A2826;
    --code-bg: #322F2C;
    --line: rgba(255, 247, 240, 0.11);
    --ink: #F2ECE5;
    --ink-soft: #CEC7BE;
    --muted: #9A9289;
    --ok: #7FB36E;
    --ok-soft: rgba(127, 179, 110, 0.16);
    --warn: #E08B6E;
    --warn-soft: rgba(224, 139, 110, 0.16);
    --danger: #E66D6D;
    --danger-soft: rgba(230, 109, 109, 0.16);
    --info: #8FB6D8;
    --info-soft: rgba(143, 182, 216, 0.16);
  }}
  * {{ box-sizing: border-box; }}
  html, body {{
    margin: 0;
    padding: 0;
    background: var(--bg);
    color: var(--ink);
    font-family: var(--sans);
    -webkit-font-smoothing: antialiased;
  }}
  body {{
    width: 1480px;
    padding: 32px;
  }}
  .top-bar {{
    display: flex;
    align-items: baseline;
    justify-content: space-between;
    padding-bottom: 18px;
    margin-bottom: 22px;
    border-bottom: 1px solid var(--line);
  }}
  .top-title {{
    display: flex;
    align-items: center;
    gap: 10px;
    font-size: 16px;
    font-weight: 650;
    letter-spacing: -0.02em;
  }}
  .top-dot {{
    width: 9px;
    height: 9px;
    border-radius: 50%;
    background: var(--warn);
  }}
  .top-sub {{
    font-size: 12.5px;
    color: var(--muted);
    font-family: var(--mono);
  }}
  .grid {{
    display: grid;
    grid-template-columns: repeat(3, minmax(0, 1fr));
    gap: 20px;
    align-items: start;
  }}
  .col {{
    display: flex;
    flex-direction: column;
    gap: 20px;
  }}
  .card {{
    background: var(--card);
    border: 1px solid var(--line);
    border-radius: 14px;
    overflow: hidden;
  }}
  .stripe {{ height: 3px; background: var(--info); }}
  .tone-ok .stripe, .tone-ok .dot {{ background: var(--ok); }}
  .tone-warn .stripe, .tone-warn .dot {{ background: var(--warn); }}
  .tone-danger .stripe, .tone-danger .dot {{ background: var(--danger); }}
  .tone-info .stripe, .tone-info .dot {{ background: var(--info); }}
  .tone-ok .badge {{ background: var(--ok-soft); color: var(--ok); }}
  .tone-warn .badge {{ background: var(--warn-soft); color: var(--warn); }}
  .tone-danger .badge {{ background: var(--danger-soft); color: var(--danger); }}
  .tone-info .badge {{ background: var(--info-soft); color: var(--info); }}
  .tone-ok .mark {{ color: var(--ok); }}
  .tone-warn .mark {{ color: var(--warn); }}
  .tone-danger .mark {{ color: var(--danger); }}
  .tone-info .mark {{ color: var(--info); }}

  .card-head {{
    display: flex;
    align-items: center;
    gap: 10px;
    padding: 12px 16px;
    background: var(--inset);
    border-bottom: 1px solid var(--line);
  }}
  .dot {{
    width: 8px;
    height: 8px;
    border-radius: 50%;
    flex: none;
  }}
  .who {{
    display: flex;
    flex-direction: column;
    line-height: 1.3;
  }}
  .who strong {{ font-size: 12.5px; font-weight: 650; color: var(--ink); }}
  .who span {{ font-size: 11px; color: var(--muted); }}
  .badge {{
    margin-left: auto;
    padding: 2px 9px;
    border-radius: 999px;
    font-size: 11px;
    font-weight: 600;
  }}
  .time {{
    font-family: var(--mono);
    font-size: 11px;
    color: var(--muted);
  }}
  .card-body {{
    padding: 16px 18px 18px;
    font-size: 13px;
    line-height: 1.65;
    color: var(--ink-soft);
  }}
  .msg-title {{
    margin: 0 0 10px;
    font-size: 14.5px;
    font-weight: 650;
    color: var(--ink);
    letter-spacing: -0.015em;
    display: flex;
    align-items: center;
    gap: 6px;
  }}
  .rule {{
    height: 1px;
    background: var(--line);
    margin: 10px 0;
  }}
  .ln {{ margin: 2px 0; }}
  .ln b {{ color: var(--ink); font-weight: 620; }}
  .kv {{
    display: flex;
    align-items: baseline;
    gap: 12px;
    font-size: 12.5px;
    line-height: 1.72;
  }}
  .kv .k {{
    min-width: 34px;
    color: var(--muted);
  }}
  .kv .v {{
    color: var(--ink);
    font-variant-numeric: tabular-nums;
  }}
  code {{
    font-family: var(--mono);
    font-size: 11.5px;
    background: var(--code-bg);
    color: var(--ink);
    padding: 1px 6px;
    border-radius: 4px;
  }}
  .mail-foot {{
    padding: 10px 18px;
    background: var(--inset);
    border-top: 1px solid var(--line);
    font-size: 11px;
    color: var(--muted);
  }}
  .bark {{
    border-radius: 18px;
    padding: 16px 18px;
    display: flex;
    flex-direction: column;
    gap: 10px;
  }}
  .bark-top {{
    display: flex;
    align-items: center;
    gap: 10px;
  }}
  .bark-icon {{
    width: 28px;
    height: 28px;
    border-radius: 7px;
    background: var(--ink);
    color: var(--card);
    font-family: var(--mono);
    font-size: 9.5px;
    font-weight: 700;
    display: inline-flex;
    align-items: center;
    justify-content: center;
    flex: none;
  }}
  .bark-top .time {{ margin-left: auto; }}
  .bark-title {{
    font-size: 14px;
    font-weight: 650;
    color: var(--ink);
    letter-spacing: -0.01em;
  }}
  .bark-body {{
    font-size: 12.5px;
    line-height: 1.65;
    color: var(--ink-soft);
    font-variant-numeric: tabular-nums;
  }}
</style>
</head>
<body>
  <div class="top-bar">
    <div class="top-title">
      <span class="top-dot"></span>
      <span>CDT-Management 多渠道推送示例</span>
    </div>
    <div class="top-sub">Telegram · Bark (iOS) · HTML Email · Webhook · Inkpond Editorial System</div>
  </div>
  <div class="grid">
    <div class="col">{col1}</div>
    <div class="col">{col2}</div>
    <div class="col">{col3}</div>
  </div>
</body>
</html>
"""


def main() -> None:
    OUT.mkdir(parents=True, exist_ok=True)

    m_shift = messages.shift_done(
        MAIN, [BACKUP, THIRD], messages.shift_period("第 2 班", "12:00", "24:00"), "✅ 已同步", group_name="港新联合"
    )
    m_failover = messages.shift_failover(THIRD_LIVE, [MAIN_OVER], [BACKUP], "✅ 已同步", group_name="港新联合")
    m_breaker = messages.breaker([MAIN_OVER, BACKUP_OVER], group_name="港新联合")
    m_balance = messages.balance_switch(BAL_A, [BAL_A, BAL_B], "✅ 已同步", group_name="新加坡均衡", prev=BAL_B)
    m_warn = messages.traffic_warn(MAIN, 85)
    m_keepalive_over = messages.over_limit(KEEPALIVE_OVER, messages.SCOPE_KEEPALIVE)
    m_daily = messages.daily_report(
        [
            {**MAIN, "site": "china", "monthly_cost": 12.34, "balance_amount": 1234.56, "billing_currency": "CNY"},
            {**BACKUP, "site": "china", "monthly_cost": 5.67, "balance_amount": 2345.67, "billing_currency": "CNY"},
            {**THIRD, "site": "international", "monthly_cost": 3.21, "balance_amount": 0.0, "billing_currency": "USD"},
        ],
        "2026-12-09 09:00",
    )

    col1 = _render_tg_card(m_shift, "12:00") + _render_tg_card(m_balance, "20:00")
    col2 = (
        _render_tg_card(m_failover, "18:26")
        + _render_bark_card(m_keepalive_over, "22:10", "timeSensitive · 穿透专注模式")
        + _render_bark_card(m_warn, "16:40", "active · 提前预警")
    )
    col3 = _render_tg_card(m_breaker, "18:31") + _render_email_card(m_daily, "09:00")

    for theme in ("light", "dark"):
        target = OUT / f"showcase-{theme}.html"
        target.write_text(
            PAGE_TEMPLATE.format(theme=theme, col1=col1, col2=col2, col3=col3),
            encoding="utf-8",
        )
        print(f"wrote {target}")


if __name__ == "__main__":
    main()
