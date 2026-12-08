"""v2.0 强力优化全量回归与专项验证测试。

覆盖：
1. 核心性能与防烧钱：AcsClient 池、轮内 CDT 流量去重、并发刷新、ForceStop 紧急强停、流量/低余额/预算预警；
2. DDNS 与通知增强：多级公共后缀识别、IPv6(AAAA)、CF 缓存与自动创建、阿里云 DNS(Alidns)、TG 反代地址；
3. 安全与运维：HTTPS Secure Cookie、安全响应头、只读/管理 API Token、Prometheus /metrics、加密备份导出/恢复、CSV/JSON 批量导入。
"""

from __future__ import annotations

import atexit
import json
import os
import shutil
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

# 独立临时数据目录，不污染工作区
_TMP_DIR = tempfile.mkdtemp(prefix="cdt-v2-test-")
os.environ["CDT_DATA_DIR"] = _TMP_DIR
os.environ["CDT_DRY_RUN"] = "0"


def _cleanup_tmp() -> None:
    try:
        conn = getattr(db._local, "conn", None)
        if conn is not None:
            conn.close()
    except Exception:
        pass
    shutil.rmtree(_TMP_DIR, ignore_errors=True)


atexit.register(_cleanup_tmp)

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from fastapi.testclient import TestClient

from app import aliyun, api, billing, db, ddns, dns, main, notify, ops, repo, shift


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
        "api_tokens",
        "settings",
    ):
        conn.execute(f"DELETE FROM {tbl}")
    for k, v in db.DEFAULTS.items():
        conn.execute("INSERT INTO settings(key, value) VALUES(?, ?)", (k, v))
    ddns.clear_cache()


