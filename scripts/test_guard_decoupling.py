"""Stage 3 架构解耦与边界隔离专项测试。

验证：
1. AST 静态扫描：app/ 下零循环依赖，严格遵守 Layer 0/1/2/3 单向边界；
2. 拔掉探针（probe_enabled=0）：官方 CDT 底座独立完成闲散停机、单机保活与均衡防超限；
3. 探针 Hub 502 崩溃隔离：动态变频异常时安全退回用户基础巡检周期，fuse 心跳仍正常输出官方锚点；
4. 底座统一预停机裁决（guard.request_prestop）：per-server 互斥锁、官方 Double-Check 跨月撤销、
   servers.hold_until 持久化通用锁、有健康备用机走无感故障转移、无备用机立即强停。
"""

from __future__ import annotations

import ast
import atexit
import datetime as dt
import os
from pathlib import Path
import shutil
import sys
import tempfile
import threading
import time
import unittest
from unittest import mock

_TMP_DIR = tempfile.mkdtemp(prefix="cdt-guard-decouple-")
os.environ["CDT_DATA_DIR"] = _TMP_DIR
os.environ["CDT_DRY_RUN"] = "0"

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from app import aliyun, balance, db, guard, keepalive, notify, owners, probe, repo, scheduler  # noqa: E402


def _cleanup() -> None:
    try:
        conn = getattr(db._local, "conn", None)
        if conn is not None:
            conn.close()
    except Exception:
        pass
    shutil.rmtree(_TMP_DIR, ignore_errors=True)


atexit.register(_cleanup)


def _reset_db() -> None:
    conn = db.connect()
    for tbl in (
        "servers",
        "keepalives",
        "shift_members",
        "shift_runs",
        "shift_groups",
        "balance_members",
        "balance_state",
        "balance_groups",
        "dns_records",
        "events",
        "flags",
        "revoked_sessions",
        "traffic_samples",
        "probe_calibrations",
        "api_tokens",
        "settings",
    ):
        conn.execute(f"DELETE FROM {tbl}")
    for k, v in db.DEFAULTS.items():
        conn.execute("INSERT INTO settings(key, value) VALUES(?, ?)", (k, v))


def _add_server(label: str, *, used_gb: float = 10.0, threshold_gb: float = 180.0, status: str = "Running") -> dict:
    sid = repo.upsert_server(
        {
            "label": label,
            "access_key_id": f"LTAI_{label}",
            "access_key_secret": f"SEC_{label}",
            "region_id": "cn-hongkong",
            "instance_id": f"i-{label}",
            "quota_gb": 200.0,
            "threshold_gb": threshold_gb,
        }
    )
    repo.update_server_runtime(sid, traffic=used_gb, status=status, public_ip="47.243.1.1")
    srv = repo.get_server(sid, decrypt_secret=True)
    assert srv is not None
    return srv


