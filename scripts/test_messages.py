#!/usr/bin/env python3
"""通知文案与多端格式化的单元测试（「墨池 · Claude」统一排版）。

覆盖：
  · 换班完成 / 手动换班 / 延迟恢复 / 故障转移 / 流量均衡 / 全局熔断 / 超限停机 / 抢占恢复 / 换班异常 / 每日简报 / 三类预警
  · 统一术语（当班实例 / 停机实例 / 接替实例 / 超限实例 / 离线实例 / 待机实例）与中文真实停机模式
  · 关键不变量：DDNS 紧贴地址下方、流量行在状态上方、未知流量写「—」、跨站地域翻译、Not-applicable 译为普通停机
  · Bark 锁屏精简正文与暖宣纸 HTML 邮件卡片渲染
"""

from __future__ import annotations

import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from app import messages, notify  # noqa: E402

SEP = messages.SEP

A = {
    "label": "AliCloud-CDT-AM",
    "instance_id": "i-aaa111",
    "public_ip": "198.51.100.1",
    "region_id": "cn-hongkong",
    "quota_gb": 200,
    "threshold_gb": 188,
    "traffic_used": 12.0,
    "instance_status": "Running",
    "stopped_mode": "Not-applicable",
}
B = {
    "label": "AliCloud-CDT-PM",
    "instance_id": "i-bbb222",
    "public_ip": "198.51.100.2",
    "region_id": "cn-hongkong",
    "quota_gb": 200,
    "threshold_gb": 188,
    "traffic_used": 190.0,
    "instance_status": "Stopped",
    "stopped_mode": "StopCharging",
}
C = {
    "label": "第三台",
    "instance_id": "i-ccc333",
    "public_ip": "198.51.100.3",
    "region_id": "cn-hongkong",
    "quota_gb": 200,
    "threshold_gb": 188,
    "traffic_used": 5.0,
    "instance_status": "Stopped",
    "stopped_mode": "StopCharging",
}


