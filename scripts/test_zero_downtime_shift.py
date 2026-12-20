#!/usr/bin/env python3
"""无损轮班（P0 + P1）端到端状态机与红队混沌验收测试。

覆盖核心场景：
  1. Pre-Warm (T - 180s) -> Readiness Gate (K=3) -> Cutover DNS FIRST -> Graceful Drain -> Soft Stop
  2. Readiness Gate 失败超时 -> 切流前零中断中止（DNS 零改动、旧机保持、新机停机隔离 + 防震荡锁）
  3. Post-Cutover 60s Canary 哨兵 -> 连续 3 次异常自动 1-3s 热回滚 + ≥98% 成本安全覆盖突破回滚锁
  4. Drain 探针遥测空闲早退 + 排空期旧机超限立即强停打断
  5. 容器重启 in-flight 恢复（recover_inflight_runs）+ 探针未接入优雅退化
  6. 原生原子回滚 API（POST /api/v1/groups/{id}/rollback）+ 软锁安全解封 + 指定目标手动切换 + 心跳新字段
  7. P0/P1 加固回归：SSRF 校验、多记录裂脑回滚、Alidns TTL=600 提示、stall 故障转移过滤临时锁、
     Balance 优雅排空、Fuse flock/原子落盘/DOCKER-USER/--boot-sync、Probe 共享池防误双停。

跑法：python scripts/test_zero_downtime_shift.py
"""

from __future__ import annotations

import datetime as dt
import json
import os
import sys
import tempfile
import time
import unittest
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

_TMP = tempfile.mkdtemp(prefix="cdt-zdt-")
os.environ["CDT_DATA_DIR"] = _TMP
os.environ["CDT_DRY_RUN"] = "1"

from fastapi.testclient import TestClient  # noqa: E402

from app import (  # noqa: E402
    aliyun,
    balance,
    db,
    ddns,
    dns,
    fuse,
    guard,
    main as app_main,
    owners,
    probe,
    readiness,
    repo,
    security,
    settings,
    shift,
)


class _ClusterMock:
    """确定性内存阿里云 ECS + DDNS + Readiness 模拟环境。"""

    def __init__(self) -> None:
        self.ecs: dict[str, dict[str, Any]] = {}
        self.actions: list[tuple[str, Any]] = []
        self.dns_records: dict[str, str] = {}
        self.dns_fail: set[str] = set()
        self.dns_ttl: int = 60

    def register(
        self,
        instance_id: str,
        *,
        status: str = "Running",
        ip: str = "47.243.1.1",
        ipv6: str = "",
        traffic: float = 10.0,
        stopped_mode: str = "",
    ) -> None:
        self.ecs[instance_id] = {
            "status": status,
            "ip": ip,
            "ipv6": ipv6,
            "traffic": traffic,
            "stopped_mode": stopped_mode,
        }

    def get_instance(self, server: dict[str, Any]) -> aliyun.InstanceInfo:
        iid = str(server["instance_id"])
        st = self.ecs[iid]
        ip = st["ip"] if st["status"] == "Running" else ""
        ipv6 = st["ipv6"] if st["status"] == "Running" else ""
        return aliyun.InstanceInfo(
            status=st["status"],
            stopped_mode=st["stopped_mode"],
            public_ip=ip,
            region_id=str(server.get("region_id") or "cn-hongkong"),
            public_ipv6=ipv6,
        )

    def get_traffic_gb(self, server: dict[str, Any]) -> float:
        return float(self.ecs[str(server["instance_id"])]["traffic"])

    def start_instance(self, server: dict[str, Any]) -> None:
        iid = str(server["instance_id"])
        self.actions.append(("start", iid))
        self.ecs[iid]["status"] = "Running"
        self.ecs[iid]["stopped_mode"] = ""

    def call_stop_instance(
        self,
        server: dict[str, Any],
        stop_mode: str = "StopCharging",
        *,
        fallback: bool = True,
        force: bool = False,
    ) -> str:
        iid = str(server["instance_id"])
        self.actions.append(("stop", iid, stop_mode, bool(force)))
        self.ecs[iid]["status"] = "Stopped"
        self.ecs[iid]["stopped_mode"] = stop_mode
        return stop_mode

    def ddns_sync(
        self,
        ip: str,
        config: dict[str, str],
        force: bool = False,
        record: str | None = None,
        verify: bool = False,
        record_type: str = "A",
    ) -> ddns.DDNSResult:
        name = str(record or config.get("ddns_record") or "proxy.example.com")
        self.actions.append(("ddns", name, ip))
        if name in self.dns_fail:
            return ddns.DDNSResult(
                status=ddns.STATUS_UPDATE_FAILED,
                changed=False,
                previous=self.dns_records.get(name, ""),
                ip=ip,
                detail="mock dns failure",
                effective_ttl=self.dns_ttl,
            )
        prev = self.dns_records.get(name, "")
        changed = prev != ip
        self.dns_records[name] = ip
        return ddns.DDNSResult(
            status=ddns.STATUS_SYNCED if changed else ddns.STATUS_UNCHANGED,
            changed=changed,
            previous=prev,
            ip=ip,
            effective_ttl=self.dns_ttl,
        )