class TestGuardDecoupling(unittest.TestCase):
    def setUp(self) -> None:
        db.init_db()
        _reset_db()
        probe.reset_runtime_state()

    def test_01_ast_import_graph_is_acyclic_and_layered(self) -> None:
        app_dir = ROOT / "app"
        modules = {p.stem for p in app_dir.glob("*.py")}
        graph: dict[str, set[str]] = {}
        for p in sorted(app_dir.glob("*.py")):
            tree = ast.parse(p.read_text(encoding="utf-8"))
            deps: set[str] = set()
            for node in ast.walk(tree):
                if isinstance(node, ast.ImportFrom) and node.level == 1:
                    if node.module:
                        deps.add(node.module)
                    else:
                        for alias in node.names:
                            if alias.name in modules:
                                deps.add(alias.name)
            graph[p.stem] = deps

        # 全仓零环校验
        state = {m: 0 for m in graph}
        cycles: list[list[str]] = []

        def dfs(node: str, stack: list[str]) -> None:
            state[node] = 1
            for nxt in sorted(graph.get(node, set())):
                if state.get(nxt, 0) == 1:
                    cycles.append(stack[stack.index(nxt):] + [nxt])
                elif state.get(nxt, 0) == 0:
                    dfs(nxt, stack + [nxt])
            state[node] = 2

        for mod in sorted(graph):
            if state[mod] == 0:
                dfs(mod, [mod])

        self.assertEqual(cycles, [], f"检测到循环依赖：{cycles}")

        # 严格单向边界契约
        self.assertNotIn("shift", graph["balance"])
        self.assertNotIn("probe", graph["balance"])
        self.assertNotIn("probe", graph["shift"])
        self.assertNotIn("probe", graph["keepalive"])
        self.assertNotIn("shift", graph["keepalive"])
        self.assertNotIn("balance", graph["keepalive"])
        self.assertNotIn("shift", graph["dns"])
        self.assertNotIn("balance", graph["dns"])
        for forbidden in ("probe", "fuse", "dns", "shift", "balance", "keepalive"):
            self.assertNotIn(forbidden, graph["guard"], f"底座 guard 不应反向依赖 {forbidden}")

    def test_02_unplugged_probe_base_operates_independently(self) -> None:
        """拔掉探针（probe_enabled=0）时，官方 CDT 底座独立完成闲散超限停机与单机保活。"""
        repo.set_settings({"probe_enabled": "0", "probe_url": "", "reconcile_interval": "90"})
        idle = _add_server("闲散超限", used_gb=185.0, threshold_gb=180.0, status="Running")
        ka = _add_server("保活正常", used_gb=40.0, threshold_gb=180.0, status="Stopped")
        repo.add_keepalive(int(ka["id"]))

        stopped: list[str] = []
        started: list[str] = []

        def fake_refresh(servers, with_traffic=True):  # noqa: ARG001
            return {int(s["id"]): None for s in servers}

        with (
            mock.patch.object(aliyun, "call_stop_instance", side_effect=lambda s, *a, **kw: (stopped.append(s["instance_id"]), "StopCharging")[1]),
            mock.patch.object(aliyun, "start_instance", side_effect=lambda s: started.append(s["instance_id"])),
        ):
            cfg = repo.get_settings()
            now = dt.datetime.now(guard._timezone("Asia/Shanghai"))
            r_idle = guard.reconcile_idle_limits(cfg, now, set(), {int(ka["id"])}, refresh_fn=fake_refresh)
            r_ka = keepalive.reconcile_keepalives(cfg, now, set(), refresh_fn=fake_refresh)

        self.assertEqual(stopped, ["i-闲散超限"])
        self.assertEqual(started, ["i-保活正常"])
        self.assertTrue(any(item.get("over_limit") for item in r_idle))
        self.assertEqual(len(r_ka), 1)
        self.assertEqual(scheduler._interval(), 90)

    def test_03_probe_502_crash_falls_back_gracefully(self) -> None:
        """探针 Hub 502 / 抛异常时，调度器退回用户配置的基础巡检周期，底座快照完全不受影响。"""
        repo.set_settings(
            {
                "probe_enabled": "1",
                "probe_url": "https://monitor.example.com",
                "probe_adaptive_poll": "1",
                "reconcile_interval": "120",
            }
        )
        srv = _add_server("香港-主", used_gb=88.5, threshold_gb=190.0, status="Running")

        with mock.patch.object(probe, "recommended_reconcile_interval", side_effect=RuntimeError("502 Bad Gateway")):
            # 必须退回到用户配置的 120s，而不是硬编码 60s
            self.assertEqual(scheduler._interval(), 120)

        snap = guard.snapshot(int(srv["id"]))
        self.assertIsNotNone(snap)
        assert snap is not None
        self.assertAlmostEqual(snap["official_cdt_gb"], 88.5, places=2)
        self.assertAlmostEqual(snap["threshold_gb"], 190.0, places=2)

    def test_04_prestop_lock_double_check_and_hold_until_column(self) -> None:
        """验证 servers.hold_until 持久化锁、Double-Check 跨月撤销、故障转移与并发串行化。"""
        t0 = 1_760_000_000.0
        srv_solo = _add_server("单机", used_gb=178.0, threshold_gb=180.0, status="Running")
        sid = int(srv_solo["id"])

        # 1) Double-Check 发现跨月清零 -> 撤销预停机并清空 hold_until
        with mock.patch.object(aliyun, "get_traffic_gb", return_value=0.4), mock.patch.object(
            aliyun, "stop_instance"
        ) as mock_stop:
            res_reset = guard.request_prestop(
                sid, official_gb=178.0, unbilled_gb=3.0, est_gb=181.0, thr_gb=180.0, now_ts=t0
            )
        self.assertEqual(res_reset["action"], "month_reset")
        self.assertFalse(res_reset["stopped"])
        mock_stop.assert_not_called()
        self.assertEqual(repo.get_server_hold_until(sid), 0)

        # 2) 单机真撞线 -> 写入 servers.hold_until 并立即 ForceStop；balance.over_limit 与 guard.is_over_limit 一致识别
        with mock.patch.object(aliyun, "get_traffic_gb", return_value=179.2), mock.patch.object(
            aliyun, "stop_instance"
        ) as mock_stop, mock.patch.object(notify, "send_all", return_value={}):
            res_stop = guard.request_prestop(
                sid, official_gb=178.0, unbilled_gb=3.0, est_gb=181.0, thr_gb=180.0, hold_sec=900, now_ts=t0
            )
        self.assertEqual(res_stop["action"], "stop")
        self.assertTrue(res_stop["stopped"])
        mock_stop.assert_called_once()
        self.assertEqual(repo.get_server_hold_until(sid), int(t0 + 900))
        with mock.patch("app.guard.time.time", return_value=t0 + 120):
            self.assertTrue(guard.is_held(sid))
            self.assertTrue(balance.over_limit(srv_solo))
            self.assertEqual(guard.hold_remaining(sid), 780)

        # 2b) 跨月流量清零时，guard._refresh 必须立刻释放长滞后临时锁
        srv_solo_fresh = repo.get_server(sid, decrypt_secret=True)
        assert srv_solo_fresh is not None
        with mock.patch.object(aliyun, "get_traffic_gb", return_value=0.15), mock.patch.object(
            aliyun,
            "get_instance",
            return_value=aliyun.InstanceInfo(status="Stopped", stopped_mode="StopCharging", public_ip="47.243.1.1"),
        ):
            guard._refresh(srv_solo_fresh, with_traffic=True)
        self.assertEqual(repo.get_server_hold_until(sid), 0)

        # 3) 归属换班组且有健康备用机 -> 只唤醒主对账走无感故障转移，绝不裸停
        srv_duty = _add_server("轮班主", used_gb=179.0, threshold_gb=180.0, status="Running")
        srv_bak = _add_server("轮班备", used_gb=20.0, threshold_gb=180.0, status="Stopped")
        repo.upsert_group(
            {
                "name": "测试组",
                "enabled": True,
                "failover_enabled": True,
                "cycle": "day",
                "members": [
                    {"server_id": int(srv_duty["id"]), "position": 0, "hours": 12, "enabled": True},
                    {"server_id": int(srv_bak["id"]), "position": 1, "hours": 12, "enabled": True},
                ],
            }
        )
        woke = []
        with mock.patch.object(aliyun, "get_traffic_gb", return_value=179.5), mock.patch.object(
            aliyun, "stop_instance"
        ) as mock_stop, mock.patch.object(notify, "send_all", return_value={}):
            res_fo = guard.request_prestop(
                int(srv_duty["id"]),
                official_gb=179.0,
                unbilled_gb=2.0,
                est_gb=181.0,
                thr_gb=180.0,
                wake_reconcile=lambda: woke.append(True),
                now_ts=t0,
            )
        self.assertEqual(res_fo["action"], "failover")
        self.assertTrue(res_fo["stopped"])
        mock_stop.assert_not_called()
        self.assertEqual(len(woke), 1)
        self.assertGreater(repo.get_server_hold_until(int(srv_duty["id"])), int(t0))

        # 4) 验证同实例并发调用通过 server_lock 严格串行，不重叠进入临界区
        active = 0
        max_concurrent = 0
        probe_lock = threading.Lock()

        def slow_stop(*_args, **_kwargs):
            nonlocal active, max_concurrent
            with probe_lock:
                active += 1
                max_concurrent = max(max_concurrent, active)
            time.sleep(0.05)
            with probe_lock:
                active -= 1

        srv_race = _add_server("并发机", used_gb=179.0, threshold_gb=180.0, status="Running")
        with mock.patch.object(aliyun, "get_traffic_gb", return_value=179.0), mock.patch.object(
            aliyun, "stop_instance", side_effect=slow_stop
        ), mock.patch.object(notify, "send_all", return_value={}):
            threads = [
                threading.Thread(
                    target=guard.request_prestop,
                    kwargs=dict(
                        server_id=int(srv_race["id"]),
                        official_gb=179.0,
                        unbilled_gb=2.0,
                        est_gb=181.0,
                        thr_gb=180.0,
                        now_ts=t0,
                    ),
                )
                for _ in range(3)
            ]
            for th in threads:
                th.start()
            for th in threads:
                th.join()
        self.assertEqual(max_concurrent, 1)


if __name__ == "__main__":
    unittest.main(verbosity=2)