class ShiftDone(unittest.TestCase):
    def test_two_members_editorial_layout(self):
        expected = (
            "● <b>CDT 换班完成 · 换班组</b>\n"
            "\n"
            f"当前班次  <b>AM</b>\n"
            f"{SEP}\n"
            "🟢 <b>当班实例</b>  AliCloud-CDT-AM\n"
            "  实例  <code>i-aaa111</code>\n"
            "  地址  <code>198.51.100.1</code>\n"
            "  解析  已同步\n"
            "  地域  中国香港\n"
            "  流量  12.00 GB\n"
            "  状态  运行中\n"
            f"{SEP}\n"
            "⚪ <b>停机实例</b>  AliCloud-CDT-PM\n"
            "  实例  <code>i-bbb222</code>\n"
            "  地址  <code>198.51.100.2</code>\n"
            "  地域  中国香港\n"
            "  流量  190.00 GB\n"
            "  状态  已停机（节省停机）"
        )
        message = messages.shift_done(A, [B], "AM", "✅ 已同步")
        self.assertEqual(message.html, expected)
        self.assertEqual(message.title, "CDT 换班完成 · 换班组")
        self.assertEqual(message.fields.get("tone"), "ok")

    def test_delayed_title(self):
        message = messages.shift_done(A, [B], "PM", "✅ 已同步", delayed=True)
        self.assertTrue(message.html.startswith("● <b>CDT 换班成功 · 换班组 · 延迟恢复</b>\n\n"))
        self.assertIn(f"当前班次  <b>PM</b>\n{SEP}", message.html)

    def test_manual_switch_title(self):
        message = messages.shift_done(A, [B], "AM", "✅ 已同步", group_name="港新联合", manual=True)
        self.assertEqual(message.title, "CDT 手动换班完成 · 换班组：港新联合")
        self.assertTrue(message.html.startswith("● <b>CDT 手动换班完成 · 换班组：港新联合</b>\n\n"))
        auto = messages.shift_done(A, [B], "AM", "✅ 已同步", group_name="港新联合")
        self.assertEqual(message.html.split("\n", 1)[1], auto.html.split("\n", 1)[1])

    def test_three_members_adds_block_and_names_duty(self):
        period = messages.shift_period("白班", "00:00", "12:00")
        message = messages.shift_done(A, [B, C], period, "✅ 已同步")
        self.assertEqual(message.html.count("⚪ <b>停机实例</b>"), 2)
        self.assertIn("当前班次  <b>白班（00:00–12:00）</b>\n", message.html)

    def test_period_with_slot_name_and_midnight(self):
        self.assertEqual(messages.shift_period("白班", "06:00", "18:00"), "白班（06:00–18:00）")
        self.assertEqual(messages.shift_period("", "06:00", "18:00"), "06:00–18:00")
        self.assertEqual(messages.shift_period("白班", "12:00", "00:00"), "白班（12:00–24:00）")
        self.assertEqual(messages.shift_period("凌晨班", "00:00", "06:00"), "凌晨班（00:00–06:00）")

    def test_stopped_block_uses_real_mode(self):
        keep = {**B, "stopped_mode": "KeepCharging"}
        self.assertIn("  状态  已停机（普通停机）", messages.shift_done(A, [keep], "AM", "✅ 已同步").html)

    def test_breaker_says_real_mode(self):
        keep = {**A, "instance_status": "Stopped", "stopped_mode": "KeepCharging"}
        message = messages.breaker([keep, B])
        self.assertIn("，均已停机。", message.html)
        self.assertNotIn("均已节省停机", message.html)
        message = messages.breaker([keep, {**B, "stopped_mode": "KeepCharging"}])
        self.assertIn("均已普通停机", message.html)
        self.assertNotIn("均已节省停机", message.html)
        self.assertNotIn("到达到", message.html)

    def test_stop_summary_only_claims_when_all_settled(self):
        stopped = {**B, "instance_status": "Stopped", "stopped_mode": "StopCharging"}
        stopping = {**B, "label": "C2", "instance_status": "Stopping", "stopped_mode": ""}
        running = {**B, "label": "C3", "instance_status": "Running", "stopped_mode": ""}

        self.assertEqual(messages.stop_summary([stopped]), "均已节省停机")
        self.assertEqual(messages.stop_summary([stopped, stopping]), "1 台已停机，1 台停机中")
        self.assertEqual(messages.stop_summary([stopping]), "已下发停机指令，等待停机到位")
        self.assertEqual(messages.stop_summary([stopped, running]), "1 台已停机，1 台未停机")
        self.assertEqual(messages.stop_summary([running]), "停机未完成")
        self.assertEqual(messages.stop_summary([]), "已下发停机指令")

    def test_stop_tail_unknown_mode_never_prints_dash(self):
        unknown = {"label": "C1", "instance_id": "i-ccc333", "instance_status": "Stopped"}
        self.assertEqual(messages.stop_tail([unknown]), "均已停机")
        self.assertEqual(messages.stop_tail([{**unknown, "stopped_mode": ""}]), "均已停机")
        message = messages.breaker([{**unknown, "traffic_used": 200.0}])
        self.assertNotIn("均已-", message.html)
        self.assertIn("均已停机", message.html)

    def test_not_applicable_shown_as_normal_stop(self):
        na = {**B, "stopped_mode": "Not-applicable"}
        message = messages.shift_done(A, [na], "AM", "✅ 已同步")
        self.assertIn("  状态  已停机（普通停机）", message.html)
        self.assertNotIn("Not-applicable", message.html)
        message = messages.breaker([{**na, "traffic_used": 200.0}, {**na, "label": "C2"}])
        self.assertIn("均已普通停机", message.html)
        self.assertNotIn("均已节省停机", message.html)

    def test_traffic_line_before_status_and_unknown_usage(self):
        html = messages.shift_done(A, [B], "AM", "✅ 已同步").html
        self.assertEqual(html.count("  流量  "), 2)
        self.assertIn("  流量  12.00 GB\n  状态  运行中", html)
        self.assertIn("  流量  190.00 GB\n  状态  已停机（节省停机）", html)
        self.assertNotIn("/ 200GB", html)
        unknown = messages.shift_done({**A, "traffic_used": None}, [B], "AM", "✅ 已同步").html
        self.assertIn("  流量  —\n  状态  运行中", unknown)


class DdnsStatus(unittest.TestCase):
    def test_ddns_status_cleaned_consistently(self):
        self.assertIn("  解析  未绑定", messages.shift_done(A, [B], "AM", "⏸ 未绑定").html)
        self.assertIn("  解析  未启用", messages.shift_done(A, [B], "AM", "⏸ 未启用").html)


