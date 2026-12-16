"""核心增强全量回归与专项验证测试。

覆盖：
1. 核心性能与防烧钱：AcsClient 池、轮内 CDT 流量去重、并发刷新、ForceStop 紧急强停、流量/低余额/预算预警；
2. DDNS 与通知增强：多级公共后缀识别、IPv6(AAAA)、CF 缓存与自动创建、阿里云 DNS(Alidns)、TG 反代地址、Bark 推送；
3. 安全与双预设：HTTPS Secure Cookie、安全响应头、唯一只读保险丝 Token（含旧版兼容）与护盾双模式预设。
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

from app import aliyun, api, billing, db, ddns, dns, fuse, main, notify, repo, settings, shift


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

    # 6) 安全响应头 + HTTPS Secure Cookie + 唯一只读保险丝 Token（含旧版 readonly 兼容）+ 护盾双模式预设
    def test_security_fuse_token_and_guard_preset(self) -> None:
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

        proxy_res = self.client.post(
            "/api/v1/auth/login",
            json={"username": "admin", "password": "StrongPassword123!"},
            headers={"X-Forwarded-Proto": "https"},
        )
        self.assertEqual(proxy_res.status_code, 200)
        self.assertTrue(any("Secure" in c for c in proxy_res.headers.get_list("set-cookie")))

        csrf = https_client.cookies.get("cdt_mgmt_csrf", "")
        headers = {"X-CDT-CSRF": csrf}

        # 自动签发唯一只读保险丝 Token，且数据库内为加密密文
        r_tok = https_client.get("/api/v1/fuse/token")
        self.assertEqual(r_tok.status_code, 200, r_tok.text)
        ro_token = r_tok.json()["token"]
        self.assertTrue(ro_token.startswith("cdt_fuse_"))
        raw_row = db.query_one("SELECT value FROM settings WHERE key='fuse_token'")
        self.assertIsNotNone(raw_row)
        self.assertNotEqual(raw_row["value"], ro_token)

        raw_client = TestClient(self.app)
        # 无认证访问 /api/v1/overview 被 401 拒绝
        self.assertEqual(raw_client.get("/api/v1/overview").status_code, 401)
        # 唯一只读 Token 允许 GET，禁止任何 POST 写操作及读取 /api/v1/fuse/token
        self.assertEqual(
            raw_client.get("/api/v1/overview", headers={"Authorization": f"Bearer {ro_token}"}).status_code,
            200,
        )
        self.assertEqual(
            raw_client.post(
                "/api/v1/dns/records",
                json={"record": "ro.example.com"},
                headers={"Authorization": f"Bearer {ro_token}"},
            ).status_code,
            403,
        )
        self.assertEqual(
            raw_client.get("/api/v1/fuse/token", headers={"Authorization": f"Bearer {ro_token}"}).status_code,
            403,
        )

        # 旧版遗留 readonly api_tokens 仍可平滑通过验证，而旧版 admin token 不再放行写权限
        legacy_ro = repo.create_api_token("legacy-ecs", "readonly")["token"]
        legacy_adm = repo.create_api_token("legacy-adm", "admin")["token"]
        self.assertTrue(repo.verify_fuse_token(legacy_ro))
        self.assertFalse(repo.verify_fuse_token(legacy_adm))

        # 护盾双模式预设读写与校验
        r_preset = https_client.post(
            "/api/v1/settings",
            json={"guard_preset": "max", "traffic_threshold_pct": 96},
            headers=headers,
        )
        self.assertEqual(r_preset.status_code, 200, r_preset.text)
        got_s = https_client.get("/api/v1/settings").json()
        self.assertEqual(got_s["guard_preset"], "max")
        self.assertEqual(got_s["traffic_threshold_pct"], "96")
        self.assertNotIn("email", got_s)
        self.assertNotIn("update_github_proxy", got_s)
        # 非法 preset 被拒绝
        bad_preset = https_client.post(
            "/api/v1/settings",
            json={"guard_preset": "turbo"},
            headers=headers,
        )
        self.assertEqual(bad_preset.status_code, 400)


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

    # 10) Bark（iOS）推送渠道：URL 解析、智能分级、脱敏、设置加密保存与测试接口
    def test_bark_notify_masking_and_api(self) -> None:
        # 1) URL / Key 多种填法自动解析
        self.assertEqual(
            notify.parse_bark_target("https://api.day.app", "PlainKey999"),
            ("https://api.day.app", "PlainKey999"),
        )
        self.assertEqual(
            notify.parse_bark_target("", "https://bark.example.com/FullUrlSecretKey/"),
            ("https://bark.example.com", "FullUrlSecretKey"),
        )
        self.assertEqual(
            notify.parse_bark_target("https://bark.example.com/EmbeddedKey", ""),
            ("https://bark.example.com", "EmbeddedKey"),
        )

        # 2) _send_bark 载荷与 auto 智能分级（紧急告警升级 timeSensitive，普通换班保持 active）
        posted: list[tuple[str, dict]] = []

        def fake_post(url: str, json: dict | None = None, **_kwargs):
            posted.append((url, json or {}))
            resp = mock.Mock()
            resp.status_code = 200
            resp.json.return_value = {"code": 200, "message": "success"}
            resp.text = '{"code":200}'
            return resp

        cfg = {
            "notify_bark_enabled": "1",
            "notify_bark_server": "https://bark.example.com",
            "notify_bark_key": "SuperSecretBarkKey",
            "notify_bark_group": "CDT-Test",
            "notify_bark_sound": "alarm",
            "notify_bark_level": "auto",
            "notify_bark_icon": "https://example.com/icon.png",
        }
        with mock.patch("app.notify.requests.post", side_effect=fake_post):
            notify.send(
                cfg,
                "bark",
                notify.Message(kind="breaker", title="全局熔断", html="<b>超限</b>", text="触发熔断"),
            )
            notify.send(
                cfg,
                "bark",
                notify.Message(kind="shift", title="换班完成", html="ok", text="已切换到节点 B"),
            )

        self.assertEqual(len(posted), 2)
        self.assertEqual(posted[0][0], "https://bark.example.com/push")
        self.assertEqual(posted[0][1]["device_key"], "SuperSecretBarkKey")
        self.assertEqual(posted[0][1]["group"], "CDT-Test")
        self.assertEqual(posted[0][1]["sound"], "alarm")
        self.assertEqual(posted[0][1]["icon"], "https://example.com/icon.png")
        self.assertEqual(posted[0][1]["level"], "timeSensitive")
        self.assertEqual(posted[1][1]["level"], "active")

        # 3) 报错脱敏：隐藏 Device Key（含粘贴完整 URL 场景）
        masked = notify.safe_error(
            RuntimeError("connect https://bark.example.com/SuperSecretBarkKey/push failed"),
            cfg,
        )
        self.assertNotIn("SuperSecretBarkKey", masked)
        self.assertIn("***", masked)

        # 4) Web API 保存（粘贴完整 URL 自动拆分并加密存库）+ 发送测试
        headers = self._setup_admin()
        r_save = self.client.post(
            "/api/v1/settings",
            json={
                "bark": {
                    "enabled": True,
                    "server": "",
                    "key": "https://selfhost.bark.io/ApiBarkSecret777/",
                    "group": "Ops",
                    "sound": "bell",
                    "level": "auto",
                    "icon": "",
                }
            },
            headers=headers,
        )
        self.assertEqual(r_save.status_code, 200, r_save.text)
        # 校验数据库中存的是密文而非明文
        raw_row = db.query_one("SELECT value FROM settings WHERE key='notify_bark_key'")
        self.assertIsNotNone(raw_row)
        self.assertNotEqual(raw_row["value"], "ApiBarkSecret777")
        self.assertNotIn("ApiBarkSecret777", raw_row["value"])

        # GET /api/v1/settings 返回脱敏配置且服务端地址已自动拆分
        r_get = self.client.get("/api/v1/settings")
        self.assertEqual(r_get.status_code, 200)
        bark_info = r_get.json()["bark"]
        self.assertTrue(bark_info["enabled"])
        self.assertTrue(bark_info["key_configured"])
        self.assertEqual(bark_info["server"], "https://selfhost.bark.io")
        self.assertEqual(bark_info["level"], "auto")

        # POST /api/v1/settings/test/bark（不重新填 key 自动复用已存密文）
        posted.clear()
        with mock.patch("app.notify.requests.post", side_effect=fake_post):
            r_test = self.client.post(
                "/api/v1/settings/test/bark",
                json={"bark": {"enabled": True, "server": "https://selfhost.bark.io", "group": "Ops"}},
                headers=headers,
            )
        self.assertEqual(r_test.status_code, 200, r_test.text)
        self.assertTrue(r_test.json()["ok"], r_test.text)
        self.assertEqual(posted[0][0], "https://selfhost.bark.io/push")
        self.assertEqual(posted[0][1]["device_key"], "ApiBarkSecret777")

    # 11) 并发多渠道通知 + 24 小时真实流量走势聚合 + GZip 响应压缩
    def test_concurrent_notify_traffic_trend_and_gzip(self) -> None:
        # 1) 多渠道并发派发：单个失败不阻断其余渠道
        cfg = {
            "notify_tg_enabled": "1",
            "notify_tg_token": "123456:TG_TOK",
            "notify_tg_chat_id": "999",
            "notify_bark_enabled": "1",
            "notify_bark_server": "https://api.day.app",
            "notify_bark_key": "BARK_KEY_CONC",
            "notify_wh_enabled": "1",
            "notify_wh_url": "https://hook.example.com/notify",
            "notify_wh_method": "POST",
        }
        msg = notify.Message(kind="shift", title="并发测试", html="ok", text="ok")
        with (
            mock.patch("app.notify._send_telegram", return_value=None),
            mock.patch("app.notify._send_bark", return_value=None),
            mock.patch("app.notify._send_webhook", side_effect=RuntimeError("timeout")),
        ):
            res = notify.send_all(cfg, msg)
        self.assertEqual(res.get("telegram"), "ok")
        self.assertEqual(res.get("bark"), "ok")
        self.assertIn("failed", res.get("webhook", ""))

        # 2) traffic_trend：同 AK 同国际池去重，不同 AK 累加，准确算出 delta 与速率
        headers = self._setup_admin()
        s1 = repo.upsert_server(
            {
                "label": "香港-1",
                "access_key_id": "AK_POOL_1",
                "access_key_secret": "SK_1",
                "region_id": "cn-hongkong",
                "instance_id": "i-tr1",
                "quota_gb": 200,
                "threshold_gb": 180,
            }
        )
        s2 = repo.upsert_server(
            {
                "label": "新加坡-同AK",
                "access_key_id": "AK_POOL_1",
                "access_key_secret": "SK_1",
                "region_id": "ap-southeast-1",
                "instance_id": "i-tr2",
                "quota_gb": 200,
                "threshold_gb": 180,
            }
        )
        s3 = repo.upsert_server(
            {
                "label": "东京-独立AK",
                "access_key_id": "AK_POOL_2",
                "access_key_secret": "SK_2",
                "region_id": "ap-northeast-1",
                "instance_id": "i-tr3",
                "quota_gb": 200,
                "threshold_gb": 180,
            }
        )

        now_ts = 1_765_200_000
        # 10 小时内：AK_POOL_1 从 20 GB 涨到 40 GB（两台同池不应翻倍成 80 GB）；AK_POOL_2 从 10 GB 涨到 20 GB
        db.execute(
            "INSERT INTO traffic_samples (server_id, ts, used) VALUES (?, ?, ?)",
            (s1, now_ts - 10 * 3600, 20.0),
        )
        db.execute(
            "INSERT INTO traffic_samples (server_id, ts, used) VALUES (?, ?, ?)",
            (s2, now_ts - 10 * 3600, 20.0),
        )
        db.execute(
            "INSERT INTO traffic_samples (server_id, ts, used) VALUES (?, ?, ?)",
            (s3, now_ts - 10 * 3600, 10.0),
        )
        db.execute(
            "INSERT INTO traffic_samples (server_id, ts, used) VALUES (?, ?, ?)",
            (s1, now_ts - 120, 40.0),
        )
        db.execute(
            "INSERT INTO traffic_samples (server_id, ts, used) VALUES (?, ?, ?)",
            (s2, now_ts - 120, 40.0),
        )
        db.execute(
            "INSERT INTO traffic_samples (server_id, ts, used) VALUES (?, ?, ?)",
            (s3, now_ts - 120, 20.0),
        )

        trend = repo.traffic_trend(repo.list_servers(), hours=24, points=12, now_ts=now_ts)
        self.assertEqual(len(trend["points"]), 12)
        # 两个独立池总额 400 GB，起始 30 GB -> 结束 60 GB，增量 30 GB（10h => 3.0 GB/h），阈值 90%
        self.assertAlmostEqual(trend["points"][0]["used_gb"], 30.0, places=1)
        self.assertAlmostEqual(trend["points"][-1]["used_gb"], 60.0, places=1)
        self.assertAlmostEqual(trend["delta_gb"], 30.0, places=1)
        self.assertAlmostEqual(trend["burn_rate_gbh"], 3.0, places=1)
        self.assertAlmostEqual(trend["threshold_pct"], 90.0, places=1)

        # 3) /api/v1/overview 包含 traffic_trend 与 bark 状态，且大响应体自动 GZip 压缩
        r_ov = self.client.get("/api/v1/overview", headers={"Accept-Encoding": "gzip"})
        self.assertEqual(r_ov.status_code, 200)
        self.assertEqual(r_ov.headers.get("content-encoding"), "gzip")
        ov_data = r_ov.json()
        self.assertIn("traffic_trend", ov_data)
        self.assertIn("bark", ov_data["notifications"])

    # 13) 实例级 7 天 / 24 小时历史流量曲线、跨月归零兼容与 ETA 预测
    def test_server_traffic_history_7d_eta_and_month_reset(self) -> None:
        import datetime as dt

        self._setup_admin()
        sid = repo.upsert_server(
            {
                "label": "香港-历史曲线",
                "access_key_id": "AK_HIST_1",
                "access_key_secret": "SK_HIST_1",
                "region_id": "cn-hongkong",
                "instance_id": "i-hist1",
                "quota_gb": 200,
                "threshold_gb": 180,
            }
        )
        repo.update_server_runtime(sid, traffic=100.0, status="Running")

        now_ts = int(dt.datetime.now(dt.timezone.utc).timestamp())
        samples = [
            (now_ts - 120 * 3600, 150.0, "Running"),
            (now_ts - 96 * 3600, 170.0, "Running"),   # +20 GB
            (now_ts - 72 * 3600, 10.0, "Running"),    # 跨月清零，新月已用 +10 GB
            (now_ts - 48 * 3600, 40.0, "Running"),    # +30 GB
            (now_ts - 24 * 3600, 76.0, "Running"),    # +36 GB
            (now_ts - 12 * 3600, 88.0, "Running"),    # +12 GB
            (now_ts - 60, 100.0, "Running"),          # +12 GB（近 24h 共 +24 GB => ~1.0 GB/h）
        ]
        for ts_v, used_v, st_v in samples:
            db.execute(
                "INSERT INTO traffic_samples (server_id, ts, used, status) VALUES (?, ?, ?, ?)",
                (sid, ts_v, used_v, st_v),
            )

        r7 = self.client.get(f"/api/v1/servers/{sid}/samples?hours=168")
        self.assertEqual(r7.status_code, 200, r7.text)
        s7 = r7.json()["summary"]
        self.assertEqual(len(s7["points"]), 42)
        self.assertEqual(len(s7["daily"]), 7)
        self.assertAlmostEqual(s7["delta_gb"], 120.0, places=1)
        self.assertAlmostEqual(s7["burn_rate_gbh"], 1.0, places=1)
        self.assertAlmostEqual(s7["remaining_gb"], 80.0, places=1)
        self.assertIsNotNone(s7["eta_hours"])
        self.assertAlmostEqual(s7["eta_hours"], 80.0, delta=2.0)
        self.assertEqual(s7["eta_state"], "ok")

        r24 = self.client.get(f"/api/v1/servers/{sid}/samples?hours=24")
        self.assertEqual(r24.status_code, 200)
        s24 = r24.json()["summary"]
        self.assertEqual(len(s24["points"]), 24)
        self.assertGreaterEqual(s24["delta_gb"], 23.5)
        self.assertLessEqual(s24["delta_gb"], 24.5)
        self.assertEqual(s24["breakdown"]["mode"], "hourly")
        self.assertEqual(len(s24["breakdown"]["items"]), 12)

    # 14) 90 天采样保留、5 档周期（month/30d/90d）、轮班双口径速率与过月预测
    def test_90d_retention_shift_dual_rate_and_month_verdict(self) -> None:
        import datetime as dt

        self._setup_admin()
        sid = repo.upsert_server(
            {
                "label": "香港-24h轮班分析",
                "access_key_id": "AK_ROT_1",
                "access_key_secret": "SK_ROT_1",
                "region_id": "cn-hongkong",
                "instance_id": "i-rot1",
                "quota_gb": 200,
                "threshold_gb": 180,
            }
        )
        # 模拟 4 天（96h）内 24h 开/停交替轮班：共在线 48h（占比 50%），消耗 48 GB
        # 自然日均 = 12 GB/天 (0.5 GB/h)；在线实速 = 1.0 GB/在线h (24 GB/在线天)
        repo.update_server_runtime(sid, traffic=88.0, status="Stopped")
        now_ts = int(dt.datetime.now(dt.timezone.utc).timestamp())
        shift_samples = [
            (now_ts - 95 * 86400, 120.0, "Running"),   # 95 天前：应被 90 天清理删掉
            (now_ts - 60 * 86400, 140.0, "Running"),   # 60 天前：应保留（近 3 个月）
            (now_ts - 96 * 3600, 40.0, "Running"),
            (now_ts - 72 * 3600, 64.0, "Stopped"),     # 在线 24h，+24 GB
            (now_ts - 48 * 3600, 64.0, "Running"),     # 停机 24h，+0 GB
            (now_ts - 24 * 3600, 88.0, "Stopped"),     # 在线 24h，+24 GB
            (now_ts - 60, 88.0, "Stopped"),            # 停机 24h，+0 GB
        ]
        for ts_v, used_v, st_v in shift_samples:
            db.execute(
                "INSERT INTO traffic_samples (server_id, ts, used, status) VALUES (?, ?, ?, ?)",
                (sid, ts_v, used_v, st_v),
            )

        # 验证 90 天保留清理：删掉 95 天前样本，保留 60 天前样本
        repo.prune_events(14, sample_days=90)
        rem_rows = db.query("SELECT ts FROM traffic_samples WHERE server_id=? ORDER BY ts", (sid,))
        self.assertEqual(len(rem_rows), 6)

        # 验证 7d 窗口的双口径速率（自然速率 ~0.5 GB/h，在线实速 ~1.0 GB/h，在线占比 ~50%）
        r7 = self.client.get(f"/api/v1/servers/{sid}/samples?range=7d")
        self.assertEqual(r7.status_code, 200, r7.text)
        s7 = r7.json()["summary"]
        self.assertEqual(s7["range"], "7d")
        self.assertAlmostEqual(s7["duty_ratio_pct"], 50.0, delta=3.0)
        self.assertAlmostEqual(s7["burn_rate_gbh"], 0.5, delta=0.05)
        self.assertAlmostEqual(s7["active_rate_gbh"], 1.0, delta=0.1)
        self.assertIn(s7["verdict"], ("safe", "tight", "will_exceed", "reached"))

        # 验证 month 与 90d 窗口（90d 下表返回近 3 个自然月对比）
        rm = self.client.get(f"/api/v1/servers/{sid}/samples?range=month")
        self.assertEqual(rm.status_code, 200)
        self.assertEqual(rm.json()["summary"]["range"], "month")
        self.assertIn("month_elapsed_pct", rm.json()["summary"])
        self.assertIn("projected_month_end_gb", rm.json()["summary"])

        r90 = self.client.get(f"/api/v1/servers/{sid}/samples?range=90d")
        self.assertEqual(r90.status_code, 200)
        s90 = r90.json()["summary"]
        self.assertEqual(s90["breakdown"]["mode"], "monthly")
        self.assertEqual(len(s90["breakdown"]["items"]), 3)

    # 15) 同秒并发采样排序/合并、微小倒挂防误判跨月清零、真正跨月清零兼容
    def test_traffic_sample_same_second_dedup_and_reset_guard(self) -> None:
        import datetime as dt

        self._setup_admin()
        tz = dt.timezone(dt.timedelta(hours=8))

        def _make_srv(label: str, idx: int, used_gb: float) -> dict:
            sid = repo.upsert_server(
                {
                    "label": label,
                    "access_key_id": f"AK_SMP_{idx}",
                    "access_key_secret": f"SK_SMP_{idx}",
                    "region_id": "cn-hongkong",
                    "instance_id": f"i-smp-{idx}",
                    "quota_gb": 200,
                    "threshold_gb": 180,
                }
            )
            repo.update_server_runtime(sid, traffic=used_gb, status="Running")
            srv = repo.get_server(sid)
            assert srv is not None
            return srv

        # 1) 存量库里同秒两条旧读数 + 新读数，在 idx_samples_server_ts(ts DESC) 下也不误判跨月清零
        srv1 = _make_srv("同秒双行复现", 1, 78.33)
        sid1 = int(srv1["id"])
        now_dec16 = int(dt.datetime(2026, 12, 16, 12, 0, 0, tzinfo=tz).timestamp())
        t_tie = int(dt.datetime(2026, 12, 16, 10, 45, 1, tzinfo=tz).timestamp())
        for ts_v, used_v in (
            (now_dec16 - 18 * 3600, 78.3100),
            (t_tie, 78.3244),
            (t_tie, 78.3282),
            (now_dec16 - 60, 78.3300),
        ):
            db.execute(
                "INSERT INTO traffic_samples (server_id, ts, used, status) VALUES (?, ?, ?, ?)",
                (sid1, ts_v, used_v, "Running"),
            )

        h24 = repo.server_traffic_history(srv1, tz_offset_seconds=8 * 3600, now_ts=now_dec16, range_key="24h")
        hm = repo.server_traffic_history(srv1, tz_offset_seconds=8 * 3600, now_ts=now_dec16, range_key="month")
        self.assertLess(h24["delta_gb"], 0.1)
        self.assertAlmostEqual(h24["delta_gb"], 0.02, places=2)
        self.assertLess(hm["delta_gb"], 0.1)
        self.assertLess(hm["projected_month_end_gb"], 100.0)
        self.assertAlmostEqual(hm["daily"][-1]["delta_gb"], 0.02, places=2)

        # 2) 同月乱序微小回退（78.3282 -> 78.3244 -> 78.3300）保持单调且不误加整包流量
        srv2 = _make_srv("同月微小倒挂", 2, 78.33)
        sid2 = int(srv2["id"])
        t_base = int(dt.datetime(2026, 12, 16, 10, 45, 1, tzinfo=tz).timestamp())
        for ts_v, used_v in (
            (t_base - 3600, 78.3100),
            (t_base, 78.3282),
            (t_base + 1, 78.3244),
            (now_dec16 - 60, 78.3300),
        ):
            db.execute(
                "INSERT INTO traffic_samples (server_id, ts, used, status) VALUES (?, ?, ?, ?)",
                (sid2, ts_v, used_v, "Running"),
            )
        hm2 = repo.server_traffic_history(srv2, tz_offset_seconds=8 * 3600, now_ts=now_dec16, range_key="month")
        self.assertAlmostEqual(hm2["delta_gb"], 0.02, places=2)
        self.assertAlmostEqual(hm2["daily"][-1]["delta_gb"], 0.02, places=2)
        pts2 = [p["used_gb"] for p in hm2["points"]]
        self.assertEqual(pts2, sorted(pts2))

        # 3a) 跨月零点附近微小倒挂（78.3282 -> 78.3244）后接延迟真清零（0.05 -> 2.05）
        srv3 = _make_srv("跨月零点延迟清零", 3, 2.05)
        sid3 = int(srv3["id"])
        now_dec1 = int(dt.datetime(2026, 12, 1, 12, 5, 0, tzinfo=tz).timestamp())
        for ts_v, used_v in (
            (int(dt.datetime(2026, 11, 30, 23, 55, 0, tzinfo=tz).timestamp()), 78.3282),
            (int(dt.datetime(2026, 12, 1, 0, 0, 5, tzinfo=tz).timestamp()), 78.3244),
            (int(dt.datetime(2026, 12, 1, 0, 15, 0, tzinfo=tz).timestamp()), 0.05),
            (int(dt.datetime(2026, 12, 1, 12, 0, 0, tzinfo=tz).timestamp()), 2.05),
        ):
            db.execute(
                "INSERT INTO traffic_samples (server_id, ts, used, status) VALUES (?, ?, ?, ?)",
                (sid3, ts_v, used_v, "Running"),
            )
        hm3 = repo.server_traffic_history(srv3, tz_offset_seconds=8 * 3600, now_ts=now_dec1, range_key="month")
        h7_3 = repo.server_traffic_history(srv3, tz_offset_seconds=8 * 3600, now_ts=now_dec1, range_key="7d")
        self.assertAlmostEqual(hm3["delta_gb"], 2.05, places=2)
        self.assertAlmostEqual(hm3["daily"][-1]["delta_gb"], 2.05, places=2)
        self.assertAlmostEqual(h7_3["delta_gb"], 2.05, places=2)
        self.assertAlmostEqual(h7_3["daily"][-1]["delta_gb"], 2.05, places=2)

        # 3b) 低用量跨月清零（0.60 -> 0.05 -> 0.55）仍能正确识别
        srv4 = _make_srv("低用量跨月清零", 4, 0.55)
        sid4 = int(srv4["id"])
        for ts_v, used_v in (
            (int(dt.datetime(2026, 11, 30, 23, 55, 0, tzinfo=tz).timestamp()), 0.60),
            (int(dt.datetime(2026, 12, 1, 0, 5, 0, tzinfo=tz).timestamp()), 0.05),
            (int(dt.datetime(2026, 12, 1, 12, 0, 0, tzinfo=tz).timestamp()), 0.55),
        ):
            db.execute(
                "INSERT INTO traffic_samples (server_id, ts, used, status) VALUES (?, ?, ?, ?)",
                (sid4, ts_v, used_v, "Running"),
            )
        hm4 = repo.server_traffic_history(srv4, tz_offset_seconds=8 * 3600, now_ts=now_dec1, range_key="month")
        h7_4 = repo.server_traffic_history(srv4, tz_offset_seconds=8 * 3600, now_ts=now_dec1, range_key="7d")
        self.assertAlmostEqual(hm4["delta_gb"], 0.55, places=2)
        self.assertAlmostEqual(hm4["daily"][-1]["delta_gb"], 0.55, places=2)
        self.assertAlmostEqual(h7_4["delta_gb"], 0.55, places=2)

        # 4) 写入侧 add_sample：同秒并发合并、t+1 微小倒挂钳平、手工对齐降 est_used、跨月真清零放行
        srv5 = _make_srv("写入防抖与去重", 5, 78.33)
        sid5 = int(srv5["id"])
        t_write = 1_797_389_101
        repo.add_sample(sid5, 78.3282, "Running", est_used=79.5, now_ts=t_write)
        repo.add_sample(sid5, 78.3244, "Running", est_used=None, now_ts=t_write)
        rows5 = db.query("SELECT ts, used, est_used FROM traffic_samples WHERE server_id=? ORDER BY ts ASC, id ASC", (sid5,))
        self.assertEqual(len(rows5), 1)
        self.assertAlmostEqual(float(rows5[0]["used"]), 78.3282, places=4)
        self.assertAlmostEqual(float(rows5[0]["est_used"]), 79.5, places=3)

        # 手工对齐时显式下调 est_used 到官方读数仍保留
        repo.add_sample(sid5, 78.3282, "Running", est_used=78.3282, now_ts=t_write)
        rows5 = db.query("SELECT ts, used, est_used FROM traffic_samples WHERE server_id=? ORDER BY ts ASC, id ASC", (sid5,))
        self.assertEqual(len(rows5), 1)
        self.assertAlmostEqual(float(rows5[0]["est_used"]), 78.328, places=3)

        # t+1 微小回退（无探针大幅跃迁）被节流跳过
        repo.add_sample(sid5, 78.3244, "Running", est_used=None, now_ts=t_write + 1)
        self.assertEqual(
            len(db.query("SELECT id FROM traffic_samples WHERE server_id=?", (sid5,))),
            1,
        )

        # t+1 探针大幅增长伴随官方旧值：记录新点但 used 钳平在高水位不倒挂
        repo.add_sample(sid5, 78.3244, "Running", est_used=80.1, now_ts=t_write + 1)
        rows5 = db.query("SELECT ts, used, est_used FROM traffic_samples WHERE server_id=? ORDER BY ts ASC, id ASC", (sid5,))
        self.assertEqual(len(rows5), 2)
        self.assertAlmostEqual(float(rows5[1]["used"]), 78.3282, places=4)
        self.assertAlmostEqual(float(rows5[1]["est_used"]), 80.1, places=3)

        # 真正跨月清零（78.3282 -> 0.05）不被误钳，正常写库
        repo.add_sample(sid5, 0.05, "Running", est_used=None, now_ts=t_write + 10)
        rows5 = db.query("SELECT ts, used FROM traffic_samples WHERE server_id=? ORDER BY ts ASC, id ASC", (sid5,))
        self.assertEqual(len(rows5), 3)
        self.assertAlmostEqual(float(rows5[2]["used"]), 0.05, places=4)

    # 16) 架构性能优化与状态机健壮性专项回归
    def test_architecture_perf_indexes_caches_and_state_machines(self) -> None:
        import datetime as dt
        from app import balance, guard, readiness, security

        hdrs = self._setup_admin()

        # 1) 热路径索引 idx_samples_ts 与 idx_events_running 已建立
        idx_names = {
            str(r["name"])
            for r in db.query("SELECT name FROM sqlite_master WHERE type='index'")
        }
        self.assertIn("idx_samples_ts", idx_names)
        self.assertIn("idx_events_running", idx_names)

        # 2) clear_flags_like 前缀范围查询不把 _ / % 当通配符，也不误删邻居键
        repo.set_flag("dns_fail:a_b.com:1")
        repo.set_flag("dns_fail:a_b.com:2")
        repo.set_flag("dns_fail:axb.com:1")
        repo.set_flag("dns_fail:a%b.com:1")
        repo.clear_flags_like("dns_fail:a_b.com:")
        self.assertFalse(repo.get_flag("dns_fail:a_b.com:1"))
        self.assertFalse(repo.get_flag("dns_fail:a_b.com:2"))
        self.assertTrue(repo.get_flag("dns_fail:axb.com:1"))
        self.assertTrue(repo.get_flag("dns_fail:a%b.com:1"))

        # 3) get_settings / _server_row 掩码缓存对原库变更与密钥重置保持一致
        repo.set_settings({"timezone": "Asia/Shanghai"})
        self.assertEqual(repo.get_settings()["timezone"], "Asia/Shanghai")
        db.execute("UPDATE settings SET value='UTC' WHERE key='timezone'")
        self.assertEqual(repo.get_settings()["timezone"], "UTC")

        sid1 = repo.upsert_server(
            {
                "label": "缓存与错误测试1",
                "access_key_id": "AK_ARCH_1",
                "access_key_secret": "SECRET_ARCH_VALUE_1",
                "region_id": "cn-hongkong",
                "instance_id": "i-arch-1",
                "quota_gb": 200,
                "threshold_gb": 180,
            }
        )
        sid2 = repo.upsert_server(
            {
                "label": "均衡测试2",
                "access_key_id": "AK_ARCH_2",
                "access_key_secret": "SECRET_ARCH_VALUE_2",
                "region_id": "cn-hongkong",
                "instance_id": "i-arch-2",
                "quota_gb": 200,
                "threshold_gb": 180,
            }
        )
        sid3 = repo.upsert_server(
            {
                "label": "均衡测试3",
                "access_key_id": "AK_ARCH_3",
                "access_key_secret": "SECRET_ARCH_VALUE_3",
                "region_id": "cn-hongkong",
                "instance_id": "i-arch-3",
                "quota_gb": 200,
                "threshold_gb": 180,
            }
        )
        masked_before = repo.get_server(sid1)["access_key_masked"]
        self.assertIn("****", masked_before)
        security._MASTER_KEY = None  # noqa: SLF001
        self.assertEqual(repo.get_server(sid1)["access_key_masked"], masked_before)

        # 4) AliyunError 返回 502（aliyun_error），不再吞成 500
        with mock.patch.object(
            aliyun, "get_traffic_gb", side_effect=aliyun.AliyunError("实例不存在", kind="other")
        ):
            r_err = self.client.post(f"/api/v1/servers/{sid1}/refresh", headers=hdrs)
        self.assertEqual(r_err.status_code, 502, r_err.text)
        err_body = r_err.json()
        self.assertEqual(err_body["error"]["code"], "aliyun_error")
        self.assertIn("实例不存在", err_body["error"]["message"])

        # 5) /samples?range=month 省略无用 items；不传 range 时仍保留 items
        now_ts = int(dt.datetime.now(dt.timezone.utc).timestamp())
        repo.update_server_runtime(sid1, traffic=25.0, status="Running")
        db.execute(
            "INSERT INTO traffic_samples (server_id, ts, used, status) VALUES (?, ?, ?, ?)",
            (sid1, now_ts - 3600, 20.0, "Running"),
        )
        db.execute(
            "INSERT INTO traffic_samples (server_id, ts, used, status) VALUES (?, ?, ?, ?)",
            (sid1, now_ts - 60, 25.0, "Running"),
        )
        r_month = self.client.get(f"/api/v1/servers/{sid1}/samples?range=month")
        self.assertEqual(r_month.status_code, 200, r_month.text)
        self.assertEqual(r_month.json()["items"], [])
        self.assertIsNotNone(r_month.json()["summary"])

        r_raw = self.client.get(f"/api/v1/servers/{sid1}/samples?hours=24")
        self.assertEqual(r_raw.status_code, 200, r_raw.text)
        self.assertEqual(len(r_raw.json()["items"]), 2)

        # 6) delete_server 拒绝仍在 balance_members 中的实例
        bid = repo.upsert_balance_group(
            {
                "name": "均衡删除护栏",
                "enabled": True,
                "failover_enabled": True,
                "interval_minutes": 60,
                "diff_gb": 10,
                "health_check": {"type": "tcp", "port": 443, "consecutive": 1},
                "members": [
                    {"server_id": sid1, "off_action": "stop", "enabled": True},
                    {"server_id": sid2, "off_action": "stop", "enabled": True},
                    {"server_id": sid3, "off_action": "stop", "enabled": True},
                ],
            }
        )
        with self.assertRaises(ValueError):
            repo.delete_server(sid2)

        # 7) 均衡组就绪探活超时：停掉并隔离失败候选，自动故障转移到下一候选；若无人可接则推后 next_eval_at
        repo.update_server_runtime(sid1, traffic=50.0, status="Running", public_ip="1.1.1.1")
        repo.update_server_runtime(sid2, traffic=10.0, status="Running", public_ip="2.2.2.2")
        repo.update_server_runtime(sid3, traffic=20.0, status="Stopped")
        tz = dt.timezone(dt.timedelta(hours=8))
        cycle = dt.datetime.fromtimestamp(now_ts, tz=tz).strftime("%Y-%m")
        repo.upsert_balance_state(
            bid,
            phase="starting",
            duty_server_id=sid2,
            prev_duty_id=sid1,
            cycle_key=cycle,
            last_switch_at=now_ts - 120,
            next_eval_at=now_ts - 10,
            note="traffic",
        )
        bgroup = repo.get_balance_group(bid)
        assert bgroup is not None
        with (
            mock.patch.object(guard, "_refresh", return_value=None),
            mock.patch.object(guard, "stop_server_by_pref", return_value="StopCharging") as mock_bstop,
            mock.patch.object(aliyun, "start_instance") as mock_bstart,
            mock.patch.object(
                readiness,
                "probe_once",
                return_value=readiness.ProbeResult(ok=False, latency_ms=0.0, detail="timeout"),
            ),
        ):
            res_bal = balance._reconcile(bgroup, repo.get_settings(), float(now_ts), fast=True)  # noqa: SLF001
        self.assertEqual(res_bal["state"], "starting")
        mock_bstop.assert_called_once()
        mock_bstart.assert_called_once()
        bstate = repo.get_balance_state(bid) or {}
        self.assertEqual(int(bstate["duty_server_id"]), sid3)
        self.assertGreaterEqual(repo.flag_age(f"bal_quarantine:{bid}:{sid2}"), 0.0)

        # 若第 3 台也探活超时且原当班已超阈值（无更多候选）：推后 next_eval_at 避免 2.5 分钟死循环
        repo.update_server_runtime(sid1, traffic=190.0, status="Running", public_ip="1.1.1.1")
        repo.update_server_runtime(sid3, traffic=20.0, status="Running", public_ip="3.3.3.3")
        repo.upsert_balance_state(bid, last_switch_at=now_ts - 120)
        bgroup = repo.get_balance_group(bid)
        assert bgroup is not None
        with (
            mock.patch.object(guard, "_refresh", return_value=None),
            mock.patch.object(guard, "stop_server_by_pref", return_value="StopCharging"),
            mock.patch.object(
                readiness,
                "probe_once",
                return_value=readiness.ProbeResult(ok=False, latency_ms=0.0, detail="timeout"),
            ),
        ):
            res_abort = balance._reconcile(bgroup, repo.get_settings(), float(now_ts), fast=True)  # noqa: SLF001
        self.assertEqual(res_abort["state"], "idle")
        bstate_after = repo.get_balance_state(bid) or {}
        self.assertGreater(int(bstate_after["next_eval_at"]), now_ts)
        repo.delete_balance_group(bid)

        # 8) 无损换班回滚后保留 PHASE_ROLLED_BACK 与 keep_failed_running，不被稳态巡检覆盖
        repo.update_server_runtime(sid1, traffic=5.0, status="Running", public_ip="1.1.1.1")
        repo.update_server_runtime(sid2, traffic=5.0, status="Running", public_ip="2.2.2.2")
        gid = repo.upsert_group(
            {
                "name": "回滚保护测试",
                "enabled": True,
                "failover_enabled": True,
                "pipeline_mode": "zero_downtime",
                "members": [
                    {"server_id": sid1, "hours": 12, "enabled": True},
                    {"server_id": sid2, "hours": 12, "enabled": True},
                ],
            }
        )
        sgroup = repo.get_group(gid)
        assert sgroup is not None
        slot_key = str(shift.actual_duty(sgroup, float(now_ts))[1])
        repo.upsert_run(
            gid,
            slot_key,
            phase=shift.PHASE_ROLLED_BACK,
            duty_server_id=sid1,
            prev_duty_id=sid2,
            note="canary_fail",
        )
        repo.set_flag(f"shift_keep_running:{gid}:{slot_key}:{sid2}")
        sgroup = repo.get_group(gid)
        assert sgroup is not None
        with (
            mock.patch.object(shift, "parallel_refresh", return_value={}),
            mock.patch.object(shift, "stop_server_by_pref") as mock_sstop,
        ):
            shift.engine.reconcile_group(
                sgroup,
                repo.get_settings(),
                dt.datetime.fromtimestamp(now_ts, tz=tz),
                float(now_ts),
            )
        mock_sstop.assert_not_called()
        run_after = repo.get_run(gid, slot_key) or {}
        self.assertEqual(run_after["phase"], shift.PHASE_ROLLED_BACK)
        self.assertEqual(run_after["note"], "canary_fail")


if __name__ == "__main__":
    unittest.main(verbosity=2)
