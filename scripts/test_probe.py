"""CDT Guard Monitor 探针集成与双轨护盾专项单元测试。

覆盖：
1. Hub URL 校验与 SSRF 防护（拦截 169.254.169.254 / 100.100.100.200 / link-local / 内嵌凭据，放行公网与内网 Docker 地址）；
2. 应急密码登录（POST /api/auth/login {"password": ...}）与 401/429 5 分钟退避防锁定；
3. 敏感凭据加密落盘（probe_password / probe_cookie / probe_headers）与 safe_error 脱敏；
4. 实例匹配优先级：不绑定(-1) > 手动指定(>0) > 精确 IPv4/IPv6 > 归一化名称；
5. CDT 延迟窗口未入账出向估算：锚点刷新、重启/跨月计数器归零保护、250 MB/s 物理合理性护栏；
6. 双列 20 格 Ping 延迟 + 独立丢包色块条与高分辨率 series（兼容显式 loss 字段与 timeout）；
7. 历史指标拉取：45s TTL 缓存与 HTTP 503 单次重试；
8. 突发上行带宽告警：持续秒数判定 + 30 分钟冷却；
9. 探针辅助预停机护盾：默认关闭、开启后经合理性校验触发真实 stop_instance + 15 分钟冷却；
10. FastAPI 接口闭环：设置保存与密钥保留、/api/v1/settings/test/probe、/api/v1/probe/nodes、
    /api/v1/servers/{id}/probe-history、加密备份导出/恢复保留 monitor_node_id。
"""

from __future__ import annotations

import atexit
import datetime as dt
import os
import shutil
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

_TMP_DIR = tempfile.mkdtemp(prefix="cdt-probe-test-")
os.environ["CDT_DATA_DIR"] = _TMP_DIR
os.environ["CDT_DRY_RUN"] = "0"

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from fastapi.testclient import TestClient  # noqa: E402

from app import aliyun, balance, db, fuse, main, notify, probe, repo, scheduler, security, shift  # noqa: E402


def _cleanup_tmp() -> None:
    try:
        conn = getattr(db._local, "conn", None)
        if conn is not None:
            conn.close()
    except Exception:
        pass
    shutil.rmtree(_TMP_DIR, ignore_errors=True)


atexit.register(_cleanup_tmp)


class _FakeResp:
    def __init__(self, status_code: int = 200, payload: dict | None = None, text: str = "", headers: dict | None = None, cookies: dict | None = None):
        self.status_code = status_code
        self.ok = 200 <= status_code < 300
        self._payload = payload
        self.text = text
        self.headers = headers or {}
        self.cookies = cookies or {}

    def json(self) -> dict:
        if self._payload is None:
            raise ValueError("not json")
        return self._payload


def _reset_all() -> None:
    probe.reset_runtime_state()
    db.init_db()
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
        "traffic_samples",
        "probe_calibrations",
        "api_tokens",
        "flags",
    ):
        conn.execute(f"DELETE FROM {tbl}")
    conn.execute("DELETE FROM settings")
    for k, v in db.DEFAULTS.items():
        conn.execute("INSERT INTO settings(key, value) VALUES(?, ?)", (k, v))
    conn.commit()
    repo.set_settings(
        {
            "initialized": "1",
            "admin_username": "admin",
            "admin_password": security.hash_password("AdminPass12345"),
        }
    )


def _sample_node(
    nid: int = 1,
    name: str = "香港 CDT 1",
    ip: str = "47.243.12.32",
    *,
    online: bool = True,
    cpu: float = 12.4,
    rx_bps: float = 2_400_000.0,
    tx_bps: float = 3_600_000.0,
    month_tx_gb: float = 20.0,
    month_rx_gb: float = 18.5,
) -> dict:
    gib = float(1024**3)
    return {
        "id": nid,
        "name": name,
        "online": online,
        "public": True,
        "country": "HK",
        "group": "亚太",
        "ip": ip,
        "os": "Alpine Linux 3.20",
        "kernel": "6.6.40",
        "arch": "x86_64",
        "virt": "kvm",
        "cpu_name": "Intel Xeon Platinum",
        "cpu_cores": 2,
        "mem_total": int(1 * gib),
        "disk_total": int(20 * gib),
        "agent_version": "1.5.0",
        "day_rx": int(1.2 * gib),
        "day_tx": int(1.4 * gib),
        "month_rx": int(month_rx_gb * gib),
        "month_tx": int(month_tx_gb * gib),
        "total_rx": int(120 * gib),
        "total_tx": int(135 * gib),
        "metrics": {
            "uptime": 7200,
            "cpu": cpu,
            "load": [0.12, 0.08, 0.05],
            "mem_total": int(1 * gib),
            "mem_used": int(0.32 * gib),
            "swap_total": int(0.5 * gib),
            "swap_used": int(0.05 * gib),
            "disk_total": int(20 * gib),
            "disk_used": int(4.2 * gib),
            "net_rx": rx_bps,
            "net_tx": tx_bps,
            "tcp": 118,
            "udp": 6,
            "procs": 82,
        },
    }


def _add_server(
    label: str = "香港-CDT-1",
    ip: str = "47.243.12.32",
    instance_id: str = "i-hk-01",
    *,
    used_gb: float = 120.0,
    quota_gb: float = 200.0,
    threshold_gb: float = 180.0,
    status: str = "Running",
    monitor_node_id: int = 0,
    checked_at: int | None = None,
) -> dict:
    sid = repo.upsert_server(
        {
            "label": label,
            "access_key_id": "LTAI5tTestKey001",
            "access_key_secret": "SecretValueTest001",
            "region_id": "cn-hongkong",
            "site": "china",
            "instance_id": instance_id,
            "quota_gb": quota_gb,
            "threshold_gb": threshold_gb,
            "monitor_node_id": monitor_node_id,
        }
    )
    ts = int(checked_at if checked_at is not None else time.time())
    conn = db.connect()
    conn.execute(
        "UPDATE servers SET public_ip=?, instance_status=?, traffic_used=?, traffic_checked_at=?, status_checked_at=? WHERE id=?",
        (ip, status, used_gb, ts, ts, sid),
    )
    conn.commit()
    srv = repo.get_server(sid)
    assert srv is not None
    return srv