class ShiftFailover(unittest.TestCase):
    def test_two_members_and_three_members(self):
        over = {**A, "traffic_used": 190.0, "instance_status": "Stopped", "stopped_mode": "StopCharging"}
        msg = messages.shift_failover(B, [over], [], "✅ 已同步")
        self.assertEqual(msg.title, "CDT 故障转移 · 换班组")
        self.assertIn("🟢 <b>接替实例</b>  AliCloud-CDT-PM", msg.html)
        self.assertIn("⚪ <b>超限实例</b>  AliCloud-CDT-AM", msg.html)
        self.assertEqual(msg.fields.get("tone"), "warn")

        msg3 = messages.shift_failover(B, [A], [C], "✅ 已同步")
        self.assertIn("⚪ <b>超限实例</b>", msg3.html)
        self.assertIn("⚪ <b>停机实例</b>", msg3.html)


class BalanceReports(unittest.TestCase):
    DUTY = {**A, "id": 11, "server_id": 1, "label": "新加坡-均衡A", "public_ip": "198.51.100.11"}
    PREV = {**B, "id": 12, "server_id": 2, "label": "新加坡-均衡B", "public_ip": "198.51.100.12"}
    REST = {**C, "id": 13, "server_id": 3, "label": "新加坡-均衡C", "public_ip": "198.51.100.13"}

    def test_manual_and_auto_balance_switch(self):
        msg = messages.balance_switch(
            self.DUTY,
            [self.DUTY, self.PREV, self.REST],
            "✅ 已同步",
            group_name="新加坡",
            prev=self.PREV,
            manual=True,
        )
        self.assertEqual(msg.title, "CDT 手动均衡完成 · 均衡组：新加坡")
        self.assertEqual(msg.html.count("<b>当班实例</b>"), 1)
        self.assertEqual(msg.html.count("<b>待机实例</b>"), 2)
        self.assertEqual(msg.html.count("  流量  "), 3)

        auto = messages.balance_switch(self.DUTY, [self.DUTY, self.PREV], "✅ 已同步", group_name="新加坡")
        self.assertEqual(auto.title, "CDT 均衡完成 · 均衡组：新加坡")

    def test_keep_running_standby_uses_blue_ball(self):
        alive = {**self.REST, "instance_status": "Running", "stopped_mode": ""}
        html = messages.balance_switch(self.DUTY, [self.DUTY, alive], "✅ 已同步").html
        self.assertIn("🔵 <b>待机实例</b>", html)
        self.assertEqual(html.count("🟢 <b>"), 1)
        self.assertIn("🟢 <b>当班实例</b>", html)

    def test_member_listed_once_and_failover(self):
        html = messages.balance_switch(
            self.DUTY, [self.DUTY, self.PREV, self.PREV], "✅ 已同步", prev=self.PREV
        ).html
        self.assertEqual(html.count("新加坡-均衡B"), 1)

        fo = messages.balance_failover(
            self.DUTY, [self.PREV], [self.DUTY, self.PREV, self.REST], "✅ 已同步", group_name="新加坡"
        )
        self.assertEqual(fo.title, "CDT 故障转移 · 均衡组：新加坡")
        self.assertIn("⚪ <b>超限实例</b>", fo.html)
        self.assertIn("⚪ <b>待机实例</b>", fo.html)

        stall = messages.balance_failover(self.DUTY, [self.PREV], [], "✅ 已同步", reason="stall")
        self.assertIn("⚪ <b>离线实例</b>", stall.html)
        self.assertIn("疑被抢占", stall.html)


