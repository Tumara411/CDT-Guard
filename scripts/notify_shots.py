"""README 通知示例图生成器（浅色 & 深色双主题，三列严格等高与键值列零偏移对齐）。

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
_DOT_MAP = {
    "🟢": '<i class="sdot ok"></i>',
    "🔵": '<i class="sdot info"></i>',
    "⚪": '<i class="sdot mute"></i>',
    "🟡": '<i class="sdot warn"></i>',
    "🔴": '<i class="sdot danger"></i>',
}


def _replace_dots(text: str) -> str:
    for em, tag in _DOT_MAP.items():
        text = text.replace(em + " ", tag).replace(em, tag)
    return text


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
        stripped = line.strip()
        if not stripped:
            continue
        if _RULE_RE.match(stripped):
            out.append('<div class="rule"></div>')
            continue
        if line.startswith("  "):
            parts = re.split(r"\s{2,}", stripped, maxsplit=1)
            if len(parts) == 2:
                k_html = parts[0]
                v_html = _replace_dots(parts[1])
                out.append(f'<div class="kv"><span class="k">{k_html}</span><span class="v">{v_html}</span></div>')
                continue
        is_sec = stripped.startswith(("🟢", "🔵", "⚪", "🟡", "🔴"))
        cls = "ln sec-head" if is_sec else "ln lead"
        out.append(f'<div class="{cls}">{_replace_dots(stripped)}</div>')
    return "\n".join(out)


def _render_bark_body(message: notify.Message) -> str:
    raw = notify.format_bark_body(message)
    out: list[str] = []
    for line in raw.splitlines():
        stripped = line.strip()
        if not stripped:
            out.append('<div class="rule is-tight"></div>')
            continue
        m = re.match(r"^([\u4e00-\u9fffA-Za-z]{2,4})：(.+)$", stripped)
        if m:
            k_txt = html_lib.escape(m.group(1))
            v_txt = html_lib.escape(m.group(2))
            is_mono = bool(re.match(r"^(i-[a-z0-9]+|\d{1,3}(\.\d{1,3}){3})$", m.group(2).strip()))
            v_node = f"<code>{v_txt}</code>" if is_mono else _replace_dots(v_txt)
            out.append(f'<div class="kv"><span class="k">{k_txt}</span><span class="v">{v_node}</span></div>')
            continue
        escaped = _replace_dots(html_lib.escape(stripped))
        is_sec = stripped.startswith(("🟢", "🔵", "⚪", "🟡", "🔴"))
        cls = "ln sec-head" if is_sec else "ln lead"
        out.append(f'<div class="{cls}">{escaped}</div>')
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
          <strong>CDT Guard</strong>
          <span>{html_lib.escape(channel_label)}</span>
        </div>
        <span class="badge">{badge}</span>
        <span class="time">{clock}</span>
      </header>
      <div class="card-body">
        <h3 class="msg-title"><span class="mark">{mark}</span><span>{title}</span></h3>
        {body}
      </div>
    </article>"""


def _render_bark_card(message: notify.Message, clock: str, level_badge: str) -> str:
    tone = str(message.fields.get("tone") or "danger")
    title = html_lib.escape(message.title)
    body_html = _render_bark_body(message)
    return f"""
    <article class="card bark tone-{tone}">
      <div class="stripe"></div>
      <header class="card-head">
        <span class="bark-icon">CG</span>
        <div class="who">
          <strong>Bark · iOS</strong>
          <span>{html_lib.escape(level_badge)}</span>
        </div>
        <span class="time">{clock}</span>
      </header>
      <div class="card-body">
        <h3 class="msg-title">{title}</h3>
        {body_html}
      </div>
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
          <strong>SMTP · HTML 邮件</strong>
          <span>noreply@cdt-guard.local</span>
        </div>
        <span class="badge">{badge}</span>
        <span class="time">{clock}</span>
      </header>
      <div class="card-body">
        <h3 class="msg-title">{title}</h3>
        {body}
      </div>
      <footer class="mail-foot">由 CDT Guard 自动巡检推送</footer>
    </article>"""


