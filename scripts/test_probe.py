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

from app import aliyun, db, main, notify, ops, probe, repo, scheduler, security  # noqa: E402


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
        "api_tokens",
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
        with mock.patch.object(aliyun, "stop_instance", autospec=True) as mock_stop, mock.patch.object(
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

        # 测试加密备份导出/恢复保留 monitor_node_id
        env = ops.export_backup("BackupPassphrase99")
        ops.import_backup(env, "BackupPassphrase99", mode="replace")
        restored = repo.list_servers()
        self.assertEqual(len(restored), 1)
        self.assertEqual(int(restored[0]["monitor_node_id"]), 42)


if __name__ == "__main__":
    unittest.main(verbosity=2)