class TestV2Enhancements(unittest.TestCase):
    def setUp(self) -> None:
        db.init_db()
        _reset_db()
        self.app = main.create_app()
        self.client = TestClient(self.app)

    def _setup_admin(self, proto: str = "http") -> dict[str, str]:
        headers = {"X-Forwarded-Proto": proto} if proto == "https" else {}
        r = self.client.post(
            "/api/v1/setup",
            json={"username": "admin", "password": "StrongPassword123!"},
            headers=headers,
        )
        self.assertEqual(r.status_code, 200, r.text)
        csrf = self.client.cookies.get("cdt_mgmt_csrf", "")
        return {"X-CDT-CSRF": csrf}

    # 1) 多级后缀 & IPv6 校验
    def test_ddns_multi_tld_and_ipv6(self) -> None:
        self.assertEqual(ddns.split_domain_rr("cdt.example.com"), ("example.com", "cdt"))
        self.assertEqual(ddns.split_domain_rr("a.b.example.com.cn"), ("example.com.cn", "a.b"))
        self.assertEqual(ddns.split_domain_rr("hk.myhost.co.uk"), ("myhost.co.uk", "hk"))
        self.assertEqual(ddns.split_domain_rr("node.demo.eu.org"), ("demo.eu.org", "node"))
        self.assertEqual(ddns.split_domain_rr("example.com.hk"), ("example.com.hk", "@"))

        self.assertTrue(ddns.is_public_ipv6("2408:4005:100::1"))
        self.assertFalse(ddns.is_public_ipv6("fe80::1"))
        self.assertFalse(ddns.is_public_ipv6("::1"))
        self.assertFalse(ddns.is_public_ipv6("47.243.1.1"))
        self.assertTrue(ddns.is_public_ip("2408:4005:100::1", "AAAA"))
        self.assertFalse(ddns.is_public_ip("47.243.1.1", "AAAA"))

    # 2) Cloudflare 缓存 & 自动创建记录 & IPv6 AAAA
    def test_ddns_cloudflare_cache_and_autocreate(self) -> None:
        cfg = {
            "ddns_enabled": "1",
            "ddns_provider": "cloudflare",
            "ddns_cf_auth_mode": "token",
            "ddns_cf_token": "tok-test-1234",
            "ddns_ttl": "60",
            "ddns_proxied": "0",
            "ddns_auto_create": "1",
        }
        calls: list[tuple[str, str]] = []

        class FakeResp:
            def __init__(self, code: int, body: dict) -> None:
                self.status_code = code
                self._body = body
                self.content = json.dumps(body).encode()

            def json(self) -> dict:
                return self._body

        def fake_get(url: str, **kwargs):
            calls.append(("GET", url))
            if url.endswith("/zones"):
                name = kwargs.get("params", {}).get("name")
                if name == "example.com.cn":
                    return FakeResp(200, {"success": True, "result": [{"id": "zone-cn-1"}]})
                return FakeResp(200, {"success": True, "result": []})
            if "/dns_records" in url:
                return FakeResp(200, {"success": True, "result": []})
            raise AssertionError(url)

        def fake_post(url: str, **kwargs):
            calls.append(("POST", url))
            body = kwargs.get("json", {})
            self.assertEqual(body["type"], "AAAA")
            self.assertEqual(body["content"], "2408:4005:100::9")
            return FakeResp(200, {"success": True, "result": {"id": "rec-v6-1"}})

        def fake_put(url: str, **kwargs):
            calls.append(("PUT", url))
            return FakeResp(200, {"success": True, "result": {"id": "rec-v6-1"}})

        with (
            mock.patch("app.ddns.requests.get", side_effect=fake_get),
            mock.patch("app.ddns.requests.post", side_effect=fake_post),
            mock.patch("app.ddns.requests.put", side_effect=fake_put),
        ):
            r1 = ddns.sync("2408:4005:100::9", cfg, record="v6.example.com.cn", record_type="AAAA")
            self.assertEqual(r1.status, ddns.STATUS_SYNCED)
            self.assertTrue(r1.changed)

            # 第二次换新 IPv6 应直接命中 Zone + Record ID 缓存，仅发 PUT 不再 GET /zones 或 GET /dns_records
            calls.clear()
            r2 = ddns.sync("2408:4005:100::10", cfg, record="v6.example.com.cn", record_type="AAAA")
            self.assertEqual(r2.status, ddns.STATUS_SYNCED)
            self.assertEqual([m for m, _ in calls], ["PUT"])

    # 3) 阿里云 DNS（Alidns）更新、自动创建与 TTL 600 兜底
    def test_ddns_alidns_autocreate_and_ttl_fallback(self) -> None:
        cfg = {
            "ddns_enabled": "1",
            "ddns_provider": "aliyun",
            "ddns_ali_ak": "LTAI-test",
            "ddns_ali_sk": "secret-test",
            "ddns_ttl": "60",
            "ddns_auto_create": "1",
        }
        actions: list[tuple[str, dict]] = []

        def fake_alidns(config, action, params):
            actions.append((action, dict(params)))
            if action == "DescribeSubDomainRecords":
                return {"DomainRecords": {"Record": []}}
            if action == "AddDomainRecord" and params.get("TTL") == "60":
                raise RuntimeError("InvalidTTL: minimum TTL is 600")
            return {"RecordId": "ali-rec-1"}

        with mock.patch("app.ddns._alidns_call", side_effect=fake_alidns):
            res = ddns.sync("47.243.1.88", cfg, record="hk.example.com.cn", record_type="A")
            self.assertEqual(res.status, ddns.STATUS_SYNCED)
            self.assertEqual([a for a, _ in actions], ["DescribeSubDomainRecords", "AddDomainRecord", "AddDomainRecord"])
            self.assertEqual(actions[-1][1]["TTL"], "600")
            self.assertEqual(actions[-1][1]["DomainName"], "example.com.cn")
            self.assertEqual(actions[-1][1]["RR"], "hk")

    # 4) Telegram 自定义反代 API Base
    def test_telegram_custom_api_base(self) -> None:
        called: list[str] = []

        class OkResp:
            status_code = 200
            text = '{"ok":true}'

        def fake_post(url: str, **kwargs):
            called.append(url)
            return OkResp()

        cfg = {
            "notify_tg_enabled": "1",
            "notify_tg_token": "123:ABC",
            "notify_tg_chat_id": "999",
            "notify_tg_api_base": "https://tg-proxy.example.workers.dev/",
        }
        msg = notify.Message(kind="test", title="T", html="<b>Hi</b>", text="Hi")
        with mock.patch("app.notify.requests.post", side_effect=fake_post):
            notify.send(cfg, "telegram", msg)
        self.assertEqual(called, ["https://tg-proxy.example.workers.dev/bot123:ABC/sendMessage"])

    # 5) 轮内 CDT 流量去重缓存 + 并发刷新 + ForceStop + 流量/余额/账单预警
    def test_perf_cache_forcestop_and_warnings(self) -> None:
        s1 = repo.upsert_server(
            {
                "label": "香港-1",
                "access_key_id": "AK-SHARED",
                "access_key_secret": "SK-SHARED",
                "region_id": "cn-hongkong",
                "instance_id": "i-hk1",
                "quota_gb": 200,
                "threshold_gb": 180,
                "force_stop": False,
            }
        )
        s2 = repo.upsert_server(
            {
                "label": "新加坡-1",
                "access_key_id": "AK-SHARED",
                "access_key_secret": "SK-SHARED",
                "region_id": "ap-southeast-1",
                "instance_id": "i-sg1",
                "quota_gb": 200,
                "threshold_gb": 180,
                "force_stop": True,
            }
        )

        # 验证轮内 CDT 流量去重（同一 AK 两台机器只打一次 _cdt_traffic_details）
        cdt_hits = 0

        def fake_cdt_details(_client):
            nonlocal cdt_hits
            cdt_hits += 1
            return (
                [{"BusinessRegionId": "cn-hongkong", "Traffic": 160 * (1024**3)}],
                True,
            )

        with (
            mock.patch("app.aliyun._client", return_value=object()),
            mock.patch("app.aliyun._cdt_traffic_details", side_effect=fake_cdt_details),
            mock.patch(
                "app.aliyun.get_instance",
                side_effect=lambda acc: aliyun.InstanceInfo(
                    "Running", "", "47.243.1.1", acc["region_id"], "2408:4005:1::1"
                ),
            ),
        ):
            repo.set_settings({"traffic_warn_pct": "85", "notify_on_warn": "1"})
            warns: list[notify.Message] = []
            with mock.patch("app.notify.send_all", side_effect=lambda _c, m: (warns.append(m), {"tg": "ok"})[1]):
                servers = repo.list_servers(decrypt_secret=True)
                errs = shift.parallel_refresh(servers, with_traffic=True)
                self.assertEqual(errs, {s1: None, s2: None})
                # 同 AK 两台机只触发一次 CDT API 调用
                self.assertEqual(cdt_hits, 1)
                # 160 GB >= 180 * 85% (153 GB)，两台各自触发一次预警
                self.assertEqual(len(warns), 2)
                self.assertEqual(warns[0].kind, "traffic_warn")
                # 验证 IPv6 已写入数据库
                refreshed1 = repo.get_server(s1)
                self.assertEqual(refreshed1["public_ipv6"], "2408:4005:1::1")

                # 第二次刷新不重复发预警
                errs2 = shift.parallel_refresh(servers, with_traffic=True)
                self.assertEqual(errs2, {s1: None, s2: None})
                self.assertEqual(len(warns), 2)

        # 验证 ForceStop：普通停机按实例 force_stop，紧急超限停机按 force_stop_on_limit
        stop_calls: list[tuple[str, bool]] = []

        def spy_stop(account, mode="StopCharging", fallback=False, force=False):
            stop_calls.append((account["instance_id"], force))
            return mode

        with mock.patch("app.aliyun.stop_instance", side_effect=spy_stop):
            srv1 = repo.get_server(s1, decrypt_secret=True)
            srv2 = repo.get_server(s2, decrypt_secret=True)
            shift.stop_server_by_pref(srv1, urgent=False)
            shift.stop_server_by_pref(srv1, urgent=True)
            shift.stop_server_by_pref(srv2, urgent=False)
        self.assertEqual(stop_calls, [("i-hk1", False), ("i-hk1", True), ("i-sg1", True)])

        # 验证低余额与月账单预算预警
        repo.set_settings({"balance_warn_cny": "50", "cost_warn_cny": "100", "notify_on_warn": "1"})
        bill_warns: list[notify.Message] = []
        with (
            mock.patch("app.aliyun.get_instance_bill", return_value={"total": 120.5, "site": "china"}),
            mock.patch("app.aliyun.get_account_balance", return_value={"amount": 18.0, "currency": "CNY", "site": "china"}),
            mock.patch("app.notify.send_all", side_effect=lambda _c, m: (bill_warns.append(m), {"tg": "ok"})[1]),
        ):
            billing.refresh_server(s1, force=True)
            self.assertEqual({m.kind for m in bill_warns}, {"balance_warn", "cost_warn"})
            # 再刷一次不重复提醒
            billing.refresh_server(s1, force=True)
            self.assertEqual(len(bill_warns), 2)

    # 6) 安全响应头 + HTTPS Secure Cookie + API Token + Prometheus /metrics
    def test_security_tokens_and_metrics(self) -> None:
        https_client = TestClient(self.app, base_url="https://testserver")
        r_setup = https_client.post(
            "/api/v1/setup",
            json={"username": "admin", "password": "StrongPassword123!"},
        )
        self.assertEqual(r_setup.status_code, 200, r_setup.text)
        # 验证安全响应头
        h = https_client.get("/api/health")
        self.assertEqual(h.headers.get("x-content-type-options"), "nosniff")
        self.assertEqual(h.headers.get("x-frame-options"), "DENY")
        self.assertEqual(h.headers.get("referrer-policy"), "same-origin")

        # 验证 HTTPS / X-Forwarded-Proto: https 下登录 Cookie 自动带 Secure
        login_res = https_client.post(
            "/api/v1/auth/login",
            json={"username": "admin", "password": "StrongPassword123!"},
        )
        self.assertEqual(login_res.status_code, 200)
        set_cookies = login_res.headers.get_list("set-cookie")
        self.assertTrue(any("Secure" in c for c in set_cookies), set_cookies)

        # 同时验证 HTTP 反代透传 X-Forwarded-Proto: https 也会下发 Secure Cookie
        proxy_res = self.client.post(
            "/api/v1/auth/login",
            json={"username": "admin", "password": "StrongPassword123!"},
            headers={"X-Forwarded-Proto": "https"},
        )
        self.assertEqual(proxy_res.status_code, 200)
        self.assertTrue(any("Secure" in c for c in proxy_res.headers.get_list("set-cookie")))

        csrf = https_client.cookies.get("cdt_mgmt_csrf", "")
        headers = {"X-CDT-CSRF": csrf}

        # 创建 readonly 与 admin API Token
        r_ro = https_client.post(
            "/api/v1/tokens", json={"name": "prom", "scope": "readonly"}, headers=headers
        )
        self.assertEqual(r_ro.status_code, 200, r_ro.text)
        ro_token = r_ro.json()["token"]

        r_adm = https_client.post(
            "/api/v1/tokens", json={"name": "ci", "scope": "admin"}, headers=headers
        )
        self.assertEqual(r_adm.status_code, 200)
        adm_token = r_adm.json()["token"]

        # 新建无 Cookie 客户端测 Bearer Token
        raw_client = TestClient(self.app)
        # 无认证访问 /metrics 被 401 拒绝
        self.assertEqual(raw_client.get("/metrics").status_code, 401)
        # readonly Token 可以读取 /metrics 和 /api/v1/overview
        m_res = raw_client.get("/metrics", headers={"Authorization": f"Bearer {ro_token}"})
        self.assertEqual(m_res.status_code, 200)
        self.assertIn("cdt_servers_total", m_res.text)
        self.assertEqual(
            raw_client.get("/api/v1/overview", headers={"Authorization": f"Bearer {ro_token}"}).status_code,
            200,
        )
        # readonly Token 写操作被 403 拦截，且不能读取 /api/v1/tokens
        self.assertEqual(
            raw_client.post(
                "/api/v1/dns/records",
                json={"record": "ro.example.com"},
                headers={"Authorization": f"Bearer {ro_token}"},
            ).status_code,
            403,
        )
        self.assertEqual(
            raw_client.get("/api/v1/tokens", headers={"Authorization": f"Bearer {ro_token}"}).status_code,
            403,
        )
        # admin Token 可以写操作（且无需 Cookie/CSRF）
        add_res = raw_client.post(
            "/api/v1/dns/records",
            json={"record": "adm.example.com", "record_type": "AAAA"},
            headers={"Authorization": f"Bearer {adm_token}"},
        )
        self.assertEqual(add_res.status_code, 200, add_res.text)
        self.assertEqual(add_res.json()["record_type"], "AAAA")

        # 吊销 Token 后立即失效
        tok_id = r_ro.json()["id"]
        self.assertEqual(https_client.delete(f"/api/v1/tokens/{tok_id}", headers=headers).status_code, 200)
        self.assertEqual(
            raw_client.get("/metrics", headers={"Authorization": f"Bearer {ro_token}"}).status_code, 401
        )

    # 7) 批量导入（CSV + JSON）与一键加密备份/恢复
    def test_batch_import_and_encrypted_backup(self) -> None:
        headers = self._setup_admin()
        csv_text = (
            "label,access_key_id,access_key_secret,region_id,instance_id,site,quota_gb,threshold_gb,force_stop\n"
            "香港-A,LTAI111,SEC111,cn-hongkong,i-hk-a,china,200,180,true\n"
            "香港-B,LTAI222,SEC222,cn-hongkong,i-hk-b,china,200,180,false\n"
            "坏行,LTAI333,,cn-hongkong,i-bad,china,200,180,false\n"
        )
        res = self.client.post("/api/v1/servers/batch", json={"csv": csv_text}, headers=headers)
        self.assertEqual(res.status_code, 200, res.text)
        body = res.json()
        self.assertEqual(len(body["created"]), 2)
        self.assertEqual(len(body["errors"]), 1)

        s1_id = body["created"][0]["id"]
        s2_id = body["created"][1]["id"]
        repo.add_keepalive(s1_id, True, start_time="08:00", end_time="22:00")
        repo.ensure_dns_record("v6.example.com", record_type="AAAA")
        repo.bind_dns_record("v6.example.com", "server", s2_id)
        repo.set_settings({"traffic_warn_pct": "85", "notify_tg_api_base": "https://tg.example.com"})

        # 导出加密备份
        exp = self.client.post(
            "/api/v1/backup/export", json={"passphrase": "BackupSecret99!"}, headers=headers
        )
        self.assertEqual(exp.status_code, 200, exp.text)
        envelope = exp.json()
        self.assertEqual(envelope["format"], ops.BACKUP_FORMAT)

        # 错误口令应失败
        bad = self.client.post(
            "/api/v1/backup/import",
            json={"backup": envelope, "passphrase": "WrongPassword", "mode": "replace"},
            headers=headers,
        )
        self.assertEqual(bad.status_code, 400)

        # 清空并覆盖恢复
        imp = self.client.post(
            "/api/v1/backup/import",
            json={"backup": envelope, "passphrase": "BackupSecret99!", "mode": "replace"},
            headers=headers,
        )
        self.assertEqual(imp.status_code, 200, imp.text)
        summary = imp.json()
        self.assertEqual(summary["servers"], 2)
        self.assertEqual(summary["keepalives"], 1)
        self.assertEqual(summary["dns_records"], 1)

        # 验证恢复后凭据明文可解、保活窗口保留、DNS AAAA 绑定指向新映射的 server_id
        restored = {s["label"]: s for s in repo.list_servers(decrypt_secret=True)}
        self.assertEqual(restored["香港-A"]["access_key_secret"], "SEC111")
        self.assertTrue(restored["香港-A"]["force_stop"])
        self.assertEqual(restored["香港-B"]["access_key_secret"], "SEC222")
        ka = repo.list_keepalives()
        self.assertEqual(len(ka), 1)
        self.assertEqual(ka[0]["server_id"], restored["香港-A"]["id"])
        self.assertEqual(ka[0]["start_time"], "08:00")
        rec = repo.get_dns_record("v6.example.com")
        self.assertEqual(rec["record_type"], "AAAA")
        self.assertEqual(rec["target_id"], restored["香港-B"]["id"])
        self.assertEqual(repo.get_setting("traffic_warn_pct"), "85")
        self.assertEqual(repo.get_setting("notify_tg_api_base"), "https://tg.example.com")


    def test_48h_duration_rotation_and_anchor_alignment(self) -> None:
        """测试 v2.1.1 灵活时长轮换（48h / 96h 周期）与 24 小时制整点对齐。"""
        import datetime as dt

        s1 = repo.upsert_server(
            {
                "label": "香港-48A",
                "access_key_id": "LTAI5tS1",
                "access_key_secret": "SEC_S1",
                "region_id": "cn-hongkong",
                "instance_id": "i-s1",
            }
        )
        s2 = repo.upsert_server(
            {
                "label": "香港-48B",
                "access_key_id": "LTAI5tS2",
                "access_key_secret": "SEC_S2",
                "region_id": "cn-hongkong",
                "instance_id": "i-s2",
            }
        )
        tz = dt.timezone(dt.timedelta(hours=8))
        now = dt.datetime(2026, 12, 9, 14, 30, tzinfo=tz).timestamp()

        # 24 小时制整点对齐（04:00）
        anchor_ts = api._resolve_anchor_time("04:00", "Asia/Shanghai", now_ts=now)
        expected_anchor = int(dt.datetime(2026, 12, 9, 4, 0, tzinfo=tz).timestamp())
        self.assertEqual(anchor_ts, expected_anchor)

        # 若当前时刻早于 04:00，则回退到前一天 04:00，保证锚点不落未来
        early = dt.datetime(2026, 12, 9, 2, 15, tzinfo=tz).timestamp()
        self.assertEqual(
            api._resolve_anchor_time("04:00", "Asia/Shanghai", now_ts=early),
            int(dt.datetime(2026, 12, 8, 4, 0, tzinfo=tz).timestamp()),
        )

        # 每台 48 小时（完整周期 96 小时 / 4 天）
        gid = repo.upsert_group(
            {
                "name": "48h轮换",
                "enabled": True,
                "cycle": "day",
                "anchor_at": anchor_ts,
                "members": [
                    {"server_id": s1, "hours": 48},
                    {"server_id": s2, "hours": 48},
                ],
            }
        )
        group = repo.get_group(gid) or {}

        # 第 1 天 14:30 -> 机器 A 当班，下次切班精准落在 12-11 04:00（48 小时后）
        picked1 = shift.duty_at(group, now)
        self.assertIsNotNone(picked1)
        self.assertEqual(picked1[0]["server_id"], s1)
        self.assertEqual(
            int(shift.next_switch_at(group, now) or 0),
            int(dt.datetime(2026, 12, 11, 4, 0, tzinfo=tz).timestamp()),
        )

        # 第 3 天 05:00 -> 机器 B 当班，下次切班精准落在 12-13 04:00
        day3 = dt.datetime(2026, 12, 11, 5, 0, tzinfo=tz).timestamp()
        picked2 = shift.duty_at(group, day3)
        self.assertIsNotNone(picked2)
        self.assertEqual(picked2[0]["server_id"], s2)
        self.assertEqual(
            int(shift.next_switch_at(group, day3) or 0),
            int(dt.datetime(2026, 12, 13, 4, 0, tzinfo=tz).timestamp()),
        )

    def test_720h_ceiling_and_keepalive_2400(self) -> None:
        """测试单班时长放宽至 720 小时（30 天）以及保活 24:00 归一化。"""
        s1 = repo.upsert_server(
            {
                "label": "长班A",
                "access_key_id": "LTAI5tL1",
                "access_key_secret": "SEC_L1",
                "region_id": "cn-hongkong",
                "instance_id": "i-l1",
            }
        )
        s2 = repo.upsert_server(
            {
                "label": "长班B",
                "access_key_id": "LTAI5tL2",
                "access_key_secret": "SEC_L2",
                "region_id": "cn-hongkong",
                "instance_id": "i-l2",
            }
        )

        # 720 小时（30 天）合法
        gid = repo.upsert_group(
            {
                "name": "长周期组",
                "enabled": True,
                "cycle": "day",
                "members": [
                    {"server_id": s1, "hours": 720},
                    {"server_id": s2, "hours": 168},
                ],
            }
        )
        self.assertGreater(gid, 0)

        # 超过 720 小时拒绝
        with self.assertRaises(ValueError):
            repo.upsert_group(
                {
                    "id": gid,
                    "name": "超长周期",
                    "enabled": True,
                    "cycle": "day",
                    "members": [
                        {"server_id": s1, "hours": 721},
                        {"server_id": s2, "hours": 24},
                    ],
                }
            )

        # 保活运行时段支持 24:00 归一化为 00:00
        start_t, end_t, _, _ = api._keepalive_window({"start_time": "08:00", "end_time": "24:00"})
        self.assertEqual((start_t, end_t), ("08:00", "00:00"))


if __name__ == "__main__":
    unittest.main(verbosity=2)