class TestProbeIntegration(unittest.TestCase):
    def setUp(self) -> None:
        _reset_all()

    def test_01_url_validation_and_ssrf_guard(self) -> None:
        # 放行合法公网与内网/Docker 地址
        self.assertEqual(probe.validate_hub_url("https://monitor.example.com/"), "https://monitor.example.com")
        self.assertEqual(probe.validate_hub_url("http://192.168.1.10:28080/"), "http://192.168.1.10:28080")
        self.assertEqual(probe.validate_hub_url("http://127.0.0.1:28080"), "http://127.0.0.1:28080")

        # 拦截云元数据、link-local、非法协议、内嵌凭据、query/fragment
        for bad in (
            "",
            "ftp://monitor.example.com",
            "http://169.254.169.254/latest/meta-data",
            "http://100.100.100.200/latest/meta-data",
            "http://169.254.10.20:8080",
            "http://metadata.google.internal",
            "https://user:pass@monitor.example.com",
            "https://monitor.example.com?foo=bar",
            "https://monitor.example.com#frag",
        ):
            with self.assertRaises(ValueError, msg=f"应拦截 {bad!r}"):
                probe.validate_hub_url(bad)

        # 拦截 DNS 解析指向云元数据 IP 的重绑定
        with mock.patch("app.probe.socket.getaddrinfo", return_value=[(2, 1, 6, "", ("169.254.169.254", 0))]):
            with self.assertRaises(ValueError):
                probe.validate_hub_url("https://rebind.example.com")

    def test_02_password_login_and_backoff_protection(self) -> None:
        cfg = {
            "probe_enabled": "1",
            "probe_url": "https://monitor.example.com",
            "probe_auth_mode": "password",
            "probe_password": "SuperSecretHubPassword!",
        }
        # 第一次 GET /api/nodes -> 401，触发 POST /api/auth/login 成功，再 GET 成功
        calls: list[tuple[str, str]] = []

        def fake_get(url: str, headers: dict, timeout: float):
            calls.append(("GET", headers.get("Cookie", "")))
            if "monitor_session=tok-ok-123" not in headers.get("Cookie", ""):
                return _FakeResp(401, text="unauthorized")
            return _FakeResp(200, {"nodes": [_sample_node(1)], "admin": True})

        def fake_post(url: str, json: dict, headers: dict, timeout: float):
            self.assertEqual(json, {"password": "SuperSecretHubPassword!"})
            self.assertNotIn("username", json)
            return _FakeResp(200, {"ok": True}, headers={"set-cookie": "monitor_session=tok-ok-123; Path=/; HttpOnly"})

        with mock.patch.object(probe._http, "get", side_effect=fake_get), mock.patch.object(
            probe._http, "post", side_effect=fake_post
        ):
            nodes = probe.poll_once(cfg, now_ts=1_700_000_000.0)
            self.assertEqual(len(nodes), 1)
            self.assertEqual(len(calls), 2)

        # 登录返回 401/429 后必须进入 5 分钟退避，不再重复打 /api/auth/login
        probe.reset_runtime_state()
        post_count = 0

        def fake_post_fail(url: str, json: dict, headers: dict, timeout: float):
            nonlocal post_count
            post_count += 1
            return _FakeResp(429, text="too many attempts")

        with mock.patch.object(probe._http, "get", return_value=_FakeResp(401)), mock.patch.object(
            probe._http, "post", side_effect=fake_post_fail
        ):
            probe.poll_once(cfg, now_ts=1_700_000_010.0)
            probe.poll_once(cfg, now_ts=1_700_000_020.0)
            self.assertEqual(post_count, 1, "退避期内不应再次 POST /api/auth/login")

    def test_03_secret_encryption_and_redaction(self) -> None:
        repo.set_settings(
            {
                "probe_password": "MyHubPassword999",
                "probe_cookie": "monitor_session=SecretCookieVal888",
                "probe_headers": '{"CF-Access-Client-Secret":"CfToken777"}',
            }
        )
        # 原始数据库密文不能包含明文
        conn = db.connect()
        for key, plain in (
            ("probe_password", "MyHubPassword999"),
            ("probe_cookie", "SecretCookieVal888"),
            ("probe_headers", "CfToken777"),
        ):
            raw = conn.execute("SELECT value FROM settings WHERE key=?", (key,)).fetchone()[0]
            self.assertNotIn(plain, raw)
            self.assertNotEqual(raw, plain)
            self.assertIn(plain, security.decrypt(raw))

        cfg = repo.get_settings()
        self.assertEqual(cfg["probe_password"], "MyHubPassword999")
        msg = notify.safe_error(
            RuntimeError("fail MyHubPassword999 / monitor_session=SecretCookieVal888 / header"),
            cfg,
        )
        self.assertNotIn("MyHubPassword999", msg)
        self.assertNotIn("SecretCookieVal888", msg)

    def test_04_node_matching_priority(self) -> None:
        nodes = [
            probe.normalize_node(_sample_node(10, "香港 CDT 1", "47.243.12.32")),
            probe.normalize_node(_sample_node(20, "新加坡-主力", "8.219.1.5")),
        ]
        nodes = [n for n in nodes if n is not None]

        # -1 显式不绑定
        node, mode = probe.match_server_node({"monitor_node_id": -1, "public_ip": "47.243.12.32", "label": "香港 CDT 1"}, nodes)
        self.assertIsNone(node)
        self.assertEqual(mode, "disabled")

        # >0 手动绑定优先于 IP
        node, mode = probe.match_server_node({"monitor_node_id": 20, "public_ip": "47.243.12.32", "label": "香港 CDT 1"}, nodes)
        self.assertEqual(node["id"], 20)
        self.assertEqual(mode, "manual")

        # IP 精确匹配优先于名称
        node, mode = probe.match_server_node({"monitor_node_id": 0, "public_ip": "47.243.12.32", "label": "新加坡-主力"}, nodes)
        self.assertEqual(node["id"], 10)
        self.assertEqual(mode, "ip")

        # 归一化名称匹配
        node, mode = probe.match_server_node({"monitor_node_id": 0, "public_ip": "", "label": "香港-CDT_1"}, nodes)
        self.assertEqual(node["id"], 10)
        self.assertEqual(mode, "name")

        # 关闭自动匹配时不按 IP/名称匹配
        node, mode = probe.match_server_node({"monitor_node_id": 0, "public_ip": "47.243.12.32", "label": "香港 CDT 1"}, nodes, auto_match=False)
        self.assertIsNone(node)
        self.assertEqual(mode, "none")

    def test_05_unbilled_delta_anchor_reset_and_jump_guard(self) -> None:
        t0 = 1_700_000_000.0
        srv = _add_server(used_gb=120.0, checked_at=int(t0))

        # 首次建立锚点 -> delta=0, plausible=False
        n0 = probe.normalize_node(_sample_node(1, month_tx_gb=50.0))
        r0 = probe.compute_unbilled_delta(srv, n0, now_ts=t0 + 10)
        self.assertEqual(r0["unbilled_tx_gb"], 0.0)
        self.assertFalse(r0["plausible"])

        # 正常跑了 1.5 GB（60 秒后，25 MB/s 物理合理）
        n1 = probe.normalize_node(_sample_node(1, month_tx_gb=51.5))
        r1 = probe.compute_unbilled_delta(srv, n1, now_ts=t0 + 70)
        self.assertAlmostEqual(r1["unbilled_tx_gb"], 1.5, places=2)
        self.assertAlmostEqual(r1["estimated_total_gb"], 121.5, places=2)
        self.assertTrue(r1["plausible"])

        # 异常大跳变（10 秒内跳 200 GB，远超 250 MB/s 上限）-> 拦截归零
        n_jump = probe.normalize_node(_sample_node(1, month_tx_gb=250.0))
        rj = probe.compute_unbilled_delta(srv, n_jump, now_ts=t0 + 80)
        self.assertEqual(rj["unbilled_tx_gb"], 0.0)
        self.assertFalse(rj["plausible"])

        # 重启 / 跨月计数器归零（50 -> 0.2 GB）-> 安全重锚不为负数
        n_reset = probe.normalize_node(_sample_node(1, month_tx_gb=0.2))
        rr = probe.compute_unbilled_delta(srv, n_reset, now_ts=t0 + 120)
        self.assertEqual(rr["unbilled_tx_gb"], 0.0)
        self.assertFalse(rr["plausible"])

        # 重锚后再跑 0.4 GB -> 正常累加
        n_after = probe.normalize_node(_sample_node(1, month_tx_gb=0.6))
        ra = probe.compute_unbilled_delta(srv, n_after, now_ts=t0 + 180)
        self.assertAlmostEqual(ra["unbilled_tx_gb"], 0.4, places=2)
        self.assertTrue(ra["plausible"])

        # 官方 CDT 时间戳刷新 -> 重新锚定
        srv_new = dict(srv, traffic_used=121.9, traffic_checked_at=int(t0 + 200))
        rn = probe.compute_unbilled_delta(srv_new, n_after, now_ts=t0 + 205)
        self.assertEqual(rn["unbilled_tx_gb"], 0.0)

    def test_06_dual_ping_strips_and_history_cache_503_retry(self) -> None:
        now_ts = 1_700_010_000.0
        raw_ping = []
        for i in range(40):
            ts = int(now_ts - (40 - i) * 90)
            # 电信带显式 loss 字段与一次超时
            raw_ping.append(
                {
                    "task_id": 1,
                    "ts": ts,
                    "latency": None if i == 10 else 46.0 + (i % 5),
                    "loss": 100.0 if i == 10 else (25.0 if i in (15, 16) else 0.0),
                }
            )
            # 联通稳绿 0% 丢包
            raw_ping.append({"task_id": 2, "ts": ts, "latency": 32.0, "loss": 0.0})

        strips = probe.build_ping_strips(
            raw_ping,
            {"1": "电信", "2": "联通"},
            {"1": 15.8, "2": 0.0},
            hours=1,
            slots=20,
            now_ts=now_ts,
        )
        self.assertEqual(len(strips), 2)
        ct, cu = strips[0], strips[1]
        self.assertEqual(ct["name"], "电信")
        self.assertEqual(len(ct["slots"]), 20)
        self.assertGreaterEqual(len(ct["series"]), 24)
        self.assertEqual(ct["loss_pct"], 15.8)
        self.assertTrue(any(s["loss_tone"] == "hot" for s in ct["slots"]))
        self.assertEqual(cu["loss_pct"], 0.0)
        self.assertTrue(all(s["loss_tone"] in ("ok", "none") for s in cu["slots"]))

        # 测试 503 单次重试 + 45s 缓存命中
        cfg = {"probe_enabled": "1", "probe_url": "https://monitor.example.com", "probe_auth_mode": "none"}
        attempts = 0

        def fake_get(url: str, headers: dict, timeout: float):
            nonlocal attempts
            attempts += 1
            if attempts == 1:
                return _FakeResp(503, text="busy")
            return _FakeResp(
                200,
                {
                    "step": 60,
                    "metrics": [
                        {"ts": int(now_ts - 120), "cpu": 10.2, "mem_used": 256, "mem_total": 1024, "net_rx": 1000, "net_tx": 2000},
                        # 模拟真实 Monitor Hub：历史桶省略 mem_total，回退到缓存节点 mem_total (1 GiB)
                        {"ts": int(now_ts - 60), "cpu": 8.4, "mem_used": int(0.30 * (1024**3)), "net_rx": 1200, "net_tx": 1800},
                    ],
                    "ping": raw_ping,
                    "probes": {"1": "电信", "2": "联通"},
                    "loss": {"1": 15.8, "2": 0.0},
                },
            )

        probe.inject_snapshot([_sample_node(1)], now_ts=now_ts)
        with mock.patch.object(probe._http, "get", side_effect=fake_get), mock.patch("app.probe.time.sleep"):
            h1 = probe.fetch_node_history(cfg, 1, hours=6, now_ts=now_ts)
            self.assertFalse(h1["cached"])
            self.assertEqual(attempts, 2)
            self.assertEqual(len(h1["pings"]), 2)
            self.assertEqual(h1["metrics"][0]["mem_pct"], 25.0)
            self.assertAlmostEqual(h1["metrics"][1]["mem_pct"], 30.0, delta=0.2)
            # 10 秒后命中缓存，不再请求 Hub
            h2 = probe.fetch_node_history(cfg, 1, hours=6, now_ts=now_ts + 10)
            self.assertTrue(h2["cached"])
            self.assertEqual(attempts, 2)

    def test_07_burst_alert_sustained_and_cooldown(self) -> None:
        t0 = 1_700_020_000.0
        srv = _add_server()
        cfg = {
            "probe_enabled": "1",
            "probe_url": "https://monitor.example.com",
            "probe_auto_match": "1",
            "probe_burst_mbps": "20",
            "probe_burst_seconds": "60",
        }
        probe.inject_snapshot([_sample_node(1, tx_bps=28 * 1024 * 1024)], now_ts=t0)

        # 第 0s / 第 45s 未达持续 60s -> 不触发
        self.assertEqual(probe.evaluate_bursts([srv], cfg, now_ts=t0), [])
        self.assertEqual(probe.evaluate_bursts([srv], cfg, now_ts=t0 + 45), [])
        # 第 65s 触发一次
        hits = probe.evaluate_bursts([srv], cfg, now_ts=t0 + 65)
        self.assertEqual(len(hits), 1)
        self.assertAlmostEqual(hits[0][2], 28.0, places=1)
        # 冷却期内（10 分钟后）不重复告警
        self.assertEqual(probe.evaluate_bursts([srv], cfg, now_ts=t0 + 665), [])
        # 30 分钟冷却过后再次触发
        hits2 = probe.evaluate_bursts([srv], cfg, now_ts=t0 + 65 + 1805)
        self.assertEqual(len(hits2), 1)

    def test_08_assist_stop_default_off_and_guarded_execution(self) -> None:
        t0 = 1_700_030_000.0
        srv = _add_server(used_gb=178.8, threshold_gb=180.0, checked_at=int(t0))

        # 默认配置 probe_assist_stop == "0"
        cfg_default = repo.get_settings()
        self.assertEqual(cfg_default["probe_assist_stop"], "0")

        probe.inject_snapshot([_sample_node(1, month_tx_gb=40.0)], now_ts=t0)
        cfg_on = dict(
            cfg_default,
            probe_enabled="1",
            probe_url="https://monitor.example.com",
            probe_auto_match="1",
            probe_assist_stop="1",
            notify_on_limit_stop="1",
        )
        # 建立锚点
        self.assertEqual(probe.evaluate_assist_stop([srv], cfg_on, now_ts=t0 + 5), [])

        # 探针出向增加 1.6 GB -> 178.8 + 1.6 = 180.4 >= 180.0
        probe.inject_snapshot([_sample_node(1, month_tx_gb=41.6)], now_ts=t0 + 90)
        # 若开关关闭（默认），绝不触发！
        cfg_off = dict(cfg_on, probe_assist_stop="0")
        self.assertEqual(probe.evaluate_assist_stop([srv], cfg_off, now_ts=t0 + 90), [])

        # 若显式开启，经 scheduler.run_probe_guard_tick 调用 aliyun.stop_instance
        with mock.patch.object(aliyun, "get_traffic_gb", return_value=178.8), mock.patch.object(
            aliyun, "stop_instance", autospec=True
        ) as mock_stop, mock.patch.object(
            notify, "send_all", return_value={}
        ) as mock_notify, mock.patch("app.probe.time.time", return_value=t0 + 90):
            scheduler.run_probe_guard_tick(cfg_on, poll=False)
            mock_stop.assert_called_once()
            _, kw = mock_stop.call_args
            self.assertEqual(kw["mode"], "StopCharging")
            self.assertTrue(kw["force"])
            mock_notify.assert_called_once()
            # 冷却期内第二次不再重复停机
            scheduler.run_probe_guard_tick(cfg_on, poll=False)
            self.assertEqual(mock_stop.call_count, 1)

    def test_09_api_endpoints_and_backup_roundtrip(self) -> None:
        t0 = time.time()
        srv = _add_server(label="香港-主力", ip="47.243.12.32", monitor_node_id=42, checked_at=int(t0))

        client = TestClient(main.app)
        login_res = client.post("/api/v1/auth/login", json={"username": "admin", "password": "AdminPass12345"})
        self.assertEqual(login_res.status_code, 200)
        csrf = client.cookies.get("cdt_mgmt_csrf", "")
        hdrs = {"X-CDT-CSRF": csrf}

        # 保存探针配置（含密码与自定义请求头）
        save_res = client.post(
            "/api/v1/settings",
            headers=hdrs,
            json={
                "probe": {
                    "enabled": True,
                    "url": "https://monitor.example.com/",
                    "auth_mode": "password",
                    "password": "HubPassword123!",
                    "headers": '{"CF-Access-Client-Id":"id123"}',
                    "poll_interval": 5,
                    "auto_match": True,
                    "burst_mbps": 25,
                    "burst_seconds": 60,
                    "assist_stop": False,
                    "ping_hours": 6,
                }
            },
        )
        self.assertEqual(save_res.status_code, 200, save_res.text)

        # GET /api/v1/settings 不回显明文密钥
        got = client.get("/api/v1/settings").json()
        self.assertTrue(got["probe"]["enabled"])
        self.assertEqual(got["probe"]["url"], "https://monitor.example.com")
        self.assertTrue(got["probe"]["password_configured"])
        self.assertTrue(got["probe"]["headers_configured"])
        self.assertEqual(got["probe"]["ping_hours"], "6")
        self.assertNotIn("HubPassword123!", str(got))

        # 再次保存留空密码 -> 原密码必须保留
        save2 = client.post(
            "/api/v1/settings",
            headers=hdrs,
            json={"probe": {"enabled": True, "url": "https://monitor.example.com", "poll_interval": 10}},
        )
        self.assertEqual(save2.status_code, 200)
        self.assertEqual(repo.get_setting("probe_password"), "HubPassword123!")

        # 注入快照 + 历史缓存，验证 overview / probe/nodes / probe-history
        ping_demo = probe.build_ping_strips(
            [{"task_id": 1, "ts": int(t0 - 120), "latency": 44.0, "loss": 0.0}],
            {"1": "电信"},
            {"1": 0.0},
            hours=6,
            now_ts=t0,
        )
        probe.inject_snapshot(
            [_sample_node(42, "香港 CDT 1", "47.243.12.32")],
            hub_url="https://monitor.example.com",
            now_ts=t0,
            history_map={
                (42, 6): {
                    "node_id": 42,
                    "hours": 6,
                    "step": 60,
                    "metrics": [{"ts": int(t0 - 60), "cpu": 12.4, "mem_pct": 32.0, "rx_bps": 1024, "tx_bps": 2048}],
                    "pings": ping_demo,
                    "cached": False,
                }
            },
        )

        ov = client.get("/api/v1/overview").json()
        self.assertTrue(ov["probe"]["connected"])
        self.assertEqual(ov["probe"]["matched_count"], 1)
        self.assertEqual(ov["servers"][0]["monitor_node_id"], 42)
        self.assertEqual(ov["servers"][0]["probe"]["match_mode"], "manual")

        nodes_res = client.get("/api/v1/probe/nodes").json()
        self.assertTrue(nodes_res["enabled"])
        self.assertEqual(nodes_res["nodes"][0]["id"], 42)

        hist_res = client.get(f"/api/v1/servers/{srv['id']}/probe-history?hours=6").json()
        self.assertTrue(hist_res["bound"])
        self.assertEqual(len(hist_res["pings"]), 1)

        # 测试 SSRF 在 /api/v1/settings 入口被拒绝
        bad_res = client.post(
            "/api/v1/settings",
            headers=hdrs,
            json={"probe": {"enabled": True, "url": "http://169.254.169.254"}},
        )
        self.assertEqual(bad_res.status_code, 400)

    def test_10_lag_aware_watermark_pool_aggregation_and_adaptive_poll(self) -> None:
        t0 = 1_700_040_000.0
        srv = _add_server(label="香港-主", ip="47.243.12.32", instance_id="i-hk-lag", used_gb=170.0, threshold_gb=190.0, checked_at=int(t0))

        # 1) 滞后窗单调水位：t0 建锚，t0+300 探针跑出 +15 GB -> 估算 185 GB
        n0 = probe.normalize_node(_sample_node(1, "香港 CDT 1", "47.243.12.32", month_tx_gb=50.0, tx_bps=500_000))
        probe.compute_unbilled_delta(srv, n0, now_ts=t0)
        n1 = probe.normalize_node(_sample_node(1, "香港 CDT 1", "47.243.12.32", month_tx_gb=65.0, tx_bps=500_000))
        r1 = probe.compute_unbilled_delta(srv, n1, now_ts=t0 + 300)
        self.assertAlmostEqual(r1["estimated_total_gb"], 185.0, places=2)

        # 2) 官方 CDT 刷新只涨了 2 GB（170 -> 172，另外 13 GB 仍在 15 分钟账单滞后窗内）
        #    滞后窗单调水位绝不能洗掉在途增量，仍应保持 185 GB！
        srv_lag = dict(srv, traffic_used=172.0, traffic_checked_at=int(t0 + 360))
        r2 = probe.compute_unbilled_delta(srv_lag, n1, now_ts=t0 + 360)
        self.assertAlmostEqual(r2["estimated_total_gb"], 185.0, places=2)
        self.assertAlmostEqual(r2["unbilled_tx_gb"], 13.0, places=2)

        # 3) 持续静默超过给定滞后窗（如 900s），若官方仍停留在 172 GB（例如那 13 GB 是内网虚高）
        #    水位应随滞后窗平滑自愈回落到官方读数 172 GB
        r_mid = probe.compute_unbilled_delta(srv_lag, n1, now_ts=t0 + 960, lag_sec=900)
        self.assertGreater(r_mid["estimated_total_gb"], 172.0)
        self.assertLess(r_mid["estimated_total_gb"], 185.0)
        r_heal = probe.compute_unbilled_delta(srv_lag, n1, now_ts=t0 + 1260, lag_sec=900)
        self.assertAlmostEqual(r_heal["estimated_total_gb"], 172.0, places=2)
        self.assertEqual(r_heal["unbilled_tx_gb"], 0.0)

        # 4) 跨月重置：官方 CDT 从 172 GB 回落到 0.2 GB -> 水位安全重置为 0.2 GB
        srv_month = dict(srv_lag, traffic_used=0.2, traffic_checked_at=int(t0 + 1300))
        r_month = probe.compute_unbilled_delta(srv_month, n1, now_ts=t0 + 1300)
        self.assertAlmostEqual(r_month["estimated_total_gb"], 0.2, places=2)
        self.assertEqual(r_month["unbilled_tx_gb"], 0.0)

        # 5) 同阿里云账号、同 CDT 流量池的多机未入账聚合（且同 node_id 去重）
        probe.reset_runtime_state()
        srv_a = _add_server(label="香港-A", ip="47.243.12.41", instance_id="i-hk-a", used_gb=100.0, threshold_gb=190.0, checked_at=int(t0))
        srv_b = _add_server(label="新加坡-B", ip="47.243.12.42", instance_id="i-sg-b", used_gb=100.0, threshold_gb=190.0, checked_at=int(t0))
        # 第三台测试实例手动绑定到与 srv_a 相同的节点 11，验证不重复累加
        srv_dup = _add_server(label="测试-重复绑定", ip="47.243.12.43", instance_id="i-dup", used_gb=100.0, threshold_gb=190.0, monitor_node_id=11, checked_at=int(t0))
        cfg = {
            "probe_enabled": "1",
            "probe_url": "https://monitor.example.com",
            "probe_auto_match": "1",
            "probe_adaptive_poll": "1",
            "reconcile_interval": "60",
        }
        probe.inject_snapshot(
            [
                _sample_node(11, "香港-A", "47.243.12.41", month_tx_gb=10.0, tx_bps=100_000),
                _sample_node(12, "新加坡-B", "47.243.12.42", month_tx_gb=20.0, tx_bps=100_000),
            ],
            now_ts=t0,
        )
        # 建立初始锚点
        probe.overview_snapshot([srv_a, srv_b, srv_dup], cfg, now_ts=t0)
        # 各自跑出 +7 GB 与 +5 GB -> 池内未入账总计应为 12.0 GB（而非 7+5+7=19 GB）
        probe.inject_snapshot(
            [
                _sample_node(11, "香港-A", "47.243.12.41", month_tx_gb=17.0, tx_bps=100_000),
                _sample_node(12, "新加坡-B", "47.243.12.42", month_tx_gb=25.0, tx_bps=100_000),
            ],
            now_ts=t0 + 200,
        )
        summary, overlays = probe.overview_snapshot([srv_a, srv_b, srv_dup], cfg, now_ts=t0 + 200)
        self.assertAlmostEqual(overlays[srv_a["id"]]["self_unbilled_tx_gb"], 7.0, places=2)
        self.assertAlmostEqual(overlays[srv_b["id"]]["self_unbilled_tx_gb"], 5.0, places=2)
        self.assertAlmostEqual(overlays[srv_a["id"]]["unbilled_tx_gb"], 12.0, places=2)
        self.assertAlmostEqual(overlays[srv_b["id"]]["estimated_total_gb"], 112.0, places=2)
        self.assertTrue(overlays[srv_a["id"]]["pool_shared"])

        # 6) 按余量动态变频推荐：
        #    当前余量 190 - 112 = 78 GB，低速率 -> cruise (300s)
        self.assertEqual(summary["adaptive_mode"], "cruise")
        self.assertEqual(summary["adaptive_interval"], 300)

        #    加入一台未关联探针的运行中实例，余量仍充裕 -> 回退 base (60s)
        srv_unmatched = _add_server(label="无探针机", ip="8.8.8.8", instance_id="i-unmatched", used_gb=50.0, threshold_gb=180.0, monitor_node_id=-1, checked_at=int(t0))
        rec_base = probe.recommended_reconcile_interval([srv_unmatched, srv_a], cfg, now_ts=t0 + 210)
        self.assertEqual(rec_base["mode"], "base")
        self.assertEqual(rec_base["interval"], 60)

        #    即使前面有无探针实例，只要任一运行实例逼近余量（<= 15 GB），也必须立刻升级 fast (30s)！
        srv_near = dict(srv_a, traffic_used=180.0)
        rec_fast = probe.recommended_reconcile_interval([srv_unmatched, srv_near], cfg, now_ts=t0 + 220)
        self.assertEqual(rec_fast["mode"], "fast")
        self.assertEqual(rec_fast["interval"], 30)

        #    低已用但高速出向（预计 <= 30 分钟触顶）-> 升级 fast (30s)
        #    余量 78 GB，以 60 MB/s (~3.35 GB/min) 跑 -> ETA ≈ 23 分钟 <= 30 分钟
        probe.inject_snapshot(
            [
                _sample_node(11, "香港-A", "47.243.12.41", month_tx_gb=17.5, tx_bps=60 * 1024 * 1024),
                _sample_node(12, "新加坡-B", "47.243.12.42", month_tx_gb=25.0, tx_bps=100_000),
            ],
            now_ts=t0 + 230,
        )
        rec_eta = probe.recommended_reconcile_interval([srv_a, srv_b], cfg, now_ts=t0 + 230)
        self.assertEqual(rec_eta["mode"], "fast")
        self.assertEqual(rec_eta["interval"], 30)

    def test_11_probe_hold_keepalive_failover_double_check_and_manual_unlock(self) -> None:
        t0 = 1_700_050_000.0
        # 1) probe_hold 持久化至 SQLite flags、查询剩余秒数、到期自动释放
        srv_ka = _add_server(label="保活机", ip="47.243.12.51", instance_id="i-ka-1", used_gb=178.0, threshold_gb=180.0, status="Stopped", checked_at=int(t0))
        probe.set_probe_hold(srv_ka["id"], seconds=900, now_ts=t0)
        self.assertTrue(probe.is_probe_held(srv_ka["id"], now_ts=t0 + 100))
        self.assertEqual(probe.probe_hold_remaining(srv_ka["id"], now_ts=t0 + 100), 800)
        self.assertFalse(probe.is_probe_held(srv_ka["id"], now_ts=t0 + 905))

        # 2) 保活防反弹：官方读数仍 < 180 GB，但实例处于 probe_hold 期且已停机 -> 保活绝不能拉起它！
        probe.set_probe_hold(srv_ka["id"], seconds=900, now_ts=t0)
        repo.add_keepalive(srv_ka["id"])
        # balance.over_limit 也应识别 probe_hold
        with mock.patch("app.probe.time.time", return_value=t0 + 60):
            self.assertTrue(balance.over_limit(srv_ka))
            eng = shift.Engine()
            with mock.patch.object(shift, "parallel_refresh", return_value={}), mock.patch.object(
                aliyun, "start_instance"
            ) as mock_start:
                res = eng.reconcile_keepalives(repo.get_settings(), dt.datetime.fromtimestamp(t0 + 60), set())
                mock_start.assert_not_called()
                self.assertTrue(any(r.get("probe_held") for r in res))

        # 3) 手动开机 API 立即解除 probe_hold，不让用户干等 15 分钟
        client = TestClient(main.app)
        login_res = client.post("/api/v1/auth/login", json={"username": "admin", "password": "AdminPass12345"})
        self.assertEqual(login_res.status_code, 200)
        hdrs = {"X-CDT-CSRF": client.cookies.get("cdt_mgmt_csrf", "")}
        with mock.patch.object(aliyun, "start_instance", return_value=None), mock.patch.object(
            aliyun, "get_traffic_gb", return_value=178.0
        ):
            act = client.post(f"/api/v1/servers/{srv_ka['id']}/actions/start", headers=hdrs)
            self.assertEqual(act.status_code, 200, act.text)
        self.assertFalse(probe.is_probe_held(srv_ka["id"], now_ts=t0 + 65))

        # 4) /api/v1/settings 读写 probe_adaptive_poll
        sv_res = client.post(
            "/api/v1/settings",
            headers=hdrs,
            json={"probe": {"enabled": True, "url": "https://monitor.example.com", "adaptive_poll": True}},
        )
        self.assertEqual(sv_res.status_code, 200, sv_res.text)
        got_cfg = client.get("/api/v1/settings").json()
        self.assertTrue(got_cfg["probe"]["adaptive_poll"])

        # 5) 换班组健康备用机场景：探针撞线 -> 即时官方复核 + 挂 15 分钟锁 + 唤醒主对账走无感故障转移（不裸停）
        probe.reset_runtime_state()
        srv_duty = _add_server(label="香港-主力", ip="47.243.12.61", instance_id="i-duty", used_gb=178.5, threshold_gb=180.0, status="Running", checked_at=int(t0))
        srv_bak = _add_server(label="香港-备用", ip="47.243.12.62", instance_id="i-bak", used_gb=40.0, threshold_gb=180.0, status="Stopped", checked_at=int(t0))
        repo.upsert_group(
            {
                "name": "港新轮班",
                "enabled": True,
                "failover_enabled": True,
                "cycle": "day",
                "members": [
                    {"server_id": srv_duty["id"], "position": 0, "hours": 12, "enabled": True},
                    {"server_id": srv_bak["id"], "position": 1, "hours": 12, "enabled": True},
                ],
            }
        )
        cfg_on = dict(
            repo.get_settings(),
            probe_enabled="1",
            probe_url="https://monitor.example.com",
            probe_auto_match="1",
            probe_assist_stop="1",
            notify_on_limit_stop="1",
        )
        probe.inject_snapshot([_sample_node(61, "香港-主力", "47.243.12.61", month_tx_gb=30.0)], now_ts=t0)
        probe.evaluate_assist_stop([srv_duty, srv_bak], cfg_on, now_ts=t0 + 5)
        # 探针出向 +2.0 GB -> 180.5 >= 180.0
        probe.inject_snapshot([_sample_node(61, "香港-主力", "47.243.12.61", month_tx_gb=32.0)], now_ts=t0 + 95)

        with mock.patch.object(aliyun, "get_traffic_gb", return_value=179.1) as mock_check, mock.patch.object(
            aliyun, "stop_instance"
        ) as mock_stop, mock.patch.object(scheduler, "trigger_now") as mock_wake, mock.patch.object(
            notify, "send_all", return_value={}
        ), mock.patch("app.probe.time.time", return_value=t0 + 95):
            tick = scheduler.run_probe_guard_tick(cfg_on, poll=False)
            mock_check.assert_called_once()
            mock_stop.assert_not_called()  # 有健康备用机时走无感故障转移，不裸停断服
            mock_wake.assert_called()
            self.assertEqual(tick["stops"], 1)
            self.assertTrue(probe.is_probe_held(srv_duty["id"], now_ts=t0 + 100))

        # 6) Double-Check 发现跨月已清零（179.0 -> 0.3 GB）-> 自动撤销误停，不锁机不停机
        probe.reset_runtime_state()
        srv_roll = _add_server(label="跨月机", ip="47.243.12.71", instance_id="i-roll", used_gb=179.0, threshold_gb=180.0, status="Running", checked_at=int(t0))
        probe.inject_snapshot([_sample_node(71, "跨月机", "47.243.12.71", month_tx_gb=10.0)], now_ts=t0)
        probe.evaluate_assist_stop([srv_roll], cfg_on, now_ts=t0 + 5)
        probe.inject_snapshot([_sample_node(71, "跨月机", "47.243.12.71", month_tx_gb=11.8)], now_ts=t0 + 95)
        with mock.patch.object(aliyun, "get_traffic_gb", return_value=0.3), mock.patch.object(
            aliyun, "stop_instance"
        ) as mock_stop, mock.patch("app.probe.time.time", return_value=t0 + 95):
            tick = scheduler.run_probe_guard_tick(cfg_on, poll=False)
            mock_stop.assert_not_called()
            self.assertEqual(tick["stops"], 0)
            self.assertFalse(probe.is_probe_held(srv_roll["id"], now_ts=t0 + 100))
            refreshed = repo.get_server(srv_roll["id"])
            assert refreshed is not None
            self.assertAlmostEqual(float(refreshed["traffic_used"]), 0.3, places=2)

    def test_12_probe_7d_window_and_ecs_fuse_api(self) -> None:
        import base64

        t0 = 1_700_060_000.0
        srv = _add_server(
            label="HK-CDT-1",
            ip="47.243.12.32",
            instance_id="i-hk-fuse",
            used_gb=140.0,
            threshold_gb=192.0,
            checked_at=int(t0),
        )
        client = TestClient(main.app)
        login_res = client.post("/api/v1/auth/login", json={"username": "admin", "password": "AdminPass12345"})
        self.assertEqual(login_res.status_code, 200)
        hdrs = {"X-CDT-CSRF": client.cookies.get("cdt_mgmt_csrf", "")}

        # 1) 探针默认窗口支持 168h（7 天），拉取历史使用 points=120 且缓存 120s
        sv = client.post(
            "/api/v1/settings",
            headers=hdrs,
            json={"probe": {"enabled": True, "url": "https://monitor.example.com", "ping_hours": 168}},
        )
        self.assertEqual(sv.status_code, 200, sv.text)
        got = client.get("/api/v1/settings").json()
        self.assertEqual(got["probe"]["ping_hours"], "168")

        seen_urls: list[str] = []

        def fake_get_7d(url: str, headers: dict, timeout: float):
            seen_urls.append(url)
            return _FakeResp(
                200,
                {
                    "step": 3600,
                    "metrics": [{"ts": int(t0 - 3600), "cpu": 5.0, "mem_used": 100, "mem_total": 1000, "net_rx": 10, "net_tx": 20}],
                    "ping": [{"task_id": 1, "ts": int(t0 - 3600), "latency": 42.0, "loss": 0.0}],
                    "probes": {"1": "电信"},
                    "loss": {"1": 0.0},
                },
            )

        with mock.patch.object(probe._http, "get", side_effect=fake_get_7d):
            h1 = probe.fetch_node_history(repo.get_settings(), 1, hours=168, now_ts=t0)
            self.assertEqual(h1["hours"], 168)
            self.assertFalse(h1["cached"])
            self.assertTrue(any("hours=168&points=120" in u for u in seen_urls))
            # 90 秒后（>45s 但 <120s）7 天查询依然命中缓存
            h2 = probe.fetch_node_history(repo.get_settings(), 1, hours=168, now_ts=t0 + 90)
            self.assertTrue(h2["cached"])

        # 2) 自动签发唯一只读保险丝 Token，可调 /api/v1/fuse/heartbeat/{id}，写操作被 403 拒绝
        tok_res = client.get("/api/v1/fuse/token")
        self.assertEqual(tok_res.status_code, 200, tok_res.text)
        ro_token = tok_res.json()["token"]
        self.assertTrue(ro_token.startswith("cdt_fuse_"))

        ro_client = TestClient(main.app)
        hb = ro_client.get(
            f"/api/v1/fuse/heartbeat/{srv['id']}",
            headers={"Authorization": f"Bearer {ro_token}"},
        )
        self.assertEqual(hb.status_code, 200, hb.text)
        hb_data = hb.json()
        self.assertTrue(hb_data["ok"])
        self.assertAlmostEqual(hb_data["official_cdt_gb"], 140.0, places=2)
        self.assertAlmostEqual(hb_data["threshold_gb"], 192.0, places=2)

        # readonly Token 写接口被 403 拒绝
        denied = ro_client.post(
            "/api/v1/fuse/script",
            headers={"Authorization": f"Bearer {ro_token}"},
            json={"server_id": srv["id"], "guard_url": "https://guard.example.com"},
        )
        self.assertEqual(denied.status_code, 403)

        # 3) 管理员生成默认「阻断非 SSH 出向」脚本（留空 api_token 时自动嵌入唯一 fuse_token）
        bad_url = client.post(
            "/api/v1/fuse/script",
            headers=hdrs,
            json={"server_id": srv["id"], "guard_url": "https://guard.example.com;rm -rf /"},
        )
        self.assertEqual(bad_url.status_code, 400)

        gen = client.post(
            "/api/v1/fuse/script",
            headers=hdrs,
            json={
                "server_id": srv["id"],
                "guard_url": "https://guard.example.com/",
                "action": "block_outbound",
                "trigger_mode": "threshold",
                "grace_minutes": 15,
                "ssh_port": 2222,
            },
        )
        self.assertEqual(gen.status_code, 200, gen.text)
        data = gen.json()
        self.assertEqual(data["action"], "block_outbound")
        self.assertEqual(data["ssh_port"], 2222)
        script = data["script"]
        self.assertIn("CDT_GUARD_FUSE", script)
        self.assertIn(ro_token, script)
        self.assertIn("SSH_PORT='2222'", script)
        self.assertIn("HAS_ANCHOR", script)
        self.assertIn("--reset)", script)
        self.assertIn("--test)", script)
        self.assertIn("--status)", script)
        # 校验 install_cmd 里的 base64 精确还原为 script
        b64_part = data["install_cmd"].split("printf '%s' '")[1].split("' | base64")[0]
        self.assertEqual(base64.b64decode(b64_part).decode("utf-8"), script)

        # 轮换 Token 后旧 Token 失效，新 Token 生效
        rot = client.post("/api/v1/fuse/token/rotate", headers=hdrs)
        self.assertEqual(rot.status_code, 200, rot.text)
        new_tok = rot.json()["token"]
        self.assertNotEqual(new_tok, ro_token)
        self.assertEqual(
            ro_client.get(f"/api/v1/fuse/heartbeat/{srv['id']}", headers={"Authorization": f"Bearer {ro_token}"}).status_code,
            401,
        )
        self.assertEqual(
            ro_client.get(f"/api/v1/fuse/heartbeat/{srv['id']}", headers={"Authorization": f"Bearer {new_tok}"}).status_code,
            200,
        )

        # 校验 rate_limit 与 poweroff 动作同样可用
        gen_tc = fuse.build_fuse_script(srv, guard_url="http://100.100.1.2:8000", action="rate_limit", rate_mbps=2.5)
        self.assertIn("RATE_MBPS='2.5'", gen_tc["script"])
        self.assertIn("41641", gen_tc["script"])
        gen_off = fuse.build_fuse_script(srv, guard_url="https://guard.example.com", action="poweroff", trigger_mode="timeout")
        self.assertIn("TRIGGER_MODE='timeout'", gen_off["script"])
        self.assertIn("poweroff", gen_off["script"])

    def test_13_long_lag_24h_persistence_settled_calibration_and_manual_align(self) -> None:
        """覆盖阿里云 5-6h+ 出账延迟、容器重启持久化、8h 停机落定归零、24h 防漂移上限与一键校准 API。"""
        t0 = 1_765_000_000.0

        # 1) 冷启动直接捕获 HK-CDT-2 真实场景：官方 2.00 GB，探针本月 10.15 GB（延迟 6h 未入账）
        srv = _add_server(
            label="HK-CDT-2",
            ip="8.218.144.159",
            instance_id="i-hk-2",
            used_gb=2.00,
            quota_gb=200.0,
            threshold_gb=192.0,
            status="Running",
            checked_at=int(t0),
        )
        n_cold = probe.normalize_node(_sample_node(2, "香港 CDT 2", "8.218.144.159", month_tx_gb=10.15, tx_bps=2_500_000))
        r_cold = probe.compute_unbilled_delta(srv, n_cold, now_ts=t0)
        self.assertAlmostEqual(r_cold["unbilled_tx_gb"], 8.15, places=2)
        self.assertAlmostEqual(r_cold["estimated_total_gb"], 10.15, places=2)
        self.assertEqual(r_cold["calibration_kind"], "init_month_tx")
        self.assertEqual(r_cold["lag_window_hours"], 24)
        self.assertFalse(r_cold["plausible"])

        # 2) 持续 6 小时阿里云未结算（分小时持续跑流 +6.0 GB -> 16.15 GB），24h 窗口绝不蒸发早期流量
        t_cur = t0
        cur_month_tx = 10.15
        for h in range(1, 7):
            t_cur = t0 + h * 3600
            cur_month_tx += 1.0
            srv_tick = dict(srv, traffic_used=2.00, traffic_checked_at=int(t_cur))
            n_tick = probe.normalize_node(
                _sample_node(2, "香港 CDT 2", "8.218.144.159", month_tx_gb=cur_month_tx, tx_bps=500_000)
            )
            r_tick = probe.compute_unbilled_delta(srv_tick, n_tick, now_ts=t_cur)
        self.assertAlmostEqual(r_tick["estimated_total_gb"], 16.15, places=2)
        self.assertAlmostEqual(r_tick["unbilled_tx_gb"], 14.15, places=2)
        self.assertTrue(r_tick["plausible"])

        # 3) 模拟容器重启/升级（清空内存缓存，保留 SQLite probe_calibrations）
        probe.reset_runtime_state()
        t_restart = t_cur + 600
        srv_restart = dict(srv, traffic_used=2.50, traffic_checked_at=int(t_restart))
        n_restart = probe.normalize_node(
            _sample_node(2, "香港 CDT 2", "8.218.144.159", month_tx_gb=16.65, tx_bps=500_000)
        )
        r_restart = probe.compute_unbilled_delta(srv_restart, n_restart, now_ts=t_restart)
        self.assertAlmostEqual(r_restart["estimated_total_gb"], 16.65, places=2)
        self.assertAlmostEqual(r_restart["unbilled_tx_gb"], 14.15, places=2)
        self.assertTrue(r_restart["plausible"])

        # 4) 轮班停机 8 小时落定自动归零校准：
        #    停机后阿里云追平到 15.45 GB（说明探针 16.65 GB 中含 +1.20 GB 内网/重传虚高）
        t_stop_6h = t_restart + 6 * 3600
        srv_settling = dict(srv, instance_status="Stopped", traffic_used=15.45, traffic_checked_at=int(t_stop_6h))
        n_stopped = probe.normalize_node(
            _sample_node(2, "香港 CDT 2", "8.218.144.159", online=False, month_tx_gb=16.65, tx_bps=0)
        )
        r_wait = probe.compute_unbilled_delta(srv_settling, n_stopped, now_ts=t_stop_6h)
        # 尚未满 8h 静默且官方刚变动 -> 暂不提前归零
        self.assertAlmostEqual(r_wait["unbilled_tx_gb"], 1.20, places=2)

        t_stop_8h30 = t_restart + 8 * 3600 + 1800  # 距最后活动 8.5h，距最后官方变动 2.5h >= 2h
        srv_settled = dict(srv, instance_status="Stopped", traffic_used=15.45, traffic_checked_at=int(t_stop_8h30))
        r_settled = probe.compute_unbilled_delta(srv_settled, n_stopped, now_ts=t_stop_8h30)
        self.assertEqual(r_settled["unbilled_tx_gb"], 0.0)
        self.assertAlmostEqual(r_settled["estimated_total_gb"], 15.45, places=2)
        self.assertAlmostEqual(r_settled["bias_gb"], 1.20, places=2)
        self.assertEqual(r_settled["calibration_kind"], "settled_auto")
        self.assertIsNotNone(r_settled["drift_pct"])
        self.assertGreater(float(r_settled["drift_pct"]), 5.0)

        # 5) 24h 超长窗防累积漂移（不关机 24/7 单机）：
        #    先在 t_day1 产生 +4.0 GB 虚高（官方始终停在 15.45），26 小时后该虚高自动被 24h 上限吸收进 bias
        t_day1 = t_stop_8h30 + 600
        srv_run = dict(srv, instance_status="Running", traffic_used=15.45, traffic_checked_at=int(t_day1))
        n_vpc = probe.normalize_node(
            _sample_node(2, "香港 CDT 2", "8.218.144.159", month_tx_gb=20.65, tx_bps=200_000)
        )
        r_vpc = probe.compute_unbilled_delta(srv_run, n_vpc, now_ts=t_day1)
        self.assertAlmostEqual(r_vpc["unbilled_tx_gb"], 4.0, places=2)

        # 25 小时后仍在跑低速（期间仅新增 0.2 GB），老的 4.0 GB 虚高应被自动吸收，只剩 0.2 GB
        t_day2 = t_day1 + 25 * 3600
        srv_run2 = dict(srv, instance_status="Running", traffic_used=15.45, traffic_checked_at=int(t_day2))
        n_vpc2 = probe.normalize_node(
            _sample_node(2, "香港 CDT 2", "8.218.144.159", month_tx_gb=20.85, tx_bps=50_000)
        )
        r_cap = probe.compute_unbilled_delta(srv_run2, n_vpc2, now_ts=t_day2)
        self.assertLessEqual(r_cap["unbilled_tx_gb"], 0.25)
        self.assertEqual(r_cap["calibration_kind"], "window_cap")
        self.assertGreater(r_cap["bias_gb"], 5.0)

        # 6) 手动一键对齐 API（POST /api/v1/servers/{id}/probe-calibrate）+ 立即解开误锁
        client = TestClient(main.app)
        self.assertEqual(
            client.post("/api/v1/auth/login", json={"username": "admin", "password": "AdminPass12345"}).status_code,
            200,
        )
        hdrs = {"X-CDT-CSRF": client.cookies.get("cdt_mgmt_csrf", "")}
        repo.set_settings({"probe_enabled": "1", "probe_url": "https://monitor.example.com", "probe_auto_match": "1"})
        probe.inject_snapshot([_sample_node(2, "香港 CDT 2", "8.218.144.159", month_tx_gb=25.0)], now_ts=t_day2 + 60)
        probe.set_probe_hold(srv["id"], seconds=probe.PROBE_HOLD_SEC, now_ts=t_day2 + 60)
        self.assertTrue(probe.is_probe_held(srv["id"], now_ts=t_day2 + 65))

        cal_res = client.post(f"/api/v1/servers/{srv['id']}/probe-calibrate", headers=hdrs)
        self.assertEqual(cal_res.status_code, 200, cal_res.text)
        cal_data = cal_res.json()
        self.assertTrue(cal_data["ok"])
        self.assertEqual(cal_data["unbilled_tx_gb"], 0.0)
        self.assertEqual(cal_data["calibration_kind"], "manual")
        self.assertAlmostEqual(cal_data["bias_gb"], 23.0, places=2)
        self.assertFalse(probe.is_probe_held(srv["id"], now_ts=t_day2 + 70))

    def test_14_fuse_hardening_persisted_watermark_and_script_invariants(self) -> None:
        """验证保险丝四项加固：心跳持久化水位兜底、跨月回落、1m/3m 快熔断、防误解封、防火墙自愈与多 IP 放行。"""
        now_ts = time.time()
        srv = _add_server(
            label="HK-FUSE-2",
            ip="8.218.144.159",
            instance_id="i-hk-fuse-2",
            used_gb=175.0,
            quota_gb=200.0,
            threshold_gb=192.0,
            status="Running",
            checked_at=int(now_ts),
        )
        sid = int(srv["id"])
        cur_month = probe._bill_month_key(now_ts)

        # 1) 写入持久化 probe_calibrations（模拟 Monitor Hub 随后彻底断线 / 探针关闭）
        repo.upsert_probe_calibration(
            sid,
            {
                "node_id": 2,
                "month_key": cur_month,
                "bias_gb": 0.0,
                "last_cdt_gb": 175.0,
                "last_cdt_change_ts": int(now_ts - 3600),
                "last_tx_gb": 186.5,
                "last_tx_active_ts": int(now_ts - 60),
                "watermark_gb": 186.5,
                "calibrated_at": int(now_ts - 3600),
                "calibration_kind": "init_month_tx",
                "ring_json": "[]",
                "updated_at": int(now_ts - 30),
            },
        )
        repo.set_settings({"probe_enabled": "0", "probe_url": ""})

        client = TestClient(main.app)
        self.assertEqual(
            client.post("/api/v1/auth/login", json={"username": "admin", "password": "AdminPass12345"}).status_code,
            200,
        )
        tok = client.get("/api/v1/fuse/token").json()["token"]
        ro = TestClient(main.app)
        hb = ro.get(f"/api/v1/fuse/heartbeat/{sid}", headers={"Authorization": f"Bearer {tok}"})
        self.assertEqual(hb.status_code, 200, hb.text)
        hb_data = hb.json()
        self.assertAlmostEqual(hb_data["official_cdt_gb"], 175.0, places=2)
        # 即使 Monitor Hub 离线，心跳也必须从 SQLite 持久化水位兜底返回 186.5 GB！
        self.assertAlmostEqual(hb_data["estimated_total_gb"], 186.5, places=2)
        self.assertEqual(hb_data["billing_month"], cur_month)

        # 2) 若官方 CDT 跨月清零回落到 0.2 GB，心跳不再沿用上月旧水位
        repo.update_server_runtime(sid, traffic=0.2)
        hb_roll = ro.get(f"/api/v1/fuse/heartbeat/{sid}", headers={"Authorization": f"Bearer {tok}"}).json()
        self.assertAlmostEqual(hb_roll["estimated_total_gb"], 0.2, places=2)

        # 3) 生成加固后的 POSIX sh 保险丝脚本并验证关键护栏
        gen = fuse.build_fuse_script(
            srv,
            guard_url="https://guard.example.com:8443",
            api_token=tok,
            action="block_outbound",
            trigger_mode="threshold",
            grace_minutes=15,
            ssh_port=2222,
        )
        script = gen["script"]
        self.assertEqual(gen["fast_threshold_grace"], 3)
        self.assertIn("* * * * * /usr/local/bin/cdt-guard-fuse.sh", gen["install_cmd"])
        for marker in (
            "STEP_MINUTES='1'",
            "FAST_THRESHOLD_GRACE='3'",
            "PEAK_EST_GB=",
            "LAST_SERVER_CDT_GB=",
            "LAST_MONTH=",
            "TRIP_REASON=",
            "is_fuse_active()",
            "HOLD_FUSE",
            "SELF_HEAL",
            "resolve_guard_ips()",
            "resolve_guard_ips6()",
            "curl -4 -fsS",
            "billing_month",
        ):
            self.assertIn(marker, script, f"保险丝脚本缺少加固项：{marker}")

    def test_15_dual_track_samples_lag_ribbon_and_ring_reconstruction(self) -> None:
        """验证双轨历史采样（traffic_samples.est_used）、升级后 24h 环回填以及接口对齐行为。"""
        now_ts = int(time.time())
        t_start = now_ts - 18 * 3600
        srv = _add_server(
            label="HK-CDT-1",
            ip="47.242.53.119",
            instance_id="i-hk-chart-1",
            used_gb=23.1,
            quota_gb=200.0,
            threshold_gb=190.0,
            status="Running",
            checked_at=now_ts,
        )
        sid = int(srv["id"])

        # 1) 模拟老版本升级前落库的纯官方采样（est_used=NULL）：官方在 23.1 GB 滞后停滞 6 小时
        repo.add_sample(sid, 12.0, "Running", now_ts=t_start)
        repo.add_sample(sid, 18.5, "Running", now_ts=now_ts - 10 * 3600)
        repo.add_sample(sid, 23.1, "Running", now_ts=now_ts - 6 * 3600)
        repo.add_sample(sid, 23.1, "Running", now_ts=now_ts - 3 * 3600)
        repo.add_sample(sid, 23.1, "Running", now_ts=now_ts - 1200)

        # 2) 验证 add_sample 在官方不动但探针爬升时按节流策略落盘 est_used
        repo.add_sample(sid, 23.1, "Running", est_used=25.0, now_ts=now_ts - 900)
        # 间隔 < 120s 且增幅 < 0.25 GB 应被节流跳过
        repo.add_sample(sid, 23.1, "Running", est_used=25.1, now_ts=now_ts - 850)
        # 增幅 >= 0.25 GB 应立即记录
        repo.add_sample(sid, 23.1, "Running", est_used=26.5, now_ts=now_ts - 840)
        raw_samples = repo.list_samples(sid, hours=24)
        est_recorded = [r["est_used"] for r in raw_samples if r.get("est_used") is not None]
        self.assertEqual(len(est_recorded), 2)
        self.assertAlmostEqual(est_recorded[0], 25.0, places=2)
        self.assertAlmostEqual(est_recorded[1], 26.5, places=2)

        # 3) 注入探针快照并推进 24h 校准环，让探针累计多跑 +7.4 GB -> 30.5 GB（官方仍 23.1 GB）
        repo.set_settings({"probe_enabled": "1", "probe_url": "https://monitor.example.com", "probe_auto_match": "1"})
        probe.reset_runtime_state(clear_db=True)
        probe.inject_snapshot(
            [_sample_node(1, "香港 CDT 1", "47.242.53.119", month_tx_gb=22.34, tx_bps=1_200_000)],
            now_ts=float(now_ts - 3 * 3600),
        )
        probe.refresh_calibrations([srv], repo.get_settings(), now_ts=float(now_ts - 3 * 3600))
        probe.inject_snapshot(
            [_sample_node(1, "香港 CDT 1", "47.242.53.119", month_tx_gb=26.04, tx_bps=1_200_000)],
            now_ts=float(now_ts - 90 * 60),
        )
        probe.refresh_calibrations([srv], repo.get_settings(), now_ts=float(now_ts - 90 * 60))
        probe.inject_snapshot(
            [_sample_node(1, "香港 CDT 1", "47.242.53.119", month_tx_gb=29.74, tx_bps=1_200_000)],
            now_ts=float(now_ts),
        )
        probe.refresh_calibrations([srv], repo.get_settings(), now_ts=float(now_ts))

        # 4) 调用 GET /api/v1/servers/{id}/samples?range=24h 验证返回双轨折线与未入账差值带
        client = TestClient(main.app)
        self.assertEqual(
            client.post("/api/v1/auth/login", json={"username": "admin", "password": "AdminPass12345"}).status_code,
            200,
        )
        hdrs = {"X-CDT-CSRF": client.cookies.get("cdt_mgmt_csrf", "")}
        res = client.get(f"/api/v1/servers/{sid}/samples?range=24h")
        self.assertEqual(res.status_code, 200, res.text)
        body = res.json()
        summary = body["summary"]
        self.assertTrue(summary["has_probe_series"])
        self.assertAlmostEqual(summary["current_gb"], 23.1, places=1)
        self.assertAlmostEqual(summary["effective_current_gb"], 30.5, places=1)
        self.assertGreaterEqual(summary["max_lag_gap_gb"], 7.3)
        last_pt = summary["points"][-1]
        self.assertAlmostEqual(last_pt["used_gb"], 23.1, places=1)
        self.assertAlmostEqual(last_pt["est_used_gb"], 30.5, places=1)
        # 确保有多个中间点也拿到 est_used_gb（保证能画出平滑双线与差值带）
        est_pts = [p for p in summary["points"] if p.get("est_used_gb") is not None]
        self.assertGreaterEqual(len(est_pts), 3)

        # 5) 点击「按官方对齐」后再次拉取 samples，末点探针估算立刻回贴至官方 23.1 GB
        cal = client.post(f"/api/v1/servers/{sid}/probe-calibrate", headers=hdrs)
        self.assertEqual(cal.status_code, 200, cal.text)
        res_after = client.get(f"/api/v1/servers/{sid}/samples?range=24h").json()
        self.assertAlmostEqual(res_after["summary"]["effective_current_gb"], 23.1, places=1)
        self.assertAlmostEqual(res_after["summary"]["points"][-1]["est_used_gb"], 23.1, places=1)

    def test_16_restore_rounding_jitter_never_false_resets(self) -> None:
        """复现并回归测试：重启恢复旧版 4 位小数向上舍入（+53KB）与轻微回落抖动绝不误触发 reset 洗掉水位。"""
        t0 = 1_765_100_000.0
        srv = _add_server(
            label="HK-CDT-1",
            ip="47.242.53.119",
            instance_id="i-hk-round-1",
            used_gb=23.107,
            quota_gb=200.0,
            threshold_gb=190.0,
            status="Running",
            checked_at=int(t0),
        )
        sid = int(srv["id"])
        month_key = probe._bill_month_key(t0)

        # 1) 模拟旧版 v1.0.4 落库：真实 month_tx = 31.51506 GiB，但旧代码 round(..., 4) 向上舍入存成 31.5151
        repo.upsert_probe_calibration(
            sid,
            {
                "node_id": 1,
                "month_key": month_key,
                "bias_gb": -0.7597,
                "last_cdt_gb": 23.107,
                "last_cdt_change_ts": int(t0 - 10800),
                "last_tx_gb": 31.5151,
                "last_tx_active_ts": int(t0 - 8),
                "watermark_gb": 32.2749,
                "calibrated_at": int(t0 - 14400),
                "calibration_kind": "init",
                "ring_json": f"[[{int(t0 - 14400)}, 0.0], [{int(t0 - 8)}, 9.1679]]",
                "updated_at": int(t0 - 8),
            },
        )
        probe.reset_runtime_state()  # 清空内存缓存模拟容器重启

        # 2) 重启 8 秒后拉到真实 cur_tx = 31.51506 GiB（比库里 31.5151 少约 43 KB）
        n_same = probe.normalize_node(_sample_node(1, "香港 CDT 1", "47.242.53.119", month_tx_gb=31.51506))
        r_after = probe.compute_unbilled_delta(srv, n_same, now_ts=t0)
        self.assertNotEqual(r_after["calibration_kind"], "reset")
        self.assertAlmostEqual(r_after["estimated_total_gb"], 32.275, places=2)
        self.assertAlmostEqual(r_after["unbilled_tx_gb"], 9.168, places=2)
        self.assertAlmostEqual(r_after["bias_gb"], -0.76, places=2)

        # 3) 稳态运行期间遇到 <= 10 MB 的轻微负抖动（例如 -2 MB），绝不误触发 reset
        n_jitter = probe.normalize_node(_sample_node(1, "香港 CDT 1", "47.242.53.119", month_tx_gb=31.513))
        r_jitter = probe.compute_unbilled_delta(srv, n_jitter, now_ts=t0 + 15)
        self.assertNotEqual(r_jitter["calibration_kind"], "reset")
        self.assertAlmostEqual(r_jitter["estimated_total_gb"], 32.275, places=2)

        # 4) 随后继续跑 +4.03 GB -> 水位正确累加到 36.305 GB（偏置保持 -0.76 GB）
        n_grow = probe.normalize_node(_sample_node(1, "香港 CDT 1", "47.242.53.119", month_tx_gb=35.54506))
        r_grow = probe.compute_unbilled_delta(srv, n_grow, now_ts=t0 + 1800)
        self.assertAlmostEqual(r_grow["estimated_total_gb"], 36.305, places=2)
        self.assertAlmostEqual(r_grow["bias_gb"], -0.76, places=2)

        # 5) 再次重启并落盘全精度 float64 last_tx_gb：验证再次重启后仍零误差恢复
        probe._persist_calibration(sid, probe._anchors[sid], probe._tx_tracks[sid], t0 + 1800, force=True)
        saved_row = repo.get_probe_calibration(sid)
        assert saved_row is not None
        self.assertAlmostEqual(float(saved_row["last_tx_gb"]), 35.54506, places=5)
        probe.reset_runtime_state()
        r_restart2 = probe.compute_unbilled_delta(srv, n_grow, now_ts=t0 + 1810)
        self.assertAlmostEqual(r_restart2["estimated_total_gb"], 36.305, places=2)
        self.assertAlmostEqual(r_restart2["bias_gb"], -0.76, places=2)

        # 6) 真正大幅度归零（35.54 GB -> 0.1 GB）依然正常触发 reset 安全重锚
        n_real_reset = probe.normalize_node(_sample_node(1, "香港 CDT 1", "47.242.53.119", month_tx_gb=0.1))
        r_real_reset = probe.compute_unbilled_delta(srv, n_real_reset, now_ts=t0 + 1850)
        self.assertEqual(r_real_reset["calibration_kind"], "reset")
        self.assertEqual(r_real_reset["unbilled_tx_gb"], 0.0)


if __name__ == "__main__":
    unittest.main(verbosity=2)