class ZeroDowntimeBase(unittest.TestCase):
    def setUp(self) -> None:
        db.init_db()
        for table in (
            "shift_runs",
            "shift_members",
            "shift_groups",
            "balance_state",
            "balance_members",
            "balance_groups",
            "keepalives",
            "dns_records",
            "events",
            "flags",
            "traffic_samples",
            "servers",
        ):
            db.execute(f"DELETE FROM {table}")
        db.execute("DELETE FROM settings WHERE key LIKE '_zdt_%'")

        self.mock = _ClusterMock()
        self._orig_get_instance = aliyun.get_instance
        self._orig_get_traffic = aliyun.get_traffic_gb
        self._orig_start = aliyun.start_instance
        self._orig_call_stop = aliyun.call_stop_instance
        self._orig_ddns_sync = ddns.sync
        self._orig_notify = shift.notify.send_all

        aliyun.get_instance = self.mock.get_instance  # type: ignore[assignment]
        aliyun.get_traffic_gb = self.mock.get_traffic_gb  # type: ignore[assignment]
        aliyun.start_instance = self.mock.start_instance  # type: ignore[assignment]
        aliyun.call_stop_instance = self.mock.call_stop_instance  # type: ignore[assignment]
        ddns.sync = self.mock.ddns_sync  # type: ignore[assignment]
        shift.notify.send_all = lambda cfg, msg: {}  # type: ignore[assignment]

        readiness.set_mock_probe(None)
        shift.engine.register_telemetry_provider(None)
        shift.engine.register_calibration_flusher(None)
        balance.register_telemetry_provider(None)
        with shift.engine._await_guard:
            shift.engine._awaiting.clear()
            shift.engine._await_used.clear()
            shift.engine._next_poll_at.clear()
            shift.engine._poll_step.clear()

        repo.set_settings(
            {
                "timezone": "Asia/Shanghai",
                "ddns_enabled": "1",
                "ddns_provider": "cloudflare",
                "ddns_cf_token": "mock-token",
                "ddns_zone_id": "mock-zone",
                "ddns_ttl": "60",
                "ddns_records": '["proxy.example.com"]',
                "notify_on_shift": "1",
                "notify_on_error": "1",
            }
        )
        dns.sync_registry(repo.get_settings())

    def tearDown(self) -> None:
        aliyun.get_instance = self._orig_get_instance  # type: ignore[assignment]
        aliyun.get_traffic_gb = self._orig_get_traffic  # type: ignore[assignment]
        aliyun.start_instance = self._orig_start  # type: ignore[assignment]
        aliyun.call_stop_instance = self._orig_call_stop  # type: ignore[assignment]
        ddns.sync = self._orig_ddns_sync  # type: ignore[assignment]
        shift.notify.send_all = self._orig_notify  # type: ignore[assignment]
        readiness.set_mock_probe(None)
        shift.engine.register_telemetry_provider(None)
        shift.engine.register_calibration_flusher(None)
        balance.register_telemetry_provider(None)

    def _add_server(
        self,
        label: str,
        iid: str,
        *,
        status: str = "Running",
        ip: str = "47.243.1.1",
        ipv6: str = "",
        traffic: float = 10.0,
        threshold: float = 180.0,
        quota: float = 200.0,
        ak: str = "",
    ) -> int:
        sid = repo.upsert_server(
            {
                "label": label,
                "access_key_id": ak or f"AK-{iid}",
                "access_key_secret": "mock-secret",
                "region_id": "cn-hongkong",
                "instance_id": iid,
                "quota_gb": quota,
                "threshold_gb": threshold,
                "stop_mode": "StopCharging",
                "force_stop": True,
            }
        )
        stopped_mode = "StopCharging" if status == "Stopped" else ""
        repo.update_server_runtime(
            sid,
            traffic=traffic,
            status=status,
            stopped_mode=stopped_mode,
            public_ip=ip if status == "Running" else "",
            public_ipv6=ipv6 if status == "Running" else "",
        )
        self.mock.register(
            iid, status=status, ip=ip, ipv6=ipv6, traffic=traffic, stopped_mode=stopped_mode
        )
        return sid

    def _add_zdt_group(
        self,
        s1: int,
        s2: int,
        *,
        anchor_at: int,
        hours_each: float = 1.0,
        prewarm_sec: int = 180,
        drain_sec: int = 120,
        health_check: dict[str, Any] | None = None,
        bind_dns: bool = True,
    ) -> int:
        gid = repo.upsert_group(
            {
                "name": "香港代理双机",
                "enabled": True,
                "failover_enabled": True,
                "anchor_at": anchor_at,
                "pipeline_mode": "zero_downtime",
                "prewarm_sec": prewarm_sec,
                "drain_sec": drain_sec,
                "health_check_json": json.dumps(health_check or {"type": "tcp", "port": 443, "consecutive": 3}),
                "members": [
                    {"server_id": s1, "hours": hours_each, "enabled": True},
                    {"server_id": s2, "hours": hours_each, "enabled": True},
                ],
            }
        )
        if bind_dns:
            dns.bind("proxy.example.com", dns.TARGET_GROUP, gid)
            self.mock.dns_records["proxy.example.com"] = "47.243.1.1"
            repo.set_dns_state("proxy.example.com", "47.243.1.1", ddns.STATUS_SYNCED)
        return gid