class BreakerAndOtherReports(unittest.TestCase):
    OFF_A = {**A, "instance_status": "Stopped", "stopped_mode": "StopCharging"}
    OFF_C = {**C, "instance_status": "Stopped", "stopped_mode": "StopCharging"}

    def test_breaker_thresholds_and_order(self):
        msg = messages.breaker(
            [{**self.OFF_A, "threshold_gb": 180}, {**B, "threshold_gb": 150}, {**self.OFF_C, "threshold_gb": 0}]
        )
        self.assertTrue(msg.html.startswith("■ <b>CDT 全局熔断 · 换班组</b>\n\n"))
        self.assertIn("3 台实例流量均已达停机阈值", msg.html)
        self.assertIn("  已用  12.00 GB（阈值 180 GB）", msg.html)
        self.assertIn("  已用  190.00 GB（阈值 150 GB）", msg.html)
        self.assertIn("  已用  5.00 GB\n", msg.html)

        block = messages.breaker([B]).html.split(SEP, 1)[1]
        order = [block.index(k) for k in ("实例", "地址", "地域", "已用", "状态")]
        self.assertEqual(order, sorted(order))

    def test_limit_stop_and_over_limit(self):
        ls = messages.limit_stop(B)
        self.assertEqual(ls.title, "CDT 全局熔断 · 换班组")
        self.assertIn("已强制节省停机", ls.html)

        ka = messages.over_limit(B, messages.SCOPE_KEEPALIVE)
        self.assertEqual(ka.title, "CDT 超限停机 · 单机保活")
        self.assertIn("已节省停机并暂停保活", ka.html)

        idle = messages.over_limit(B, messages.SCOPE_IDLE)
        self.assertEqual(idle.title, "CDT 超限停机 · 闲散手动")
        self.assertIn("已节省停机", idle.html)
        self.assertNotIn("暂停保活", idle.html)

    def test_recovery_and_ddns_position(self):
        rec = messages.recovery(A, "✅ 已同步", group_name="港新联合")
        self.assertEqual(rec.title, "CDT 抢占恢复 · 换班组：港新联合")
        self.assertIn("  地址  <code>198.51.100.1</code>\n  解析  已同步\n  地域  中国香港\n  流量  12.00 GB\n  状态  运行中", rec.html)

        ka = messages.recovery(A, "⏸ 未启用", headline="实例疑被抢占，已自动恢复运行。", kind="keepalive")
        self.assertEqual(ka.title, "CDT 抢占恢复 · 单机保活")

    def test_shift_error_and_region_translation(self):
        err = messages.shift_error(B, [A], 10, ddns_status="⏸ 目标未运行")
        self.assertEqual(err.title, "CDT 换班异常 · 换班组")
        self.assertIn("⚪ <b>应运行实例</b>  AliCloud-CDT-PM", err.html)
        self.assertIn("🟢 <b>应停机实例</b>  AliCloud-CDT-AM", err.html)
        self.assertIn("  解析  目标未运行", err.html)

        for code, label in (
            ("ap-northeast-1", "日本（东京）"),
            ("cn-hongkong", "中国香港"),
            ("me-central-1", "沙特阿拉伯（利雅得）"),
            ("xx-made-up-1", "xx-made-up-1"),
        ):
            self.assertIn(f"  地域  {label}", messages.recovery({**A, "region_id": code}, "✅ 已同步").html)

    def test_daily_report_and_channel_renderers(self):
        a = {**A, "site": "china", "monthly_cost": 12.34, "balance_amount": 1234.56, "billing_currency": "CNY"}
        b = {**B, "site": "international", "monthly_cost": 3.21, "balance_amount": 0.0, "billing_currency": "USD"}
        report = messages.daily_report([a, b], "2026-10-26 23:58")
        self.assertEqual(report.title, "CDT-Management 每日运行简报")
        self.assertIn("共纳管 2 台实例（1 台运行中） · 2026-10-26 23:58", report.html)
        self.assertIn("  账单  ¥12.34  ·  余额 ¥1234.56", report.html)
        self.assertIn("  账单  $3.21  ·  余额 $0.00", report.html)
        self.assertIn("  流量  12.00 / 200 GB（余 188.00 GB）", report.html)
        self.assertIn("  占比  95.0%  🔴 临近阈值", report.html)

        # Bark 锁屏正文不含分隔横线且不重复标题
        bark_body = notify.format_bark_body(report)
        self.assertNotIn(SEP, bark_body)
        self.assertNotIn("CDT-Management 每日运行简报", bark_body)
        self.assertIn("流量：12.00 / 200 GB", bark_body)

        # HTML 邮件使用暖宣纸编辑风卡片
        mail_html = notify.render_email_html(report)
        self.assertIn("#F5F4F1", mail_html)
        self.assertIn("#FDFCFA", mail_html)
        self.assertIn("#4F7EA6", mail_html)
        self.assertIn("CDT-Management 每日运行简报", mail_html)


if __name__ == "__main__":
    unittest.main(verbosity=2)