PAGE_TEMPLATE = """<!doctype html>
<html lang="zh-CN" data-theme="{theme}">
<head>
<meta charset="utf-8">
<title>CDT Guard 多渠道推送（{theme}）</title>
<style>
  :root {{
    --bg: #F5F4F1;
    --card: #FDFCFA;
    --inset: #F7F5F0;
    --code-bg: #EFECE6;
    --line: rgba(38, 37, 35, 0.11);
    --ink: #262523;
    --ink-soft: #4A4742;
    --muted: #7C766E;
    --ok: #52845A;
    --ok-soft: rgba(82, 132, 90, 0.12);
    --warn: #C45D3A;
    --warn-soft: rgba(196, 93, 58, 0.12);
    --danger: #B93F39;
    --danger-soft: rgba(185, 63, 57, 0.11);
    --info: #4A739C;
    --info-soft: rgba(74, 115, 156, 0.12);
    --mono: ui-monospace, 'SF Mono', Menlo, Consolas, monospace;
    --sans: -apple-system, BlinkMacSystemFont, 'SF Pro Text', 'Segoe UI', 'PingFang SC', 'Microsoft YaHei', sans-serif;
  }}
  [data-theme="dark"] {{
    --bg: #191816;
    --card: #22201E;
    --inset: #282624;
    --code-bg: #302D2A;
    --line: rgba(255, 247, 240, 0.10);
    --ink: #F2ECE5;
    --ink-soft: #CCC5BC;
    --muted: #938B82;
    --ok: #78B181;
    --ok-soft: rgba(120, 177, 129, 0.15);
    --warn: #DF8868;
    --warn-soft: rgba(223, 136, 104, 0.15);
    --danger: #E26E68;
    --danger-soft: rgba(226, 110, 104, 0.15);
    --info: #85B0D6;
    --info-soft: rgba(133, 176, 214, 0.15);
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
    padding: 28px 32px 32px;
  }}
  .top-bar {{
    display: flex;
    align-items: center;
    justify-content: space-between;
    padding-bottom: 14px;
    margin-bottom: 20px;
    border-bottom: 1px solid var(--line);
  }}
  .top-title {{
    display: flex;
    align-items: center;
    gap: 9px;
    font-size: 15px;
    font-weight: 600;
    letter-spacing: -0.015em;
  }}
  .top-dot {{
    width: 7px;
    height: 7px;
    border-radius: 50%;
    background: var(--warn);
  }}
  .top-sub {{
    font-size: 12px;
    color: var(--muted);
    font-family: var(--mono);
    letter-spacing: 0.01em;
  }}

  /* 严格等高齐平三列网格：顶线与底线零参差 */
  .grid {{
    display: grid;
    grid-template-columns: repeat(3, minmax(0, 1fr));
    gap: 18px;
    align-items: stretch;
  }}
  .col {{
    display: flex;
    flex-direction: column;
    gap: 18px;
    min-width: 0;
  }}
  .col > .card:last-child {{
    flex: 1;
  }}

  .card {{
    display: flex;
    flex-direction: column;
    background: var(--card);
    border: 1px solid var(--line);
    border-radius: 13px;
    overflow: hidden;
  }}
  .stripe {{ height: 2.5px; background: var(--info); flex: none; }}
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
    height: 54px;
    padding: 0 18px;
    background: var(--inset);
    border-bottom: 1px solid var(--line);
    flex: none;
  }}
  .dot {{
    width: 7px;
    height: 7px;
    border-radius: 50%;
    flex: none;
  }}
  .bark-icon {{
    width: 24px;
    height: 24px;
    border-radius: 6px;
    background: var(--ink);
    color: var(--card);
    font-family: var(--mono);
    font-size: 9.5px;
    font-weight: 700;
    letter-spacing: -0.02em;
    display: inline-flex;
    align-items: center;
    justify-content: center;
    flex: none;
  }}
  .who {{
    display: flex;
    flex-direction: column;
    line-height: 1.28;
    min-width: 0;
  }}
  .who strong {{ font-size: 12.5px; font-weight: 620; color: var(--ink); }}
  .who span {{ font-size: 11px; color: var(--muted); }}
  .badge {{
    margin-left: auto;
    padding: 2px 9px;
    border-radius: 999px;
    font-size: 11px;
    font-weight: 600;
    white-space: nowrap;
  }}
  .time {{
    font-family: var(--mono);
    font-size: 11px;
    color: var(--muted);
    font-variant-numeric: tabular-nums;
    white-space: nowrap;
  }}
  .bark .time {{
    margin-left: auto;
  }}

  .card-body {{
    flex: 1;
    padding: 15px 18px 16px;
    font-size: 12.5px;
    line-height: 1.62;
    color: var(--ink-soft);
  }}
  .msg-title {{
    margin: 0 0 8px;
    font-size: 14px;
    font-weight: 640;
    color: var(--ink);
    letter-spacing: -0.015em;
    display: flex;
    align-items: center;
    gap: 6px;
    line-height: 1.35;
  }}
  .rule {{
    height: 1px;
    background: var(--line);
    margin: 9px 0;
  }}
  .rule.is-tight {{
    margin: 7px 0;
  }}
  .ln {{
    margin: 1px 0;
  }}
  .ln.lead {{
    font-size: 12px;
    color: var(--muted);
    line-height: 1.55;
  }}
  .ln.sec-head {{
    display: flex;
    align-items: center;
    gap: 7px;
    margin: 2px 0 4px;
    font-size: 12.5px;
    font-weight: 600;
    color: var(--ink);
  }}
  .ln.sec-head b {{
    font-weight: 620;
    color: var(--ink);
  }}
  .sdot {{
    display: inline-block;
    width: 7px;
    height: 7px;
    border-radius: 50%;
    vertical-align: middle;
    flex: none;
  }}
  .sdot.ok {{ background: var(--ok); }}
  .sdot.info {{ background: var(--info); }}
  .sdot.warn {{ background: #C29132; }}
  .sdot.danger {{ background: var(--danger); }}
  .sdot.mute {{
    background: transparent;
    border: 1.5px solid var(--muted);
  }}

  /* 严格两列网格对齐：所有值（含 code 胶囊内首字符）落在同一条垂直 X 轴 */
  .kv {{
    display: grid;
    grid-template-columns: 42px minmax(0, 1fr);
    column-gap: 14px;
    align-items: baseline;
    font-size: 12.5px;
    line-height: 1.72;
  }}
  .kv .k {{
    color: var(--muted);
    white-space: nowrap;
  }}
  .kv .v {{
    color: var(--ink);
    font-variant-numeric: tabular-nums;
    min-width: 0;
    display: inline-flex;
    align-items: baseline;
    gap: 5px;
    flex-wrap: wrap;
  }}
  .kv .v .sdot {{
    align-self: center;
    margin: 0 1px;
  }}
  code {{
    font-family: var(--mono);
    font-size: 11.5px;
    line-height: 1.4;
    background: var(--code-bg);
    color: var(--ink);
    padding: 1px 5px;
    margin-left: -5px;
    border-radius: 4px;
    font-variant-numeric: tabular-nums;
  }}
  .mail-foot {{
    padding: 9px 18px;
    background: var(--inset);
    border-top: 1px solid var(--line);
    font-size: 11px;
    color: var(--muted);
    flex: none;
  }}
</style>
</head>
<body>
  <div class="top-bar">
    <div class="top-title">
      <span class="top-dot"></span>
      <span>CDT Guard · 多渠道告警与简报</span>
    </div>
    <div class="top-sub">Telegram · Bark (iOS) · SMTP HTML · Webhook</div>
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
    m_burst = messages.probe_burst(MAIN, 34.6, 25.0, 65, unbilled_gb=2.18)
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

    # 三列自然高度均衡，配合 flex:1 实现顶底双线严格齐平
    col1 = (
        _render_tg_card(m_shift, "12:00")
        + _render_tg_card(m_balance, "20:00")
        + _render_bark_card(m_burst, "21:14", "timeSensitive · 突发带宽")
    )
    col2 = (
        _render_tg_card(m_failover, "18:26")
        + _render_bark_card(m_keepalive_over, "22:10", "timeSensitive · 超限停机")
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