class TestZeroDowntimeShift(ZeroDowntimeBase):
    def test_1_prewarm_readiness_cutover_first_drain_softstop(self) -> None:
        """核心正向流水线：Pre-Warm -> 探活 3 次 -> 先切 DNS 再排空 -> 软停旧机 -> Settled。"""
        anchor = 1_760_000_000
        t_switch = anchor + 3600  # 1 小时后切到 B
        s1 = self._add_server("HK-1", "i-hk-1", status="Running", ip="47.243.1.1", traffic=20.0)
        s2 = self._add_server("HK-2", "i-hk-2", status="Stopped", ip="47.243.2.2", traffic=10.0)
        gid = self._add_zdt_group(s1, s2, anchor_at=anchor, prewarm_sec=180, drain_sec=120)

        # 当前班次先处于已结算稳态
        repo.upsert_run(gid, str(anchor), phase=shift.PHASE_SETTLED, duty_server_id=s1)
        flushed: list[int] = []
        shift.engine.register_calibration_flusher(lambda sid: flushed.append(sid))

        probe_calls: list[str] = []

        def ok_probe(ip: str, cfg: dict[str, Any], host: str) -> readiness.ProbeResult:
            probe_calls.append(ip)
            return readiness.ProbeResult(ok=True, latency_ms=12.0, detail="TCP 443 OK")

        readiness.set_mock_probe(ok_probe)
        config = repo.get_settings()
        tz = owners._timezone("Asia/Shanghai")
        group = repo.get_group(gid)
        assert group is not None

        # T - 120s：触发预热（拉起 HK-2，HK-1 保持运行）
        ts_pw = t_switch - 120
        r1 = shift.engine.reconcile_prewarm(
            group, config, dt.datetime.fromtimestamp(ts_pw, tz), ts_pw
        )
        self.assertEqual(r1["prewarm"], "starting")
        self.assertEqual(self.mock.ecs["i-hk-2"]["status"], "Running")
        self.assertEqual(self.mock.ecs["i-hk-1"]["status"], "Running")

        # 关键检查：此时当前班次日常巡检跑一轮，必须豁免正在预热的 HK-2，绝不能把它关掉！
        shift.engine.reconcile_group(
            group, config, dt.datetime.fromtimestamp(ts_pw + 1, tz), ts_pw + 1
        )
        self.assertEqual(self.mock.ecs["i-hk-2"]["status"], "Running")
        self.assertFalse(any(a[0] == "stop" for a in self.mock.actions))

        # 连续 3 次探活通过 -> prewarm_ready
        for i in range(3):
            res = shift.engine.reconcile_prewarm(
                group, config, dt.datetime.fromtimestamp(ts_pw + 5 + i * 2, tz), ts_pw + 5 + i * 2
            )
        self.assertEqual(res["prewarm"], "ready")
        next_run = repo.get_run(gid, str(t_switch)) or {}
        self.assertEqual(next_run.get("stage"), "prewarm_ready")
        self.assertGreater(int(next_run.get("readiness_ok_at") or 0), 0)

        # T - 4s：终检刷新 readiness_ok_at，确保 T 时刻零探活等待瞬切
        res_final = shift.engine.reconcile_prewarm(
            group, config, dt.datetime.fromtimestamp(t_switch - 4, tz), t_switch - 4
        )
        self.assertEqual(res_final["prewarm"], "final_ok")

        # T 时刻到达：切流！必须先改 DNS，绝不在切流前停旧机！
        self.mock.actions.clear()
        cut_res = shift.engine.reconcile_group(
            group, config, dt.datetime.fromtimestamp(t_switch, tz), t_switch, fast=True
        )
        self.assertEqual(cut_res["stage"], "draining_old")
        self.assertEqual(self.mock.dns_records["proxy.example.com"], "47.243.2.2")
        self.assertEqual(self.mock.ecs["i-hk-1"]["status"], "Running")
        # 校验动作顺序：只有 ddns，没有任何 stop！
        self.assertTrue(any(a[0] == "ddns" and a[2] == "47.243.2.2" for a in self.mock.actions))
        self.assertFalse(any(a[0] == "stop" for a in self.mock.actions))

        run_draining = repo.get_run(gid, str(t_switch)) or {}
        self.assertEqual(run_draining.get("phase"), shift.PHASE_DRAINING)
        self.assertEqual(int(run_draining.get("draining_server_id") or 0), s1)

        # T + 125s：排空结束 -> 触发探针落盘校准 + 优雅软停（ForceStop=False）
        stop_res = shift.engine.reconcile_group(
            group, config, dt.datetime.fromtimestamp(t_switch + 125, tz), t_switch + 125, fast=True
        )
        self.assertEqual(stop_res["stage"], "stopping_standby")
        self.assertIn(s1, flushed)
        stop_cmds = [a for a in self.mock.actions if a[0] == "stop"]
        self.assertEqual(len(stop_cmds), 1)
        self.assertEqual(stop_cmds[0], ("stop", "i-hk-1", "StopCharging", False))  # 强制软停！

        # 下一拍回读 HK-1 已 Stopped -> 结算完成
        settle_res = shift.engine.reconcile_group(
            group, config, dt.datetime.fromtimestamp(t_switch + 135, tz), t_switch + 135, fast=True
        )
        self.assertTrue(settle_res["ready"])
        run_done = repo.get_run(gid, str(t_switch)) or {}
        self.assertEqual(run_done.get("phase"), shift.PHASE_SETTLED)
        self.assertEqual(int(run_done.get("draining_server_id") or 0), 0)

    def test_2_readiness_timeout_aborts_zero_downtime(self) -> None:
        """新机端口探活连续超时 -> 切流前零中断中止（不改 DNS、保旧机、停新机+隔离+锁）。"""
        anchor = 1_760_000_000
        t_switch = anchor + 3600
        s1 = self._add_server("HK-1", "i-hk-1", status="Running", ip="47.243.1.1", traffic=20.0)
        s2 = self._add_server("HK-2", "i-hk-2", status="Running", ip="47.243.2.2", traffic=10.0)
        gid = self._add_zdt_group(s1, s2, anchor_at=anchor, prewarm_sec=0, drain_sec=120)
        readiness.set_mock_probe(
            lambda ip, cfg, host: readiness.ProbeResult(ok=False, error_kind="refused", detail="TCP 443 refused")
        )

        config = repo.get_settings()
        tz = owners._timezone("Asia/Shanghai")
        group = repo.get_group(gid)
        assert group is not None

        # 第 1 次进入探活（种下 ready_since 计时器）
        r1 = shift.engine.reconcile_group(
            group, config, dt.datetime.fromtimestamp(t_switch, tz), t_switch, fast=True
        )
        self.assertEqual(r1["stage"], "readiness_check")
        self.assertEqual(self.mock.dns_records["proxy.example.com"], "47.243.1.1")

        # 伪造 ready_since 已超时（> 90s）
        db.execute(
            "UPDATE flags SET created_at=? WHERE key LIKE ?",
            (int(time.time()) - 120, f"ready_since:{gid}:{t_switch}:%"),
        )
        self.mock.actions.clear()
        r2 = shift.engine.reconcile_group(
            group, config, dt.datetime.fromtimestamp(t_switch + 95, tz), t_switch + 95, fast=True
        )
        self.assertTrue(r2.get("rolled_back"))
        # 零中断核心断言：DNS 完全没动过，HK-1 保持运行，HK-2 被停机且隔离 120 分钟
        self.assertEqual(self.mock.dns_records["proxy.example.com"], "47.243.1.1")
        self.assertFalse(any(a[0] == "ddns" for a in self.mock.actions))
        self.assertEqual(self.mock.ecs["i-hk-1"]["status"], "Running")
        self.assertEqual(self.mock.ecs["i-hk-2"]["status"], "Stopped")
        self.assertTrue(shift.engine._is_quarantined(s2, t_switch + 95))
        self.assertTrue(repo.get_flag(f"shift_rollback_lock:{gid}:{t_switch}"))

        # 后续对账绝不反复尝试切回坏机 HK-2
        self.mock.actions.clear()
        shift.engine.reconcile_group(
            group, config, dt.datetime.fromtimestamp(t_switch + 150, tz), t_switch + 150
        )
        self.assertEqual(self.mock.ecs["i-hk-1"]["status"], "Running")
        self.assertEqual(self.mock.ecs["i-hk-2"]["status"], "Stopped")
        self.assertFalse(any(a[0] == "start" for a in self.mock.actions))

    def test_3_canary_auto_hot_rollback_and_cost_safety_override(self) -> None:
        """切流后 60s Canary 哨兵连续 3 次异常 -> 秒级热回滚；旧机逼近超限时安全覆盖突破回滚锁。"""
        anchor = 1_760_000_000
        t_switch = anchor + 3600
        s1 = self._add_server("HK-1", "i-hk-1", status="Running", ip="47.243.1.1", traffic=20.0)
        s2 = self._add_server("HK-2", "i-hk-2", status="Running", ip="47.243.2.2", traffic=10.0)
        gid = self._add_zdt_group(s1, s2, anchor_at=anchor, prewarm_sec=0, drain_sec=120)
        config = repo.get_settings()
        tz = owners._timezone("Asia/Shanghai")
        group = repo.get_group(gid)
        assert group is not None

        # 先通过 3 次探活完成切流进入排空
        readiness.set_mock_probe(
            lambda ip, cfg, host: readiness.ProbeResult(ok=True, latency_ms=10.0, detail="OK")
        )
        for i in range(3):
            res = shift.engine.reconcile_group(
                group, config, dt.datetime.fromtimestamp(t_switch + i * 2, tz), t_switch + i * 2, fast=True
            )
        self.assertEqual(res["stage"], "draining_old")
        self.assertEqual(self.mock.dns_records["proxy.example.com"], "47.243.2.2")

        # 切流后第 10s 开始，新机代理容器崩溃（探活失败）
        readiness.set_mock_probe(
            lambda ip, cfg, host: readiness.ProbeResult(ok=False, error_kind="refused", detail="conn refused")
        )
        # 失败 #1、#2：仍在观察期，不误回滚
        for i in range(2):
            r = shift.engine.reconcile_group(
                group, config, dt.datetime.fromtimestamp(t_switch + 10 + i * 2, tz), t_switch + 10 + i * 2, fast=True
            )
            self.assertEqual(r.get("stage"), "draining_old")
            self.assertEqual(self.mock.dns_records["proxy.example.com"], "47.243.2.2")

        # 失败 #3：自动触发 1-3s 热回滚！
        rb = shift.engine.reconcile_group(
            group, config, dt.datetime.fromtimestamp(t_switch + 16, tz), t_switch + 16, fast=True
        )
        self.assertTrue(rb.get("ok"))
        self.assertTrue(rb.get("hot_rollback"))
        self.assertEqual(rb.get("restored_server_id"), s1)
        self.assertEqual(self.mock.dns_records["proxy.example.com"], "47.243.1.1")
        self.assertEqual(self.mock.ecs["i-hk-1"]["status"], "Running")
        self.assertEqual(self.mock.ecs["i-hk-2"]["status"], "Stopped")
        self.assertTrue(shift.engine._is_quarantined(s2, t_switch + 16))
        run_rb = repo.get_run(gid, str(t_switch)) or {}
        self.assertEqual(run_rb.get("phase"), shift.PHASE_ROLLED_BACK)

        # 成本安全最高优先级覆盖：若回滚后的旧机 HK-1 跑超限（185 >= 180 GB），必须打破回滚锁停机/转移！
        self.mock.ecs["i-hk-1"]["traffic"] = 185.0
        readiness.set_mock_probe(
            lambda ip, cfg, host: readiness.ProbeResult(ok=True, latency_ms=10.0, detail="OK")
        )
        override_res = shift.engine.reconcile_group(
            group, config, dt.datetime.fromtimestamp(t_switch + 60, tz), t_switch + 60
        )
        # 因为 HK-1 超限且开启了 failover，应启动接替流程（不会让超限旧机无限烧钱）
        self.assertNotEqual(override_res.get("duty"), "HK-1")
        self.assertEqual(self.mock.ecs["i-hk-2"]["status"], "Running")

    def test_4_drain_telemetry_early_exit_and_cost_break(self) -> None:
        """排空期：探针确认空闲提前收口 + 旧机超限立即强停打断。"""
        anchor = 1_760_000_000
        t_switch = anchor + 3600
        s1 = self._add_server("HK-1", "i-hk-1", status="Running", ip="47.243.1.1", traffic=20.0)
        s2 = self._add_server("HK-2", "i-hk-2", status="Running", ip="47.243.2.2", traffic=10.0)
        gid = self._add_zdt_group(
            s1, s2, anchor_at=anchor, prewarm_sec=0, drain_sec=180, health_check={"type": "none"}
        )
        config = repo.get_settings()
        tz = owners._timezone("Asia/Shanghai")
        group = repo.get_group(gid)
        assert group is not None

        flushed: list[int] = []
        shift.engine.register_calibration_flusher(lambda sid: flushed.append(sid))
        shift.engine.register_telemetry_provider(
            lambda sid: {"online": True, "tcp": 1, "net_rx_bps": 100.0, "net_tx_bps": 200.0}
        )

        # 4a) 切流进入 180s 排空，但在 T+65s（超过 min_drain=60s）连续 3 拍空闲 -> 提前结束排空！
        r_cut = shift.engine.reconcile_group(
            group, config, dt.datetime.fromtimestamp(t_switch, tz), t_switch, fast=True
        )
        self.assertEqual(r_cut["stage"], "draining_old")

        for i in range(3):
            r_tick = shift.engine.reconcile_group(
                group, config, dt.datetime.fromtimestamp(t_switch + 65 + i * 5, tz), t_switch + 65 + i * 5, fast=True
            )
        self.assertEqual(r_tick["stage"], "stopping_standby")
        self.assertIn(s1, flushed)
        self.assertEqual(self.mock.ecs["i-hk-1"]["status"], "Stopped")

        # 4b) 新建场景：排空第 10s 时旧机撞流量红线 -> 无视排空剩余时间，立刻 urgent=True 强停！
        self.setUp()
        s1 = self._add_server("HK-1", "i-hk-1", status="Running", ip="47.243.1.1", traffic=20.0)
        s2 = self._add_server("HK-2", "i-hk-2", status="Running", ip="47.243.2.2", traffic=10.0)
        gid = self._add_zdt_group(
            s1, s2, anchor_at=anchor, prewarm_sec=0, drain_sec=180, health_check={"type": "none"}
        )
        group = repo.get_group(gid)
        assert group is not None
        shift.engine.reconcile_group(
            group, config, dt.datetime.fromtimestamp(t_switch, tz), t_switch, fast=True
        )
        self.mock.actions.clear()
        self.mock.ecs["i-hk-1"]["traffic"] = 185.0  # 撞线！
        r_break = shift.engine.reconcile_group(
            group, config, dt.datetime.fromtimestamp(t_switch + 10, tz), t_switch + 10
        )
        self.assertEqual(r_break["stage"], "stopping_standby")
        stop_cmds = [a for a in self.mock.actions if a[0] == "stop"]
        self.assertTrue(stop_cmds and stop_cmds[0][3] is True)  # urgent=True -> ForceStop=True

    def test_5_crash_recovery_and_probe_unplugged_degradation(self) -> None:
        """容器重启自愈：recover_inflight_runs 立刻接管排空态；未接探针时平滑退化为计时排空。"""
        anchor = 1_760_000_000
        t_switch = anchor + 3600
        s1 = self._add_server("HK-1", "i-hk-1", status="Running", ip="47.243.1.1")
        s2 = self._add_server("HK-2", "i-hk-2", status="Running", ip="47.243.2.2")
        gid = self._add_zdt_group(
            s1, s2, anchor_at=anchor, prewarm_sec=180, drain_sec=90, health_check={"type": "none"}
        )
        repo.upsert_run(
            gid,
            str(t_switch),
            phase=shift.PHASE_DRAINING,
            stage="draining_old",
            duty_server_id=s2,
            prev_duty_id=s1,
            draining_server_id=s1,
            cutover_at=t_switch,
            drain_until=t_switch + 90,
        )
        # 再造一条已作废的历史旧槽位 draining + running 事件，验证启动自愈自动清理它而保留当前槽位
        stale_eid = repo.add_event(
            "manual",
            "手动换班进行中",
            "旧机排空剩余 19s",
            group_id=gid,
            status="running",
        )
        repo.upsert_run(
            gid,
            str(anchor - 7200),
            phase=shift.PHASE_DRAINING,
            stage="draining_old",
            event_id=stale_eid,
            duty_server_id=s1,
            draining_server_id=s2,
            drain_until=t_switch - 3500,
        )
        # 模拟进程刚重启（内存清空）
        with shift.engine._await_guard:
            shift.engine._awaiting.clear()
            shift.engine._next_poll_at.clear()

        recovered = shift.engine.recover_inflight_runs(now_ts=t_switch + 5)
        self.assertEqual(recovered, 1)
        self.assertIn(gid, shift.engine.awaiting_groups())
        wait_s = shift.engine.next_shift_wakeup_seconds()
        self.assertLessEqual(wait_s, 2.5)
        stale_ev = repo.get_event(stale_eid) or {}
        self.assertEqual(stale_ev.get("status"), "done")
        stale_run = repo.get_run(gid, str(anchor - 7200)) or {}
        self.assertEqual(stale_run.get("phase"), shift.PHASE_SETTLED)
        self.assertEqual(int(stale_run.get("draining_server_id") or 0), 0)

        # 未接探针（telemetry_provider=None）下计时到期平滑完成
        shift.engine.register_telemetry_provider(None)
        group = repo.get_group(gid)
        assert group is not None
        tz = owners._timezone("Asia/Shanghai")
        r_mid = shift.engine.reconcile_group(
            group, repo.get_settings(), dt.datetime.fromtimestamp(t_switch + 50, tz), t_switch + 50, fast=True
        )
        self.assertEqual(r_mid["stage"], "draining_old")
        r_end = shift.engine.reconcile_group(
            group, repo.get_settings(), dt.datetime.fromtimestamp(t_switch + 95, tz), t_switch + 95, fast=True
        )
        self.assertEqual(r_end["stage"], "stopping_standby")

    def test_6_api_atomic_rollback_soft_hold_and_heartbeat(self) -> None:
        """API 集成：创建无损组、软锁安全解封、一键回滚接口、指定目标手切、Fuse 心跳新字段。"""
        # 初始化管理员以便通过 TestClient 登录
        repo.set_settings(
            {
                "initialized": "1",
                "admin_username": "admin",
                "admin_password": security.hash_password("SuperSecret123!"),
                "api_token": "readonly-test-token-1234",
            }
        )
        s1 = self._add_server("HK-1", "i-hk-1", status="Running", ip="47.243.1.1", traffic=50.0)
        s2 = self._add_server("HK-2", "i-hk-2", status="Running", ip="47.243.2.2", traffic=40.0)

        client = TestClient(app_main.app)
        login_r = client.post("/api/v1/auth/login", json={"username": "admin", "password": "SuperSecret123!"})
        self.assertEqual(login_r.status_code, 200)
        csrf = client.cookies.get(settings.CSRF_COOKIE, "")
        headers = {"X-CDT-CSRF": csrf}

        # 创建无损换班组
        now_i = int(time.time())
        create_r = client.post(
            "/api/v1/groups",
            headers=headers,
            json={
                "name": "API无损测试组",
                "enabled": True,
                "failover_enabled": True,
                "anchor_at": now_i - 3600,
                "pipeline_mode": "zero_downtime",
                "prewarm_sec": 180,
                "drain_sec": 120,
                "health_check": {"type": "tcp", "port": 443, "consecutive": 3},
                "canary_domain": "canary.example.com",
                "members": [
                    {"server_id": s1, "hours": 1, "enabled": True},
                    {"server_id": s2, "hours": 1, "enabled": True},
                ],
            },
        )
        self.assertEqual(create_r.status_code, 200, create_r.text)
        gid = int(create_r.json()["id"])
        dns.bind("proxy.example.com", dns.TARGET_GROUP, gid)

        # 模拟当前处于排空态（当班 s2，旧机 s1 带有探针 24h 软锁，但官方 CDT 安全 50/180 GB）
        picked = owners.duty_at(repo.get_group(gid), now_i)  # type: ignore[arg-type]
        assert picked is not None
        slot_key = str(picked[1])
        cur_id = int(picked[0]["server_id"])
        other_id = s1 if cur_id == s2 else s2
        guard.set_hold(other_id, reason="probe_prestop", seconds=86400)
        self.assertTrue(guard.is_held(other_id))
        repo.upsert_run(
            gid,
            slot_key,
            phase=shift.PHASE_DRAINING,
            stage="draining_old",
            duty_server_id=cur_id,
            prev_duty_id=other_id,
            draining_server_id=other_id,
            cutover_at=now_i - 10,
            drain_until=now_i + 110,
        )

        # 校验 GET /api/v1/groups 暴露新字段与 can_rollback=True
        list_r = client.get("/api/v1/groups")
        self.assertEqual(list_r.status_code, 200)
        g_item = next(g for g in list_r.json()["items"] if g["id"] == gid)
        self.assertEqual(g_item["pipeline_mode"], "zero_downtime")
        self.assertEqual(g_item["state"], "draining")
        self.assertTrue(g_item["can_rollback"])
        self.assertEqual(g_item["canary_domain"], "canary.example.com")

        # 校验心跳接口带 shift_role / shift_epoch / allow_untrap
        # 回滚前 other_id 处于排空态且挂着 probe_prestop 软锁，allow_untrap 必须为 False（防误解封）
        hb_r = client.get(
            f"/api/v1/fuse/heartbeat/{other_id}",
            headers={"Authorization": "Bearer readonly-test-token-1234"},
        )
        self.assertEqual(hb_r.status_code, 200, hb_r.text)
        hb_data = hb_r.json()
        self.assertEqual(hb_data["shift_role"], "draining")
        self.assertFalse(hb_data["allow_untrap"])

        # 校验短命令安装接口 GET /api/v1/fuse/install/{id}
        tok_r = client.get("/api/v1/fuse/token")
        self.assertEqual(tok_r.status_code, 200, tok_r.text)
        fuse_tok = tok_r.json()["token"]
        client_anon = TestClient(app_main.app)
        self.assertEqual(client_anon.get(f"/api/v1/fuse/install/{other_id}").status_code, 401)
        inst_r = client_anon.get(
            f"/api/v1/fuse/install/{other_id}",
            headers={
                "Authorization": f"Bearer {fuse_tok}",
                "X-Forwarded-Proto": "https",
                "Host": "guard.example.com",
            },
        )
        self.assertEqual(inst_r.status_code, 200, inst_r.text)
        self.assertIn("text/x-shellscript", inst_r.headers.get("content-type", ""))
        self.assertIn("GUARD_URL='https://guard.example.com'", inst_r.text)
        self.assertIn("@reboot", inst_r.text)
        self.assertIn("DOCKER-USER", inst_r.text)

        # 调用原生一键回滚 API -> 自动安全解除 probe_prestop 软锁、DNS 切回 other_id
        rb_r = client.post(
            f"/api/v1/groups/{gid}/rollback",
            headers=headers,
            json={"reason": "manual_redteam_test"},
        )
        self.assertEqual(rb_r.status_code, 200, rb_r.text)
        rb_json = rb_r.json()["result"]
        self.assertTrue(rb_json["ok"])
        self.assertEqual(rb_json["restored_server_id"], other_id)
        self.assertFalse(guard.is_held(other_id))  # 软锁已安全解除！

        # 回滚后 other_id 恢复当班且官方 CDT 安全、无临时锁 -> allow_untrap 为 True，防重启自锁
        hb_after = client.get(
            f"/api/v1/fuse/heartbeat/{other_id}",
            headers={"Authorization": "Bearer readonly-test-token-1234"},
        )
        self.assertEqual(hb_after.status_code, 200)
        self.assertEqual(hb_after.json()["shift_role"], "duty")
        self.assertTrue(hb_after.json()["allow_untrap"])

        # 校验指定目标手动切班（target_server_id）
        sw_r = client.post(
            f"/api/v1/groups/{gid}/switch",
            headers=headers,
            json={"target_server_id": cur_id},
        )
        self.assertEqual(sw_r.status_code, 200, sw_r.text)
        picked_after = owners.actual_duty(repo.get_group(gid), time.time())  # type: ignore[arg-type]
        self.assertIsNotNone(picked_after)
        self.assertEqual(int(picked_after[0]["server_id"]), cur_id)

    def test_7_p0_hardening_ssrf_dns_alidns_stall_balance_fuse_probe(self) -> None:
        """P0/P1 各子系统加固项单项精确回归。"""
        # 7a) Readiness SSRF 拦截内网 IP
        old_dry = settings.DRY_RUN
        try:
            settings.DRY_RUN = False
            res_priv = readiness.probe_once("127.0.0.1", {"type": "tcp", "port": 80})
            self.assertFalse(res_priv.ok)
            self.assertEqual(res_priv.error_kind, "invalid_ip")
        finally:
            settings.DRY_RUN = old_dry

        # 7b) 多记录并发同步部分失败 -> 自动裂脑回滚
        repo.set_settings({"ddns_records": '["a.example.com","b.example.com"]'})
        dns.sync_registry(repo.get_settings())
        self.mock.dns_records["a.example.com"] = "47.243.1.1"
        self.mock.dns_records["b.example.com"] = "47.243.1.1"
        repo.set_dns_state("a.example.com", "47.243.1.1", ddns.STATUS_SYNCED)
        repo.set_dns_state("b.example.com", "47.243.1.1", ddns.STATUS_SYNCED)
        self.mock.dns_fail.add("b.example.com")

        _names, _results, rolled = dns.sync_records_atomic(
            ["a.example.com", "b.example.com"],
            repo.get_settings(),
            ip_v4="47.243.2.2",
            verify=True,
            rollback_on_partial=True,
        )
        self.assertTrue(rolled)
        # a.example.com 必须已被回滚回 47.243.1.1，防止裂脑
        self.assertEqual(self.mock.dns_records["a.example.com"], "47.243.1.1")
        self.mock.dns_fail.clear()

        # 7c) P0-4 stall 故障转移必须过滤掉处于临时锁的候选机
        anchor = 1_760_000_000
        s1 = self._add_server("S1", "i-s1", status="Stopped", ip="47.243.1.1", traffic=10.0)
        s2 = self._add_server("S2", "i-s2", status="Stopped", ip="47.243.2.2", traffic=10.0)
        gid = repo.upsert_group(
            {
                "name": "Stall过滤测试",
                "enabled": True,
                "failover_enabled": True,
                "anchor_at": anchor,
                "pipeline_mode": "legacy",
                "members": [
                    {"server_id": s1, "hours": 12, "enabled": True},
                    {"server_id": s2, "hours": 12, "enabled": True},
                ],
            }
        )
        guard.set_hold(s2, reason="probe_prestop", seconds=3600)
        # 让 s1 已连续 3 次尝试拉起失败，但 s2 处于临时锁 -> 不应选 s2！
        db.execute(
            "INSERT INTO flags(key, created_at, value) VALUES(?,?,?)",
            (f"duty_tries:{gid}:{anchor}", int(time.time()), settings.DUTY_START_TRIES),
        )
        db.execute(
            "INSERT INTO flags(key, created_at, value) VALUES(?,?,?)",
            (f"duty_stall:{gid}:{anchor}", int(time.time()) - 400, 1),
        )
        self.mock.start_instance = lambda s: (_ for _ in ()).throw(RuntimeError("stockout"))  # type: ignore[assignment]
        aliyun.start_instance = self.mock.start_instance  # type: ignore[assignment]
        group = repo.get_group(gid)
        assert group is not None
        shift.engine.reconcile_group(
            group,
            repo.get_settings(),
            dt.datetime.fromtimestamp(anchor + 100, owners._timezone("Asia/Shanghai")),
            anchor + 100,
        )
        self.assertTrue(repo.get_flag(f"stall_nocand:{gid}:{anchor}"))
        self.assertEqual(self.mock.ecs["i-s2"]["status"], "Stopped")
        aliyun.start_instance = self.mock.start_instance = _ClusterMock.start_instance.__get__(self.mock, _ClusterMock)  # type: ignore[assignment]

        # 7d) Balance 优雅排空（drain_sec=120）：切流后暂不停旧机，排空结束后软停
        b1 = self._add_server("B1", "i-b1", status="Running", ip="47.243.3.1", traffic=40.0)
        b2 = self._add_server("B2", "i-b2", status="Running", ip="47.243.3.2", traffic=10.0)
        bgid = repo.upsert_balance_group(
            {
                "name": "均衡排空组",
                "enabled": True,
                "diff_gb": 10.0,
                "interval_minutes": 60,
                "cooldown_minutes": 0,
                "failover_enabled": True,
                "drain_sec": 120,
                "members": [
                    {"server_id": b1, "off_action": "stop", "enabled": True},
                    {"server_id": b2, "off_action": "stop", "enabled": True},
                ],
            }
        )
        now_b = 1_760_100_000
        repo.upsert_balance_state(
            bgid,
            duty_server_id=b1,
            phase="idle",
            cycle_key=balance._month_key(now_b, owners._timezone("Asia/Shanghai")),
            next_eval_at=now_b - 10,
        )
        self.mock.actions.clear()
        bgroup = repo.get_balance_group(bgid)
        assert bgroup is not None
        # 第 1 拍触发切换 -> 立刻走 _advance -> _settle（因为 b2 已 Running）进入排空，B1 保持 Running！
        balance._reconcile(bgroup, repo.get_settings(), now_b)
        balance._reconcile(bgroup, repo.get_settings(), now_b + 1, fast=True)
        bst = repo.get_balance_state(bgid) or {}
        self.assertEqual(bst.get("phase"), "settling")
        self.assertEqual(bst.get("stage"), "draining_old")
        self.assertEqual(self.mock.ecs["i-b1"]["status"], "Running")
        # 排空到期（+125s）才软停 B1
        balance._reconcile(bgroup, repo.get_settings(), now_b + 125, fast=True)
        self.assertEqual(self.mock.ecs["i-b1"]["status"], "Stopped")

        # 7e) Fuse 失联自保脚本加固校验（含 VNC 短命令）
        s_row = repo.get_server(b1)
        assert s_row is not None
        fres = fuse.build_fuse_script(
            s_row,
            guard_url="https://guard.example.com",
            api_token="tok-123456",
            action="block_outbound",
        )
        script = fres["script"]
        for needle in ("flock -n", "flock -x", "DOCKER-USER", "--boot-sync", "allow_untrap", 'mv -f "$tmp_state" "$STATE_FILE"'):
            self.assertIn(needle, script, f"fuse script missing {needle}")
        self.assertNotIn("flock -w", script)
        self.assertIn("@reboot", fres["install_cmd"])
        self.assertLess(len(fres["short_install_cmd"]), 200)
        self.assertEqual(
            fres["short_install_cmd"],
            f'curl -fsSL -H "Authorization: Bearer tok-123456" "https://guard.example.com/api/v1/fuse/install/{b1}" | sh',
        )
        self.assertIn("@reboot", fres["installer_script"])
        self.assertIn("__CDT_GUARD_FUSE_EOF__", fres["installer_script"])

        # 7f) Probe 共享池预热防双停校验 + 只读内存遥测
        p1 = self._add_server("P1", "i-p1", status="Running", ip="47.243.4.1", traffic=160.0, ak="AK-SHARED-POOL")
        p2 = self._add_server("P2", "i-p2", status="Running", ip="47.243.4.2", traffic=160.0, ak="AK-SHARED-POOL")
        p1_srv = repo.get_server(p1)
        p2_srv = repo.get_server(p2)
        assert p1_srv is not None and p2_srv is not None
        now_p = time.time()
        repo.set_settings({"probe_enabled": "1", "probe_url": "https://probe.example.com", "probe_assist_stop": "1"})
        with probe._lock:
            probe._anchors.clear()
            probe._tx_tracks.clear()
            probe._assist_stopped_at.clear()
        probe.inject_snapshot(
            [
                {
                    "id": 901,
                    "name": "P1",
                    "ip": "47.243.4.1",
                    "online": True,
                    "last_seen": int(now_p),
                    "total_tx": 10 * probe.GIB,
                    "metrics": {"tcp": 12, "udp": 3, "net_rx": 1000.0, "net_tx": 50000.0, "uptime": 3600},
                },
                {
                    "id": 902,
                    "name": "P2",
                    "ip": "47.243.4.2",
                    "online": True,
                    "last_seen": int(now_p),
                    "total_tx": 1 * probe.GIB,
                    "metrics": {"tcp": 0, "udp": 0, "net_rx": 0.0, "net_tx": 0.0, "uptime": 60},
                },
            ],
            hub_url="https://probe.example.com",
            now_ts=now_p - 600,
        )
        # 第一次建立基线，随后仅给 P1 推高 +25 GB 出向（P2 为零增量的预热接班机）
        probe.evaluate_assist_stop([p1_srv, p2_srv], repo.get_settings(), now_ts=now_p - 600)
        with probe._lock:
            probe._state["nodes"][0]["total_tx"] = 35 * probe.GIB
        cands = probe.evaluate_assist_stop([p1_srv, p2_srv], repo.get_settings(), now_ts=now_p)
        cand_ids = [int(s["id"]) for s, _ in cands]
        self.assertIn(p1, cand_ids)
        self.assertNotIn(p2, cand_ids)  # 零增量预热兄弟绝不能被共享池流量连坐双停！

        # 只读内存遥测（0 网络 / 0 磁盘 IO）
        tel = probe.server_telemetry(p1)
        self.assertIsNotNone(tel)
        self.assertEqual(tel["tcp"], 12)
        self.assertIsNone(probe.server_telemetry(999999))
        with probe._lock:
            probe._anchors.clear()
            probe._tx_tracks.clear()
            probe._assist_stopped_at.clear()
            probe._state["nodes"] = []

    def test_8_edit_preserves_multiday_anchor_and_alarm_detects_duty_mismatch(self) -> None:
        """v1.1.1 回归：编辑多天轮班组不重算未改的 anchor_time；同 slot_key 撞车时闹钟立即切流。"""
        repo.set_settings(
            {
                "initialized": "1",
                "admin_username": "admin",
                "admin_password": security.hash_password("SuperSecret123!"),
            }
        )
        s1 = self._add_server("HK-1", "i-hk-1", status="Stopped", ip="47.243.1.1", traffic=10.0)
        s2 = self._add_server("HK-2", "i-hk-2", status="Running", ip="47.243.2.2", traffic=15.0)
        tz = owners._timezone("Asia/Shanghai")
        now_dt = dt.datetime.now(tz).replace(second=0, microsecond=0)
        # 48h 双机轮换（每台 24h），锚点在昨天同一时间 -> 当前理论当班应为第 2 台 HK-2
        yesterday_anchor = int((now_dt - dt.timedelta(hours=30)).timestamp())
        anchor_hhmm = dt.datetime.fromtimestamp(yesterday_anchor, tz).strftime("%H:%M")
        gid = self._add_zdt_group(
            s1, s2, anchor_at=yesterday_anchor, hours_each=24.0, prewarm_sec=180, drain_sec=60
        )

        client = TestClient(app_main.app)
        login_r = client.post("/api/v1/auth/login", json={"username": "admin", "password": "SuperSecret123!"})
        self.assertEqual(login_r.status_code, 200)
        headers = {"X-CDT-CSRF": client.cookies.get(settings.CSRF_COOKIE, "")}

        # 编辑保存组（传入未修改的 anchor_time），48h 周期的 anchor_at 绝不能被重算到今天导致翻转当班
        save_r = client.post(
            "/api/v1/groups",
            headers=headers,
            json={
                "id": gid,
                "name": "香港代理双机",
                "enabled": True,
                "failover_enabled": True,
                "cycle": "day",
                "anchor_time": anchor_hhmm,
                "pipeline_mode": "zero_downtime",
                "prewarm_sec": 180,
                "drain_sec": 60,
                "health_check": {"type": "none"},
                "members": [
                    {"server_id": s1, "hours": 24, "enabled": True},
                    {"server_id": s2, "hours": 24, "enabled": True},
                ],
            },
        )
        self.assertEqual(save_r.status_code, 200, save_r.text)
        saved_group = repo.get_group(gid)
        assert saved_group is not None
        self.assertEqual(int(saved_group["anchor_at"]), yesterday_anchor)
        picked_now = owners.duty_at(saved_group, time.time())
        assert picked_now is not None
        self.assertEqual(int(picked_now[0]["server_id"]), s2)

        # 场景 B：若同 slot_key 下残留了旧当班(s1)的 settled 记录，而现在应由 s2 当班，
        # tick_shift_alarms 必须立刻识别 duty_server_id 不一致并推进切流，不能傻等 5 分钟巡检。
        self.mock.ecs["i-hk-2"]["status"] = "Stopped"
        self.mock.ecs["i-hk-1"]["status"] = "Running"
        repo.update_server_runtime(s2, status="Stopped", public_ip="")
        repo.update_server_runtime(s1, status="Running", public_ip="47.243.1.1")
        slot_key = str(picked_now[1])
        repo.upsert_run(
            gid,
            slot_key,
            phase=shift.PHASE_SETTLED,
            duty_server_id=s1,
            standby_server_ids=str(s2),
        )
        self.mock.actions.clear()
        shift.engine.tick_shift_alarms(now_ts=time.time())
        self.assertEqual(self.mock.ecs["i-hk-2"]["status"], "Running")
        self.assertTrue(any(a == ("start", "i-hk-2") for a in self.mock.actions))

    def test_9_superseded_manual_drain_event_closed_on_slot_change(self) -> None:
        """v1.1.4 回归：手动换班排空中编辑修改对齐时刻切入新槽位，旧 running 事件与旧槽位立即收尾不转圈。"""
        repo.set_settings(
            {
                "initialized": "1",
                "admin_username": "admin",
                "admin_password": security.hash_password("SuperSecret123!"),
            }
        )
        s1 = self._add_server("HK-1", "i-hk-1", status="Running", ip="47.243.1.1", traffic=10.0)
        s2 = self._add_server("HK-2", "i-hk-2", status="Running", ip="47.243.2.2", traffic=15.0)
        now_i = int(time.time())
        gid = self._add_zdt_group(
            s1, s2, anchor_at=now_i - 3600, hours_each=24.0, prewarm_sec=180, drain_sec=120
        )
        picked = owners.duty_at(repo.get_group(gid), now_i)  # type: ignore[arg-type]
        assert picked is not None
        old_slot = str(picked[1])
        old_eid = repo.add_event(
            "manual",
            "手动换班进行中",
            "旧机排空剩余 19s",
            group_id=gid,
            status="running",
        )
        repo.upsert_run(
            gid,
            old_slot,
            phase=shift.PHASE_DRAINING,
            stage="draining_old",
            manual=1,
            event_id=old_eid,
            duty_server_id=s1,
            prev_duty_id=s2,
            draining_server_id=s2,
            cutover_at=now_i - 101,
            drain_until=now_i + 19,
        )

        # 编辑保存换班组并修改对齐时刻 -> 产生新槽位并清掉旧槽位与 running 事件
        client = TestClient(app_main.app)
        login_r = client.post("/api/v1/auth/login", json={"username": "admin", "password": "SuperSecret123!"})
        self.assertEqual(login_r.status_code, 200)
        headers = {"X-CDT-CSRF": client.cookies.get(settings.CSRF_COOKIE, "")}
        tz = owners._timezone("Asia/Shanghai")
        new_hhmm = dt.datetime.fromtimestamp(now_i - 600, tz).strftime("%H:%M")
        save_r = client.post(
            "/api/v1/groups",
            headers=headers,
            json={
                "id": gid,
                "name": "香港代理双机",
                "enabled": True,
                "failover_enabled": True,
                "cycle": "day",
                "anchor_time": new_hhmm,
                "pipeline_mode": "zero_downtime",
                "prewarm_sec": 180,
                "drain_sec": 120,
                "health_check": {"type": "none"},
                "members": [
                    {"server_id": s1, "hours": 24, "enabled": True},
                    {"server_id": s2, "hours": 24, "enabled": True},
                ],
            },
        )
        self.assertEqual(save_r.status_code, 200, save_r.text)
        ev = repo.get_event(old_eid) or {}
        self.assertEqual(ev.get("status"), "done")
        self.assertIn("已取消", str(ev.get("title") or ""))
        old_run = repo.get_run(gid, old_slot) or {}
        self.assertEqual(old_run.get("phase"), shift.PHASE_SETTLED)
        self.assertEqual(int(old_run.get("draining_server_id") or 0), 0)

    def test_10_ddns_synced_before_stopping_standby_and_rollback_guard(self) -> None:
        """短时间连续翻转排班或热回滚 DDNS 失败时，绝不在域名仍指向旧机时先把它停掉。"""
        from unittest import mock
        s1 = self._add_server("HK-1", "i-hk-ddns-1", ip="203.0.113.1", status="Running", traffic=100.0)
        s2 = self._add_server("HK-2", "i-hk-ddns-2", ip="203.0.113.2", status="Running", traffic=78.0)
        repo.set_settings({"ddns_enabled": "1", "ddns_provider": "cloudflare", "ddns_cf_token": "tok", "ddns_records": '["hk.example.com"]'})
        dns.sync_registry(repo.get_settings())
        gid = repo.upsert_group(
            {
                "name": "香港双机",
                "enabled": True,
                "failover_enabled": True,
                "cycle": "day",
                "pipeline_mode": "zero_downtime",
                "prewarm_sec": 180,
                "drain_sec": 120,
                "health_check": {"type": "none"},
                "members": [
                    {"server_id": s1, "hours": 24, "enabled": True},
                    {"server_id": s2, "hours": 24, "enabled": True},
                ],
            }
        )
        repo.bind_dns_record("hk.example.com", dns.TARGET_GROUP, gid)

        now_ts = time.time()
        tz = owners._timezone("Asia/Shanghai")
        now_dt = dt.datetime.fromtimestamp(now_ts, tz)
        group = repo.get_group(gid) or {}
        picked = shift.actual_duty(group, now_ts)
        assert picked is not None
        duty_id = int(picked[0]["server_id"])
        standby_id = s2 if duty_id == s1 else s1
        duty_ip = "203.0.113.1" if duty_id == s1 else "203.0.113.2"
        standby_ip = "203.0.113.2" if duty_id == s1 else "203.0.113.1"
        slot_key = str(picked[1])

        repo.set_dns_state("hk.example.com", standby_ip, "✅ 已同步")
        repo.upsert_run(gid, slot_key, phase=shift.PHASE_SETTLED, duty_server_id=duty_id)

        # Case A: 稳态纠偏时 DDNS 仍指着非当班机 -> 必须先切回 DDNS 成功，再下发停机
        call_order: list[str] = []

        def fake_sync_ok(srv, cfg, kind, tid, ip=None, verify=False):  # noqa: ARG001
            call_order.append("ddns")
            repo.set_dns_state("hk.example.com", duty_ip, "✅ 已同步")
            return dns.DDNSReport(
                detail=f"hk.example.com：{standby_ip} → {duty_ip}",
                brief="✅ 已更新",
                status="✅ 已同步",
            )

        def fake_stop_track(srv, *args, **kwargs):  # noqa: ARG001
            rec = repo.get_dns_record("hk.example.com") or {}
            self.assertEqual(rec.get("last_ip"), duty_ip, "停非当班前 DDNS 必须已切回当班 IP")
            call_order.append(f"stop:{int(srv['id'])}")
            return "StopCharging"

        with (
            mock.patch.object(shift, "parallel_refresh", return_value={}),
            mock.patch.object(shift.engine, "_sync_ddns", side_effect=fake_sync_ok),
            mock.patch.object(shift, "stop_server_by_pref", side_effect=fake_stop_track),
        ):
            shift.engine.reconcile_group(repo.get_group(gid) or {}, repo.get_settings(), now_dt, now_ts)
        self.assertEqual(call_order, ["ddns", f"stop:{standby_id}"])

        # Case B: DDNS 切回失败且非当班未超限 -> 暂缓停机，保持加速等待重试
        repo.set_dns_state("hk.example.com", standby_ip, "✅ 已同步")
        repo.upsert_run(gid, slot_key, phase=shift.PHASE_SETTLED, duty_server_id=duty_id)
        shift.engine._clear_awaiting(gid)
        fail_report = dns.DDNSReport(
            detail="hk.example.com：更新失败",
            brief="❌ 更新失败",
            status="❌ 更新失败",
        )
        with (
            mock.patch.object(shift, "parallel_refresh", return_value={}),
            mock.patch.object(shift.engine, "_sync_ddns", return_value=fail_report),
            mock.patch.object(shift, "stop_server_by_pref") as mock_stop,
        ):
            res = shift.engine.reconcile_group(repo.get_group(gid) or {}, repo.get_settings(), now_dt, now_ts)
        mock_stop.assert_not_called()
        self.assertFalse(res.get("ready"))
        self.assertIn(gid, shift.engine._awaiting)

        # Case C: 热回滚时 DDNS 回写失败且 failed_new 未超限 -> 不提前停机、不关闭加速通道
        shift.engine._clear_awaiting(gid)
        srv_duty = repo.get_server(duty_id, decrypt_secret=True) or {}
        srv_standby = repo.get_server(standby_id, decrypt_secret=True) or {}
        with (
            mock.patch.object(shift.engine, "_cutover_dns_zero_downtime", return_value=(fail_report, False, 60)),
            mock.patch.object(shift, "stop_server_by_pref") as mock_rb_stop,
        ):
            shift.engine._execute_hot_rollback(
                group=repo.get_group(gid) or {},
                config=repo.get_settings(),
                slot_key=slot_key,
                now_ts=now_ts,
                failed_new=srv_standby,
                restore_old=srv_duty,
                event_id=0,
                reason="test_ddns_fail",
                quarantine_minutes=15,
                keep_failed_running=False,
                notify_enabled=False,
            )
        mock_rb_stop.assert_not_called()
        self.assertIn(gid, shift.engine._awaiting)


if __name__ == "__main__":
    unittest.main(verbosity=2)
