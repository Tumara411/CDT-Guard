"""核心引擎：联合换班（N 台按小时轮换）+ 单机保活。

对账（reconcile）幂等：同一班次内反复执行不会重复操作，也不会重复推送。
所有「已做过」的标记都落 SQLite，容器重启不丢。
"""

from __future__ import annotations

import datetime as dt
import json
import logging
import threading
import time
from typing import Any, Callable

from . import aliyun, db as dbmod, ddns, dns, guard, keepalive, messages, notify, owners, readiness, repo, settings

log = logging.getLogger("cdt-guard.engine")

PHASE_PENDING = "pending"
PHASE_PREWARMING = "prewarming"
PHASE_SWITCHING = "switching"
PHASE_DRAINING = "draining"
PHASE_SETTLED = "settled"
PHASE_FAILOVER = "failover"
# 人工点了「立即换班」并已就绪：内部当班是 run.duty_server_id 覆盖出来的，
# 和流量超限的 failover 共用一个覆盖字段，但对外必须说「手动换班」。
PHASE_MANUAL = "manual"
PHASE_ROLLED_BACK = "rolled_back"
PHASE_BREAKER = "breaker"
# 单机（流量超限）停机：没有熔断全组，只是当班自己停了。
# 以前借用 PHASE_BREAKER，界面就显示成「已熔断停机」，和事件里
# 「当班流量超限，节省停机」自相矛盾 —— 两个结论得能分开说。
PHASE_LIMIT_STOP = "limit_stop"
PHASE_ERROR = "error"

# 这些阶段的班次「这一班已经处理过」：当班被重新拉起时是恢复，不是一次新换班。
# breaker / limit_stop / rolled_back 也在内 —— 熔断或超限停机后流量回落，重新拉起当班属于恢复，
# 不该记成一次新换班，更不该拿建行时那个可能已过去几小时的 started_at 去误报「换班超时」。
_SETTLED_LIKE_PHASES = (
    PHASE_SETTLED,
    PHASE_FAILOVER,
    PHASE_MANUAL,
    PHASE_ROLLED_BACK,
    PHASE_BREAKER,
    PHASE_LIMIT_STOP,
)

# 结算那一条事件的 kind。班次被打回 switching 又重新就绪时，靠它判断
# 「这一班其实早就结算过」，避免再开一条「换班进行中 → 换班完成」。
# recovery 不在内：那条是当班掉线后被拉起，本身不是换班结论。
_SETTLE_EVENT_KINDS = ("shift_done", "manual", "shift_failover", "group_new", "rollback")

# 无损换班核心常数（计划车道 vs 紧急故障转移车道）
CANARY_WINDOW_SEC = 60
CANARY_FAIL_THRESHOLD = 3
READINESS_TIMEOUT_PLANNED = 90
READINESS_TIMEOUT_URGENT = 30
QUARANTINE_DEFAULT_MINUTES = 120
IPV6_WAIT_TIMEOUT_SEC = 60
DRAIN_IDLE_TCP_MAX = 2
DRAIN_IDLE_BPS_MAX = 10_240.0
DRAIN_IDLE_TICKS_REQUIRED = 3
_START_BACKOFF_SEQ = (12.0, 3.0, 3.0, 5.0, 5.0, 8.0, 10.0)
_STOP_BACKOFF_SEQ = (10.0, 15.0, 15.0)

# shift_runs.origin：本班次是怎么来的。
# 新建换班组后的第一次对齐单独标出来 —— 那次事件要一直叫「组名：新建换班组」，
# 不能被结算逻辑改名成「换班完成」，否则用户点保存后看到的事件对不上自己刚做的事。
ORIGIN_NEW_GROUP = "new_group"

TRANSIENT_STATUS = {"Starting", "Pending", "Stopping"}

# 换班组事件的全部 kind。组停用 / 排不出当班时按这份清单收尾，
# 否则「换班进行中」会一直转圈，直到 14 天清理才消失。
_GROUP_EVENT_KINDS = (
    "shift_done",
    "manual",
    "group_new",
    "failover",
    "shift_failover",
    "recovery",
)


def _close_group_events(group_id: int, note: str) -> None:
    """流程走不下去了（组停用 / 启用成员不足）：把该组还在转的事件收尾。"""
    for event in repo.running_events(group_id, _GROUP_EVENT_KINDS):
        event_id = int(event["id"])
        repo.add_event_progress(event_id, note)
        repo.finish_event(event_id, "error", note)


def _close_running_event(event_id: int, note: str) -> bool:
    """把一条还在转的事件收尾；已经收尾的不动，返回是否真的收掉了。

    熔断 / 超限停机拿 run.event_id 直接 finish 的话，会把本班次早就结算完的
    「换班完成」翻成 error —— 事件里红叉和「换班完成」四个字同时出现。
    只有 status='running' 的事件才该被这里收掉。
    """
    if not event_id:
        return False
    event = repo.get_event(event_id)
    if not event or str(event.get("status") or "") != "running":
        return False
    repo.add_event_progress(event_id, note)
    repo.finish_event(event_id, "error", note)
    return True


# 同一台机器在同一个班次里重复下发停机指令的最小间隔（秒）。
# 只有在「状态读不到、库里看着还在跑」时才会重复触发，给它一个节流。
_BREAKER_STOP_COOLDOWN = 120

# 换了班但 DDNS 一直同步不上时，最多等这么久就照常结算（秒）。
# 以前是无上限地等：绑定记录在 Cloudflare 侧被删/凭证过期时永远等不到 ✅，
# 10 分钟一到只发一条「换班超时」，看着像机器出故障，实际机器早切好了。
# 失败本身已经写进事件进度和结算报告，不阻塞才是对的。
_DDNS_WAIT_SECONDS = 180

# 保活与只读排班计算已拆至 app/keepalive.py 与 app/owners.py；此处保留别名供外部调用与历史单测兼容。
_KEEPALIVE_RETRY_MARK = keepalive._KEEPALIVE_RETRY_MARK
_KEEPALIVE_MILESTONES = keepalive._KEEPALIVE_MILESTONES
_hhmm_to_minutes = owners._hhmm_to_minutes
keepalive_window = keepalive.keepalive_window
_window_bracket = keepalive._window_bracket
_is_timetable_group = owners._is_timetable_group
_duty_at_timetable = owners._duty_at_timetable
_shift_start_ts = owners._shift_start_ts
is_month_cycle = owners.is_month_cycle
active_members = owners.active_members
_month_layout = owners._month_layout
_duty_at_month = owners._duty_at_month
duty_at = owners.duty_at
actual_duty = owners.actual_duty
groups_of_server = owners.shift_groups_of_server
next_switch_at = owners.next_switch_at
_next_switch_month = owners._next_switch_month
_next_switch_timetable = owners._next_switch_timetable
upcoming_shift = owners.upcoming_shift


def dns_snapshot(group_id: int, duty_id: int) -> str:
    """换班开始那一刻，相关域名各自指向哪个 IP（JSON）。

    换完班要把域名指到新当班机，事件里那一步得写清楚「旧 IP → 新 IP」。
    不能等同步完再读当前值：中途巡检（dns.reconcile）可能先一步把记录改掉，
    那时 last_ip 已经是新值，旧地址就再也找不回来了。
    """
    names = list(repo.dns_records_of(dns.TARGET_GROUP, int(group_id)))
    for name in repo.dns_records_of(dns.TARGET_SERVER, int(duty_id)):
        if name not in names:
            names.append(name)
    snapshot: dict[str, str] = {}
    for name in names:
        row = repo.get_dns_record(name) or {}
        snapshot[name] = str(row.get("last_ip") or "")
    return json.dumps(snapshot, ensure_ascii=False)


def _ddns_state_of(group_id: int, duty_id: int) -> str:
    """域名此刻指向哪：读库里的记录状态拼一句，不打 Cloudflare、不改任何状态。

    只给「换班异常」这类没有走到同步步骤的报告用 —— 换班正常结算时有
    DDNSReport 的 status，超时报告拿不到，只能看最后一次同步的结果。
    从没同步过的记录写「⏸ 待同步」，别混进「未绑定」里（绑定其实是有的）。
    """
    names = list(repo.dns_records_of(dns.TARGET_GROUP, int(group_id)))
    for name in repo.dns_records_of(dns.TARGET_SERVER, int(duty_id)):
        if name not in names:
            names.append(name)
    statuses: list[str] = []
    for name in names:
        status = str((repo.get_dns_record(name) or {}).get("last_status") or "").strip()
        statuses.append(status or "⏸ 待同步")
    return dns.combine_status(statuses)


def _day_key(group: dict[str, Any], now_ts: float) -> str:
    """组时区下的自然日（YYYY-MM-DD）。"""
    return dt.datetime.fromtimestamp(
        now_ts, _timezone(_group_timezone(group))
    ).strftime("%Y-%m-%d")


def _reset_month_day_failover(
    group: dict[str, Any], group_id: int, now_ts: float
) -> dict[str, Any] | None:
    """一月一轮：隔天 0 点把「起不来代班」清掉，重新请排班表上的当班上线。

    为什么只对一月一轮做：一天一轮（含 0–24 点时刻表）一段只有几小时，代班顶满
    一段也就几个小时，下一个换班点自然复位；一月一轮一段是几天甚至整月，一次代班
    就把这几天的机器费全压到顶班那台上 —— 用户排班的目的是「每台都摊一点、谁都
    不超月费上限」，顶班吃掉整段等于这个目的作废。

    复位时机是**组时区的自然日 0 点**，不是「转移后满 24 小时」：后者会跟着第一次
    转移的时刻往后漂，越滚越偏离排班的日界。

    只清 stall（起不来）。traffic（当班流量超限）不清：原当班已经烧到阈值，
    整段都不该再让它跑，代班必须顶满这一段。
    """
    if not is_month_cycle(group):
        return None
    scheduled = duty_at(group, now_ts)
    if scheduled is None:
        return None
    slot_key = str(scheduled[1])
    run = repo.get_run(group_id, slot_key) or {}
    if not run.get("failover") or str(run.get("failover_reason") or "") != "stall":
        return None
    if run.get("manual"):
        # 人指定了这一班由谁顶，隔天也不替人改回去
        return None

    today = _day_key(group, now_ts)
    done_day = str(run.get("duty_day") or "")
    if done_day == today:
        return None
    if not done_day:
        # 升级前发生的转移没有这个字段（老库刚补的列）。补成今天，
        # 免得升级那一瞬间把正在代班、跑得好好的机器换下来。
        return repo.upsert_run(group_id, slot_key, duty_day=today)

    # 跨日了：把代班状态和黑白名单一起清掉，本轮从「排班表当班」重新走一遍。
    # 不当代班、原当班恢复不了，180 秒后会按今天的流量重新挑一台顶 —— 每天重挑，
    # 三台以上的组会自然轮换，不会认死同一台。
    #
    # 复位等于「这一节重新开始」：上一节那条还在转圈的事件必须就地收尾，否则
    # 界面永远转圈，事件列表还会同时挂着两条「换班进行中」。
    old_event_id = int(run.get("event_id") or 0)
    old_event = repo.get_event(old_event_id) if old_event_id else None
    if old_event and str(old_event.get("status")) == "running":
        repo.add_event_progress(old_event_id, "跨日复位，本节重新尝试原当班")
        repo.finish_event(old_event_id, "done", "跨日复位，本节重新尝试原当班")
    for prefix in (
        f"duty_stall:{group_id}:{slot_key}",
        f"duty_tries:{group_id}:{slot_key}",
        f"stall_nocand:{group_id}:{slot_key}",
        f"stall_disabled:{group_id}:{slot_key}",
        f"failover_tried:{group_id}:{slot_key}:",
        f"recovery:{group_id}:{slot_key}",
        f"start_err:{group_id}:{slot_key}",
    ):
        repo.clear_flags_like(prefix)
    log.info("一月一轮按天复位代班：组 %s 班次 %s 回到排班表当班", group_id, slot_key)
    return repo.upsert_run(
        group_id,
        slot_key,
        failover=0,
        failover_from=0,
        failover_reason="",
        duty_day="",
        duty_server_id=0,
        phase=PHASE_SWITCHING,
        stage="",
        event_id=0,
        started_at=int(now_ts),
    )


def current_member_index(group: dict[str, Any], now_ts: float) -> int:
    members = active_members(group)
    picked = actual_duty(group, now_ts)
    if picked is None:
        return -1
    target = int(picked[0].get("server_id") or 0)
    for index, member in enumerate(members):
        if int(member.get("server_id") or 0) == target:
            return index
    return -1


# --------------------------------------------------------------------------
# 文案
# --------------------------------------------------------------------------
# 全部挪到 messages.py：那里逐字对齐用户脚本 cdt.py，改文案只改那一个文件。


# --------------------------------------------------------------------------
# 引擎
# --------------------------------------------------------------------------

# 用户手动操作（新建组 / 手动换班 / 解散 / 单机开关机）等这一组正在跑的那轮
# 对账结束时最多等多久。换班一轮只有几次 API 调用，正常几百毫秒就放锁；
# 等满这个数说明确实卡住了，宁可让用户重试，也不能并发下发指令。
_GROUP_LOCK_TIMEOUT = 30.0

class Engine:
    def __init__(self) -> None:
        self._lock = threading.Lock()
        # 换班加速用的两样东西：
        #   _group_locks —— 按组互斥。日常巡检和加速通道都会跑 reconcile_group，
        #                   同一组必须只有一条线在推进，否则两边都读到「当班没起来」
        #                   会各发一次开机指令。锁是**按组**的，所以加速不会把整轮
        #                   日常巡检挤掉，只会让该组这一轮跳过（它正被加速推着走）。
        #   _awaiting    —— 「已经下发了指令、正在等状态到位」的组：
        #                   group_id → (班次键, 打开时刻, 截止时刻)。
        #                   没有指令在飞就不加速，避免为了「等 DDNS」这种纯等待也提速。
        self._group_locks: dict[int, threading.Lock] = {}
        self._group_locks_guard = threading.Lock()
        # 谁持着这把组锁：threading.Lock 允许**非持有者** release，将来任何一处
        # 误调用都会静默破坏互斥且不报错，所以自己记归属，只放自己拿的那把。
        self._group_owner: dict[int, int] = {}
        self._awaiting: dict[int, tuple[str, float, float]] = {}
        # 窗口记账会被两条线程同时碰（加速通道收过期窗口、对账线程登记新窗口），
        # 读-改-写必须串起来，否则预算会被算漏、窗口关不干净。
        self._await_guard = threading.RLock()
        # 每个班次已经用掉的加速秒数：group_id → (班次键, 累计秒数)。
        # 卡死场景（竞价没库存、欠费冻结）里每轮巡检都会重新下发指令，只靠 TTL
        # 挡不住窗口被反复打开，必须有按班次的预算上限。
        self._await_used: dict[int, tuple[str, float]] = {}
        # 上次真正读过流量的时刻：加速轮不查流量，靠它判断要不要补读一次，
        # 免得日常巡检被跳过的那几轮让超限判断一直用旧读数。
        self._traffic_checked: dict[int, float] = {}
        # 零循环依赖的 Layer 3 回调注入（由 scheduler.start() 注册，不反向 import probe）
        self._telemetry_provider: Callable[[int], dict[str, Any] | None] | None = None
        self._calibration_flusher: Callable[[int], None] | None = None
        self._wake_shift_cb: Callable[[], None] | None = None
        # 按组记录下一次阶梯退避采样时刻与当前步进，用于事件+闹钟驱动调度
        self._next_poll_at: dict[int, float] = {}
        self._poll_step: dict[int, int] = {}

    def register_telemetry_provider(
        self, fn: Callable[[int], dict[str, Any] | None] | None
    ) -> None:
        self._telemetry_provider = fn

    def register_calibration_flusher(self, fn: Callable[[int], None] | None) -> None:
        self._calibration_flusher = fn

    def register_wake_callback(self, fn: Callable[[], None] | None) -> None:
        self._wake_shift_cb = fn

    def _wake_shift(self) -> None:
        cb = self._wake_shift_cb
        if cb is not None:
            try:
                cb()
            except Exception:  # noqa: BLE001
                pass

    def _get_telemetry(self, server_id: int) -> dict[str, Any] | None:
        fn = self._telemetry_provider
        if fn is None:
            return None
        try:
            return fn(int(server_id))
        except Exception:  # noqa: BLE001
            return None

    def _flush_calibration(self, server_id: int) -> None:
        fn = self._calibration_flusher
        if fn is None:
            return
        try:
            fn(int(server_id))
        except Exception:  # noqa: BLE001
            pass

    def _schedule_next_poll(
        self, group_id: int, delay_sec: float, *, reset_step: bool = False
    ) -> None:
        gid = int(group_id)
        with self._await_guard:
            self._next_poll_at[gid] = time.time() + max(0.5, float(delay_sec))
            if reset_step:
                self._poll_step[gid] = 0
        self._wake_shift()

    def _schedule_backoff(self, group_id: int, seq: tuple[float, ...]) -> float:
        gid = int(group_id)
        with self._await_guard:
            step = int(self._poll_step.get(gid, 0))
            delay = seq[min(step, len(seq) - 1)]
            self._poll_step[gid] = step + 1
            self._next_poll_at[gid] = time.time() + delay
        self._wake_shift()
        return delay

    @staticmethod
    def _is_zero_downtime(group: dict[str, Any]) -> bool:
        return str(group.get("pipeline_mode") or "legacy").strip().lower() == "zero_downtime"

    @staticmethod
    def _is_quarantined(server_id: int, now_ts: float) -> bool:
        key = f"server_quarantine:{int(server_id)}"
        expire = repo.flag_value(key)
        if expire <= 0:
            return False
        if now_ts >= float(expire):
            repo.clear_flag(key)
            return False
        return True

    @staticmethod
    def _quarantine_server(server_id: int, minutes: int, now_ts: float) -> None:
        key = f"server_quarantine:{int(server_id)}"
        repo.clear_flag(key)
        if minutes <= 0:
            return
        expire = int(now_ts + minutes * 60)
        dbmod.execute(
            "INSERT INTO flags(key, created_at, value) VALUES(?,?,?) "
            "ON CONFLICT(key) DO UPDATE SET created_at=excluded.created_at, value=excluded.value",
            (key, int(now_ts), expire),
        )

    @staticmethod
    def _clear_quarantine(server_id: int) -> None:
        repo.clear_flag(f"server_quarantine:{int(server_id)}")

    @staticmethod
    def _next_epoch(group_id: int) -> int:
        return repo.bump_flag(f"shift_epoch:{int(group_id)}")

    @staticmethod
    def _group_cutover_records(group: dict[str, Any], duty_id: int) -> list[str]:
        """无损切流目标记录集：若配了灰度影子域名且已登记，则仅切影子域名，零影响生产主域名。"""
        canary = str(group.get("canary_domain") or "").strip()
        if canary and repo.get_dns_record(canary) is not None:
            return [canary]
        names = list(repo.dns_records_of(dns.TARGET_GROUP, int(group["id"])))
        for name in repo.dns_records_of(dns.TARGET_SERVER, int(duty_id)):
            if name not in names:
                names.append(name)
        return names

    def _clear_readiness_flags(self, group_id: int, slot_key: str, stage_tag: str = "") -> None:
        if stage_tag:
            repo.clear_flag(f"ready_ok:{group_id}:{slot_key}:{stage_tag}")
            repo.clear_flag(f"ready_since:{group_id}:{slot_key}:{stage_tag}")
        else:
            repo.clear_flags_like(f"ready_ok:{group_id}:{slot_key}:")
            repo.clear_flags_like(f"ready_since:{group_id}:{slot_key}:")

    def _check_readiness(
        self,
        group: dict[str, Any],
        server: dict[str, Any],
        *,
        group_id: int,
        slot_key: str,
        now_ts: float,
        urgent: bool = False,
        stage_tag: str = "cutover",
    ) -> tuple[bool, bool, str]:
        """执行主动业务就绪门禁检查。返回 `(passed, timed_out, detail)`。"""
        hc_cfg = readiness.parse_config(group.get("health_check_json"))
        if not readiness.is_probe_enabled(hc_cfg):
            return True, False, "未配置端口探活，已放行"

        ok_key = f"ready_ok:{group_id}:{slot_key}:{stage_tag}"
        since_key = f"ready_since:{group_id}:{slot_key}:{stage_tag}"
        if repo.flag_age(since_key) < 0:
            dbmod.execute(
                "INSERT INTO flags(key, created_at, value) VALUES(?,?,?) "
                "ON CONFLICT(key) DO NOTHING",
                (since_key, int(now_ts), int(now_ts)),
            )
        since_val = repo.flag_value(since_key) or int(now_ts)
        elapsed = max(0.0, now_ts - float(since_val))
        timeout_sec = READINESS_TIMEOUT_URGENT if urgent else READINESS_TIMEOUT_PLANNED
        required = 1 if urgent else int(hc_cfg.get("consecutive") or 3)

        records = self._group_cutover_records(group, int(server["id"]))
        default_host = records[0] if records else ""
        res = readiness.probe_once(
            str(server.get("public_ip") or ""), hc_cfg, default_host=default_host
        )
        if res.ok:
            streak = repo.bump_flag(ok_key)
            if streak >= required:
                return True, False, f"{res.detail}（连续 {streak}/{required} 次通过）"
            return False, False, f"{res.detail}（已通过 {streak}/{required} 次）"

        repo.clear_flag(ok_key)
        if elapsed >= timeout_sec:
            return False, True, f"探活超时（{int(elapsed)}s）：{res.detail}"
        return False, False, res.detail

    def _cutover_dns_zero_downtime(
        self,
        group: dict[str, Any],
        duty: dict[str, Any],
        config: dict[str, str],
        *,
        slot_key: str,
        verify: bool = True,
    ) -> tuple[dns.DDNSReport, bool, bool]:
        """无损原子切流：并发更新目标 A/AAAA 记录；部分失败自动回滚防裂脑，检测 Alidns 600s 降级。"""
        if config.get("ddns_enabled") != "1":
            return dns.no_sync_report(config), True, False
        group_id = int(group["id"])
        names = self._group_cutover_records(group, int(duty["id"]))
        if not names:
            return dns.no_sync_report(config), True, False

        ip_v4 = str(duty.get("public_ip") or "")
        ip_v6 = str(duty.get("public_ipv6") or "")
        names, results, rolled_back = dns.sync_records_atomic(
            names,
            config,
            ip_v4=ip_v4,
            ip_v6=ip_v6,
            verify=verify,
            rollback_on_partial=True,
        )
        rep = dns.report(names, results)
        if rep.ttl_clamped:
            clamp_flag = f"ttl_clamped:{group_id}:{slot_key}"
            if not repo.get_flag(clamp_flag):
                repo.set_flag(clamp_flag)
                repo.add_event(
                    "warning",
                    messages.ev("DNS TTL 被解析商降级为 600s", messages.obj_group(str(group.get("name") or ""))),
                    "阿里云 DNS 免费版强制最小 TTL=600s，建议换班域名托管至 Cloudflare（免费支持 60s）以缩短排空窗",
                    level="warning",
                    group_id=group_id,
                )
        return rep, dns.is_success(rep.status), rolled_back

    def _close_superseded_group_state(
        self,
        group_id: int,
        keep_slots: set[str],
        *,
        reason: str,
        group_name: str = "",
    ) -> int:
        """收尾被新班次或配置变更取代的旧槽位（draining/switching/prewarming）及孤儿 running 事件。"""
        gid = int(group_id)
        name = group_name or str((repo.get_group(gid) or {}).get("name") or f"#{gid}")
        rows = dbmod.query(
            "SELECT slot, phase, event_id FROM shift_runs "
            "WHERE group_id=? AND phase IN (?,?,?)",
            (gid, PHASE_PREWARMING, PHASE_SWITCHING, PHASE_DRAINING),
        )
        keep_event_ids: set[int] = set()
        for ks in keep_slots:
            if not ks:
                continue
            r = repo.get_run(gid, ks) or {}
            eid = int(r.get("event_id") or 0)
            if eid:
                keep_event_ids.add(eid)

        closed_runs = 0
        for row in rows:
            sl = str(row["slot"])
            if sl in keep_slots:
                continue
            repo.upsert_run(
                gid,
                sl,
                phase=PHASE_SETTLED,
                stage="",
                draining_server_id=0,
                drain_until=0,
                prewarm_server_id=0,
            )
            closed_runs += 1

        for stale in repo.running_events(gid, _GROUP_EVENT_KINDS):
            stale_id = int(stale["id"])
            if stale_id in keep_event_ids:
                continue
            repo.add_event_progress(stale_id, reason, once=True)
            kind = str(stale.get("kind") or "")
            if kind in ("manual", "shift_done"):
                cancel_title = "手动换班已取消" if kind == "manual" else "换班已取消"
                repo.update_event(
                    stale_id,
                    title=messages.ev(cancel_title, messages.obj_group(name)),
                    detail=f"已取消 / {reason}",
                )
            repo.finish_event(stale_id, "done")
            closed_runs += 1
        return closed_runs

    def cleanup_superseded_group(self, group_id: int, *, reason: str, now_ts: float | None = None) -> int:
        """编辑换班组后清理已被新时间槽取代的旧在途槽位与运行中事件。"""
        gid = int(group_id)
        group = repo.get_group(gid)
        if group is None:
            return 0
        config = repo.get_settings()
        tz_name = config.get("timezone") or "Asia/Shanghai"
        group["_timezone"] = tz_name
        ts = float(now_ts if now_ts is not None else time.time())
        keep: set[str] = set()
        picked = actual_duty(group, ts)
        if picked is not None:
            keep.add(str(picked[1]))
        lead = int(group.get("prewarm_sec") or 0)
        if lead > 0:
            up = upcoming_shift(group, ts, lead + 60)
            if up is not None:
                keep.add(str(up[1]))
        return self._close_superseded_group_state(
            gid, keep, reason=reason, group_name=str(group.get("name") or "")
        )

    def recover_inflight_runs(self, now_ts: float | None = None) -> int:
        """容器启动时扫库恢复在途的预热 / 切换 / 排空班次；已作废的历史旧槽位自动收尾自愈。"""
        ts = float(now_ts if now_ts is not None else time.time())
        config = repo.get_settings()
        tz_name = config.get("timezone") or "Asia/Shanghai"
        groups_cache: dict[int, dict[str, Any] | None] = {}
        keep_by_group: dict[int, set[str]] = {}
        recovered = 0
        cleaned = 0

        for run in repo.list_inflight_runs():
            gid = int(run["group_id"])
            slot = str(run["slot"])
            if gid not in groups_cache:
                g = repo.get_group(gid)
                if g is not None:
                    g["_timezone"] = tz_name
                groups_cache[gid] = g
                keep: set[str] = set()
                if g and g.get("enabled"):
                    picked = actual_duty(g, ts)
                    if picked is not None:
                        keep.add(str(picked[1]))
                    lead = int(g.get("prewarm_sec") or 0)
                    if lead > 0:
                        up = upcoming_shift(g, ts, lead + 60)
                        if up is not None:
                            keep.add(str(up[1]))
                keep_by_group[gid] = keep

            g = groups_cache[gid]
            if not g or not g.get("enabled") or slot not in keep_by_group[gid]:
                self._close_superseded_group_state(
                    gid,
                    keep_by_group.get(gid, set()),
                    reason="旧班次或历史流程已过期，启动自愈收尾",
                    group_name=str((g or {}).get("name") or ""),
                )
                cleaned += 1
                continue

            self._mark_awaiting(gid, slot)
            self._schedule_next_poll(gid, 1.0, reset_step=True)
            recovered += 1
        if cleaned:
            log.info("启动自愈：已清理 %d 条已作废的历史换班/事件状态", cleaned)
        if recovered:
            log.info("已恢复 %d 个在途换班组的状态推进", recovered)
        return recovered

    def next_shift_wakeup_seconds(self, now_ts: float | None = None) -> float:
        """计算 _shift_loop 下一次精准唤醒秒数（融合退避采样 + Pre-Warm 闹钟 + 整点切流闹钟）。"""
        now = float(now_ts if now_ts is not None else time.time())
        groups = [g for g in repo.list_groups() if g.get("enabled")]
        has_zd = any(self._is_zero_downtime(g) for g in groups)
        default_wait = 30.0 if has_zd else float(settings.SHIFT_AWAIT_INTERVAL)
        earliest = now + default_wait

        with self._await_guard:
            for gid, win in list(self._awaiting.items()):
                if win[2] <= now:
                    continue
                poll_at = self._next_poll_at.get(gid)
                if poll_at is not None:
                    earliest = min(earliest, poll_at)
                else:
                    earliest = min(earliest, now + float(settings.SHIFT_AWAIT_INTERVAL))

        tz_name = owners.timezone_name()
        for group in groups:
            if not self._is_zero_downtime(group):
                continue
            group["_timezone"] = tz_name
            nxt = next_switch_at(group, now)
            if nxt is None:
                continue
            lead = max(0, int(group.get("prewarm_sec") or 0))
            if lead > 0:
                prewarm_at = nxt - lead
                if prewarm_at > now:
                    earliest = min(earliest, prewarm_at)
                elif nxt - 5.0 > now:
                    # 若尚未 prewarm_ready 则在 _next_poll_at 里；已 ready 则在 T-5s 终检唤醒
                    gid = int(group["id"])
                    if gid not in self._next_poll_at:
                        earliest = min(earliest, nxt - 5.0)
            if nxt > now:
                earliest = min(earliest, nxt + 0.2)

        return max(0.3, min(default_wait, earliest - now))

    def reconcile_prewarm(
        self,
        group: dict[str, Any],
        config: dict[str, str],
        now: dt.datetime,
        now_ts: float,
    ) -> dict[str, Any] | None:
        """计划换班前 T - prewarm_sec 提前拉起接班机并执行主动就绪门禁（零影响旧机）。"""
        if not self._is_zero_downtime(group) or not group.get("enabled"):
            return None
        lead_sec = int(group.get("prewarm_sec") or 0)
        if lead_sec <= 0:
            return None

        group_id = int(group["id"])
        group["_timezone"] = config.get("timezone") or "Asia/Shanghai"
        up = upcoming_shift(group, now_ts, lead_sec)
        if up is None:
            return None

        next_member, next_slot_ts, secs_left = up
        next_slot_key = str(next_slot_ts)
        next_run = repo.get_run(group_id, next_slot_key) or {}
        next_phase = str(next_run.get("phase") or "")
        if next_phase in (*_SETTLED_LIKE_PHASES, PHASE_ERROR):
            return None

        cur_picked = actual_duty(group, now_ts)
        cur_duty_id = int(cur_picked[0]["server_id"]) if cur_picked else 0
        cur_slot_key = str(cur_picked[1]) if cur_picked else ""

        # 若排班表上的下一班机已超限或被隔离，提前挑选健康低流量替补
        target_id = int(next_run.get("prewarm_server_id") or next_member["server_id"])
        target_srv = repo.get_server(target_id, decrypt_secret=True)
        if target_srv is None or guard.is_over_limit(target_srv, now_ts=now_ts) or self._is_quarantined(target_id, now_ts):
            alt_candidates = []
            for m in active_members(group):
                mid = int(m["server_id"])
                if mid in (cur_duty_id, target_id):
                    continue
                srv = repo.get_server(mid, decrypt_secret=True)
                if srv and not guard.is_over_limit(srv, now_ts=now_ts) and not self._is_quarantined(mid, now_ts):
                    alt_candidates.append(srv)
            if not alt_candidates:
                repo.upsert_run(
                    group_id,
                    next_slot_key,
                    phase=PHASE_ERROR,
                    stage="prewarm_skipped",
                    note="预热跳过：接班机超限或处于隔离期，原当班保持运行",
                )
                return {"group_id": group_id, "prewarm": "skipped"}
            target_srv = min(alt_candidates, key=lambda s: float(s.get("traffic_used") or 0))
            target_id = int(target_srv["id"])

        # 把预热机登记到当前班次 run，防止当前班次巡检把它当非当班误停
        if cur_slot_key:
            repo.upsert_run(group_id, cur_slot_key, prewarm_server_id=target_id)

        stage = str(next_run.get("stage") or "")
        # 已就绪待命：距离换班 > 6s 时零云 API 静默等待；T-5s 做一次终检防抢占
        if next_phase == PHASE_PREWARMING and stage == "prewarm_ready":
            if secs_left > 6:
                self._schedule_next_poll(group_id, max(1.0, secs_left - 5.0))
                return {"group_id": group_id, "prewarm": "ready", "secs_left": secs_left}
            # T-5s 快速终检：确认未在等待期被抢占且端口仍通
            try:
                guard._refresh(target_srv, with_traffic=False)
            except Exception:  # noqa: BLE001
                pass
            if str(target_srv.get("instance_status") or "") == "Running":
                passed, _, _ = self._check_readiness(
                    group, target_srv, group_id=group_id, slot_key=next_slot_key,
                    now_ts=now_ts, urgent=True, stage_tag="prewarm_final",
                )
                if passed:
                    repo.upsert_run(
                        group_id,
                        next_slot_key,
                        readiness_ok_at=int(now_ts),
                    )
                    self._schedule_next_poll(group_id, max(0.3, float(secs_left)))
                    return {"group_id": group_id, "prewarm": "final_ok"}
            # 终检发现异常，退回预热检查
            stage = "prewarm_starting"

        # 刷新单台接班机状态（不查 CDT，省配额）
        try:
            guard._refresh(target_srv, with_traffic=False)
        except Exception as exc:  # noqa: BLE001
            log.debug("预热查态失败 group=%s server=%s: %s", group_id, target_id, exc)
            self._mark_awaiting(group_id, next_slot_key)
            self._schedule_backoff(group_id, _START_BACKOFF_SEQ)
            return {"group_id": group_id, "prewarm": "refresh_error"}

        status = str(target_srv.get("instance_status") or "")
        if status != "Running":
            if status not in TRANSIENT_STATUS:
                start_key = f"prewarm_start:{group_id}:{next_slot_key}"
                tries_key = f"prewarm_tries:{group_id}:{next_slot_key}"
                tries = repo.flag_value(tries_key)
                if tries >= settings.DUTY_START_TRIES:
                    # 预热多次拉起失败 → 中止预热、隔离新机、绝不动旧机
                    self._quarantine_server(target_id, QUARANTINE_DEFAULT_MINUTES, now_ts)
                    if cur_slot_key:
                        repo.upsert_run(group_id, cur_slot_key, prewarm_server_id=0)
                    repo.upsert_run(
                        group_id,
                        next_slot_key,
                        phase=PHASE_ERROR,
                        stage="prewarm_failed",
                        prewarm_server_id=0,
                        note=f"预热开机失败（尝试 {tries} 次），原当班保持运行",
                    )
                    repo.add_event(
                        "warning",
                        messages.ev("预热开机失败，保持原当班", messages.obj_group(str(group.get("name") or ""))),
                        f"{target_srv.get('label')} 尝试拉起 {tries} 次未就绪，已隔离 {QUARANTINE_DEFAULT_MINUTES} 分钟，当前服务零中断",
                        level="warning",
                        group_id=group_id,
                        server_id=target_id,
                    )
                    self._clear_awaiting(group_id)
                    return {"group_id": group_id, "prewarm": "failed"}

                sent_age = repo.flag_age(start_key)
                if sent_age < 0 or sent_age >= settings.DUTY_START_RETRY_SECONDS:
                    repo.clear_flag(start_key)
                    repo.set_flag(start_key)
                    try:
                        aliyun.start_instance(target_srv)
                        repo.bump_flag(tries_key)
                        log.info(
                            "无损换班提前预热：组 %s 拉起接班机 %s（距换班 %ss）",
                            group_id,
                            target_srv.get("label"),
                            secs_left,
                        )
                    except Exception as exc:  # noqa: BLE001
                        err_kind = getattr(exc, "kind", "") or aliyun.classify_error(exc)
                        if err_kind not in ("auth", "throttle"):
                            repo.bump_flag(tries_key)
                        log.warning("预热开机下发失败 group=%s: %s", group_id, exc)
            repo.upsert_run(
                group_id,
                next_slot_key,
                phase=PHASE_PREWARMING,
                stage="prewarm_starting",
                duty_server_id=target_id,
                prewarm_server_id=target_id,
                prev_duty_id=cur_duty_id,
                prewarm_started_at=int(next_run.get("prewarm_started_at") or now_ts),
                started_at=int(next_slot_ts),
            )
            self._mark_awaiting(group_id, next_slot_key)
            self._schedule_backoff(group_id, _START_BACKOFF_SEQ)
            return {"group_id": group_id, "prewarm": "starting"}

        # 已 Running：检查公网 IP（含按需 IPv6）
        ddns_enabled = config.get("ddns_enabled") == "1"
        has_ip = bool(str(target_srv.get("public_ip") or "").strip())
        need_v6 = ddns_enabled and dns.needs_ipv6(dns.TARGET_GROUP, group_id, target_id)
        has_v6 = bool(str(target_srv.get("public_ipv6") or "").strip())
        if ddns_enabled and (not has_ip or (need_v6 and not has_v6)):
            repo.upsert_run(
                group_id,
                next_slot_key,
                phase=PHASE_PREWARMING,
                stage="prewarm_waiting_ip",
                duty_server_id=target_id,
                prewarm_server_id=target_id,
                prev_duty_id=cur_duty_id,
                prewarm_started_at=int(next_run.get("prewarm_started_at") or now_ts),
                started_at=int(next_slot_ts),
            )
            self._mark_awaiting(group_id, next_slot_key)
            self._schedule_next_poll(group_id, 3.0)
            return {"group_id": group_id, "prewarm": "waiting_ip"}

        # 执行主动就绪门禁（零云 API，2s 间隔连续通过）
        passed, timed_out, detail = self._check_readiness(
            group,
            target_srv,
            group_id=group_id,
            slot_key=next_slot_key,
            now_ts=now_ts,
            urgent=False,
            stage_tag="prewarm",
        )
        if passed:
            repo.upsert_run(
                group_id,
                next_slot_key,
                phase=PHASE_PREWARMING,
                stage="prewarm_ready",
                duty_server_id=target_id,
                prewarm_server_id=target_id,
                prev_duty_id=cur_duty_id,
                prewarm_started_at=int(next_run.get("prewarm_started_at") or now_ts),
                readiness_ok_at=int(now_ts),
                started_at=int(next_slot_ts),
            )
            self._schedule_next_poll(group_id, max(1.0, secs_left - 5.0), reset_step=True)
            log.info("无损换班预热就绪：组 %s 接班机 %s（%s）", group_id, target_srv.get("label"), detail)
            return {"group_id": group_id, "prewarm": "ready", "detail": detail}

        if timed_out:
            # 预热就绪门禁超时 → 停异常新机止费 + 隔离 + 保持旧机 0 中断
            try:
                stop_server_by_pref(target_srv, urgent=False, soft_graceful=True)
            except Exception:  # noqa: BLE001
                pass
            self._quarantine_server(target_id, QUARANTINE_DEFAULT_MINUTES, now_ts)
            if cur_slot_key:
                repo.upsert_run(group_id, cur_slot_key, prewarm_server_id=0)
            repo.upsert_run(
                group_id,
                next_slot_key,
                phase=PHASE_ERROR,
                stage="prewarm_readiness_timeout",
                prewarm_server_id=0,
                note=f"预热探活超时（{detail}），已停机隔离并保持原当班",
            )
            repo.add_event(
                "warning",
                messages.ev("预热就绪门禁超时，中止切班", messages.obj_group(str(group.get("name") or ""))),
                f"{target_srv.get('label')} {detail}；已停机止费并隔离 {QUARANTINE_DEFAULT_MINUTES} 分钟，业务零中断",
                level="warning",
                group_id=group_id,
                server_id=target_id,
            )
            self._clear_awaiting(group_id)
            return {"group_id": group_id, "prewarm": "readiness_timeout"}

        repo.upsert_run(
            group_id,
            next_slot_key,
            phase=PHASE_PREWARMING,
            stage="prewarm_readiness",
            duty_server_id=target_id,
            prewarm_server_id=target_id,
            prev_duty_id=cur_duty_id,
            prewarm_started_at=int(next_run.get("prewarm_started_at") or now_ts),
            started_at=int(next_slot_ts),
        )
        self._mark_awaiting(group_id, next_slot_key)
        self._schedule_next_poll(group_id, 2.0)
        return {"group_id": group_id, "prewarm": "readiness_checking", "detail": detail}

    def tick_shift_alarms(self, now_ts: float | None = None) -> None:
        """事件+闹钟驱动的换班推进入口（取代死等 10s 轮询与 60s/300s 巡航盲区）。"""
        config = repo.get_settings()
        tz_name = config.get("timezone") or "Asia/Shanghai"
        ts = float(now_ts if now_ts is not None else time.time())
        now = dt.datetime.fromtimestamp(ts, _timezone(tz_name))

        # 1) 扫描启用了无损换班的组：到 Pre-Warm 窗即预热，到整点 T 即刻触发切流
        triggered_gids: set[int] = set()
        for group in repo.list_groups():
            if not group.get("enabled") or not self._is_zero_downtime(group):
                continue
            gid = int(group["id"])
            group["_timezone"] = tz_name
            # 检查是否刚跨入新班次（例如 T 点到达，且预热 run 已就绪或新班未结算）
            picked = actual_duty(group, ts)
            need_cutover = False
            if picked is not None:
                slot_key = str(picked[1])
                want_duty_id = int(picked[0]["server_id"])
                run = repo.get_run(gid, slot_key) or {}
                phase = str(run.get("phase") or "")
                run_duty_id = int(run.get("duty_server_id") or 0)
                if phase in ("", PHASE_PENDING, PHASE_PREWARMING, PHASE_SWITCHING, PHASE_DRAINING) or (
                    run_duty_id > 0 and run_duty_id != want_duty_id
                ):
                    need_cutover = True
            if need_cutover:
                with self._await_guard:
                    due_at = self._next_poll_at.get(gid, 0.0)
                if ts >= due_at:
                    if self._group_lock(gid):
                        try:
                            self.reconcile_group(group, config, now, ts, fast=True)
                            triggered_gids.add(gid)
                        except Exception:  # noqa: BLE001
                            log.exception("无损换班闹钟推进失败 group=%s", gid)
                        finally:
                            self._group_unlock(gid)
                continue

            # 否则检查是否进入下一班的 Pre-Warm 窗口
            lead = int(group.get("prewarm_sec") or 0)
            if lead > 0 and upcoming_shift(group, ts, lead) is not None:
                with self._await_guard:
                    due_at = self._next_poll_at.get(gid, 0.0)
                if ts >= due_at:
                    if self._group_lock(gid):
                        try:
                            self.reconcile_prewarm(group, config, now, ts)
                            triggered_gids.add(gid)
                        except Exception:  # noqa: BLE001
                            log.exception("无损换班预热推进失败 group=%s", gid)
                        finally:
                            self._group_unlock(gid)

        # 2) 其余正在加速窗口内的传统组（或刚由手动/故障转移登记的组）照常推进
        awaiting = [gid for gid in self.awaiting_groups() if gid not in triggered_gids]
        if awaiting:
            self.reconcile_awaiting(only_ids=awaiting)

    # -- 按组互斥 ---------------------------------------------------------
    def _lock_for(self, group_id: int) -> threading.Lock:
        with self._group_locks_guard:
            lock = self._group_locks.get(group_id)
            if lock is None:
                lock = threading.Lock()
                self._group_locks[group_id] = lock
            return lock

    def _group_lock(self, group_id: int, timeout: float = 0.0) -> bool:
        """拿这一组的推进权。

        默认非阻塞（timeout=0）：抢不到说明另一条通道正在推进它，跳过这一组就好
        （只跳这一组，别的组、保活、闲散照常）。用户手动操作传 timeout，
        等正在跑的那一轮结束，避免两条线同时给同一批实例下指令。
        """
        gid = int(group_id)
        lock = self._lock_for(gid)
        ok = lock.acquire(blocking=False) if timeout <= 0 else lock.acquire(timeout=timeout)
        if ok:
            with self._group_locks_guard:
                self._group_owner[gid] = threading.get_ident()
        return ok

    def _group_unlock(self, group_id: int) -> None:
        gid = int(group_id)
        me = threading.get_ident()
        with self._group_locks_guard:
            lock = self._group_locks.get(gid)
            owner = self._group_owner.get(gid)
        if lock is None or owner != me:
            # 不是自己拿的锁：宁可不放。放错了会让另一条线程以为拿到了互斥。
            log.warning("换班组 %s 的组锁不由当前线程持有，跳过解锁", gid)
            return
        try:
            lock.release()
        except RuntimeError:  # pragma: no cover - 正常路径不会触发
            pass
        finally:
            with self._group_locks_guard:
                if self._group_owner.get(gid) == me:
                    self._group_owner.pop(gid, None)

    # -- 换班加速窗口 -----------------------------------------------------
    def _close_awaiting(self, group_id: int, now: float | None = None) -> None:
        """关窗口并把这半段用掉的加速时长记进本班次预算。"""
        gid = int(group_id)
        with self._await_guard:
            win = self._awaiting.pop(gid, None)
            if win is None:
                return
            slot, opened_at, deadline = win
            spent = max(
                0.0, min(now if now is not None else time.time(), deadline) - opened_at
            )
            used_slot, used = self._await_used.get(gid, (slot, 0.0))
            if used_slot != slot:
                used = 0.0
            self._await_used[gid] = (slot, used + spent)

    def _clear_awaiting(self, group_id: int) -> None:
        self._close_awaiting(group_id)
        with self._await_guard:
            self._next_poll_at.pop(int(group_id), None)
            self._poll_step.pop(int(group_id), None)

    def _mark_awaiting(self, group_id: int, slot: str = "") -> None:
        """刚下发过一次开机/停机指令：接下来这段时间加密读状态。

        窗口从**下发那一刻**开始算，不是整段换班期。当班还在跑、待机还没下
        停机指令时不需要加速（那些轮次也没有指令在飞）。

        三重限制，缺一个就会让 10 秒轮询变成常态：
          1) 窗口不续期：已经在窗口里就不再往后推，最多 SHIFT_AWAIT_TTL 自动回落；
          2) 按班次记账：同一班次累计加速超过 SHIFT_AWAIT_BUDGET 就不再打开；
          3) 换班次才重置预算 —— 真正的新一轮换班值得一个完整的加速额度。
        """
        gid = int(group_id)
        slot = str(slot or "")
        now = time.time()
        with self._await_guard:
            win = self._awaiting.get(gid)
            if win is not None:
                if win[2] > now and win[0] == slot:
                    return  # 同一段窗口还在，不续期
                self._close_awaiting(gid, now)
            used_slot, used = self._await_used.get(gid, (slot, 0.0))
            if used_slot != slot:
                used = 0.0
                self._await_used[gid] = (slot, 0.0)
            if used >= settings.SHIFT_AWAIT_BUDGET:
                return  # 本班次的加速额度已用完，回落成日常巡检间隔
            self._awaiting[gid] = (slot, now, now + settings.SHIFT_AWAIT_TTL)

    def awaiting_groups(self) -> list[int]:
        """当前需要加速读取的组（顺手做过期清理）。"""
        now = time.time()
        with self._await_guard:
            expired = [gid for gid, win in self._awaiting.items() if win[2] <= now]
            for gid in expired:
                self._close_awaiting(gid, now)
            return list(self._awaiting)

    def reconcile_awaiting(self, only_ids: list[int] | None = None) -> None:
        """加速通道：只跑「有指令在飞」的那几组，只读状态、不查流量。

        和日常巡检走同一段 reconcile_group，判断逻辑一行没改 —— 只是把这组的
        闹钟从「巡检间隔」换成加速节拍。巡检周期参数完全不受影响。
        """
        group_ids = list(only_ids) if only_ids is not None else self.awaiting_groups()
        if not group_ids:
            return
        config = repo.get_settings()
        tz_name = config.get("timezone") or "Asia/Shanghai"
        now = dt.datetime.now(_timezone(tz_name))
        now_ts = now.timestamp()
        # 日常巡检被跳过的那几轮，这一组的流量读数就没人刷新了。加速轮本身不查
        # 流量（省 CDT 调用），所以每两个巡检周期让其中一轮顺手补读一次，
        # 免得超限判断一直用很久以前的读数。
        traffic_stale_after = max(120.0, float(_retry_interval()) * 2)
        for group_id in group_ids:
            group = repo.get_group(group_id)
            if group is None or not group.get("enabled"):
                self._clear_awaiting(group_id)
                continue
            if not self._group_lock(group_id):
                # 日常巡检（或用户手动操作）正好在跑这一组，让它跑完；10 秒后再来。
                continue
            try:
                stale = now_ts - self._traffic_checked.get(group_id, 0.0) >= traffic_stale_after
                self.reconcile_group(group, config, now, now_ts, fast=not stale)
            except Exception:  # noqa: BLE001
                log.exception("换班加速对账失败 group=%s", group_id)
            finally:
                self._group_unlock(group_id)

    # -- 总入口 -----------------------------------------------------------
    def reconcile_all(self) -> list[dict[str, Any]] | None:
        if not self._lock.acquire(blocking=False):
            log.debug("上一轮还没结束，跳过本次")
            # 返回 None 而不是空列表：「这一轮没跑」和「跑了但没事可做」必须能区分，
            # 否则手动点「立即对账」时接口会说「已触发」，实际什么都没发生。
            return None
        try:
            with aliyun.reconcile_cache():
                all_servers = repo.list_servers(decrypt_secret=True)
                if len(all_servers) >= 2:
                    aliyun.prefetch_instances(all_servers)
                return self._reconcile_all_inner()
        finally:
            self._lock.release()

    def _reconcile_all_inner(self) -> list[dict[str, Any]]:
        config = repo.get_settings()
        now = dt.datetime.now(_timezone(config.get("timezone") or "Asia/Shanghai"))
        now_ts = now.timestamp()

        grouped = self._grouped_server_ids()
        keepalive_ids = repo.keepalive_server_ids()
        results: list[dict[str, Any]] = []

        try:
            results.extend(self.reconcile_keepalives(config, now, grouped))
        except Exception as exc:  # noqa: BLE001
            log.exception("单机保活对账失败")
            repo.add_event(
                "error", messages.ev("单机保活同步异常"), aliyun.brief_error(exc), level="error"
            )

        try:
            results.extend(
                self.reconcile_idle_limits(config, now, grouped, keepalive_ids)
            )
        except Exception as exc:  # noqa: BLE001
            log.exception("闲散机器超限对账失败")
            repo.add_event(
                "error", messages.ev("闲散超限检查异常"), aliyun.brief_error(exc), level="error"
            )

        for group in repo.list_groups():
            group_id = int(group["id"])
            # 按组互斥：加速通道正好在推进这一组（刚下发过指令、等状态到位）时
            # 跳过它。只跳过这一组 —— 保活、闲散、其他组照常跑，日常巡检的
            # 周期参数一秒不变。抢不到锁说明这一组正在被推进，本来就不会漏。
            if not self._group_lock(group_id):
                log.debug("换班组 %s 正在加速对账中，本轮跳过", group_id)
                continue
            try:
                results.append(self.reconcile_group(group, config, now, now_ts))
            except Exception as exc:  # noqa: BLE001
                log.exception("换班组 %s 对账失败", group.get("id"))
                repo.add_event(
                    "error",
                    messages.ev("换班组同步异常", messages.obj_group(str(group.get('name') or ''))),
                    aliyun.brief_error(exc),
                    level="error",
                    group_id=int(group["id"]),
                )
                results.append({"group_id": group["id"], "error": str(exc)})
            finally:
                self._group_unlock(group_id)

        # 巡检告警收尾：机器被删或移出监控后不会再有恢复回调，
        # 统一在每轮末尾把这类「进行中」事件收掉，避免它永远转圈。
        # 判据是「还在库里」而不是「在换班组/保活里」：闲散机器这一轮也会
        # 读状态、也会建读取事件，只认换班组+保活的话，它的告警会被刚建好
        # 就当成孤儿关掉，每分钟开关一次。
        try:
            _close_orphan_read_errors(
                {int(server["id"]) for server in repo.list_servers()}
            )
        except Exception:  # noqa: BLE001
            log.exception("巡检告警收尾失败")
        return results

    def _grouped_server_ids(self) -> set[int]:
        """被自动化流程接管的机器：换班组 + 流量均衡组。

        只算**启用且能排出当班**的组（启用成员 ≥ 2）：组停用 / 只剩一台时，
        各自的引擎会直接 return，这些机器在这边必须交还给闲散检查，
        否则「组不管、保活让位、闲散也跳过」，一台在跑又超阈值的机器没人停。
        """
        ids: set[int] = set()
        for group in repo.list_groups():
            if not group.get("enabled"):
                continue
            members = active_members(group)
            if len(members) < 2:
                continue
            for member in members:
                ids.add(int(member["server_id"]))
        # 流量均衡组：以前漏了这一支，均衡组成员会被当成闲散机器，
        # 超阈值时由这边停机并推一条「超限停机（闲散手动）」，范围写错、通知也对不上。
        # 均衡组自己的超限处理（换人 / 熔断 / 停休息成员）在 balance.py 里。
        for group in repo.list_balance_groups():
            if not group.get("enabled"):
                continue
            members = [m for m in group.get("members") or [] if m.get("enabled")]
            if len(members) < 2:
                continue
            for member in members:
                ids.add(int(member["server_id"]))
        return ids

    # ==================================================================
    # 单机保活与闲散机器超限（委托至独立模块 app/keepalive.py 与 app/guard.py）
    # ==================================================================
    def reconcile_keepalives(
        self,
        config: dict[str, str],
        now: dt.datetime,
        grouped: set[int],
    ) -> list[dict[str, Any]]:
        return keepalive.reconcile_keepalives(
            config, now, grouped, refresh_fn=parallel_refresh
        )

    def _keepalive_rest(self, server: dict[str, Any], window_text: str) -> None:
        keepalive._keepalive_rest(server, window_text)

    def _limit_stop_server(
        self,
        server_id: int,
        server: dict[str, Any],
        config: dict[str, str],
        scope: str,
    ) -> bool:
        return guard.limit_stop_server(server_id, server, config, scope)

    def reconcile_idle_limits(
        self,
        config: dict[str, str],
        now: dt.datetime,
        grouped: set[int],
        keepalive_ids: set[int],
    ) -> list[dict[str, Any]]:
        return guard.reconcile_idle_limits(
            config, now, grouped, keepalive_ids, refresh_fn=parallel_refresh
        )

    # ==================================================================
    # 联合换班
    # ==================================================================
    def reconcile_group(
        self,
        group: dict[str, Any],
        config: dict[str, str],
        now: dt.datetime,
        now_ts: float,
        notify_enabled: bool = True,
        fast: bool = False,
    ) -> dict[str, Any]:
        # fast=True 只有加速通道会用：读状态但**不查流量**（沿用库里上一轮读数），
        # 省掉每次 2 台 × 1 次 CDT 查询。流量是 GB 级慢数据，差一两分钟不影响
        # 超限判断；而 CDT 接口正是最该省着打的那个。
        with_traffic = not fast
        group_id = int(group["id"])
        name = group.get("name") or f"#{group_id}"

        if not group.get("enabled"):
            # 停用组时把仍在转的事件收尾：否则保存停用后，最近事件里那条
            # 「换班进行中」会一直转圈，看不出是被停用中止的。
            _close_group_events(group_id, "换班组已停用，本节流程中止")
            self._clear_awaiting(group_id)
            return {"group_id": group_id, "skipped": "disabled"}

        # 时刻表模式需要知道时区
        group["_timezone"] = config.get("timezone") or "Asia/Shanghai"

        # 一月一轮：隔天 0 点先把「起不来代班」复位，再算当班。
        # 顺序不能反 —— actual_duty 会读 run.failover 覆盖当班，先算就还是代班那台。
        _reset_month_day_failover(group, group_id, now_ts)

        picked = actual_duty(group, now_ts)
        if picked is None:
            # 所有成员都停用 / 只剩一台：排不出当班，正在转的事件同样要收尾
            _close_group_events(group_id, "启用成员不足两台，排不出当班，流程中止")
            self._clear_awaiting(group_id)
            return {"group_id": group_id, "skipped": "成员不足两台"}
        duty_member, shift_start = picked
        slot_key = str(shift_start)
        run = repo.get_run(group_id, slot_key) or {}

        # manual 和 failover 是两个独立的含义：manual 是「人切的」，failover 是
        # 「流量超限自动转的」。当班覆盖已经由 actual_duty 统一处理，这里只读标志
        # 决定后续怎么描述这次换班（事件标题 / 报告标题 / 阶段）。
        manual_switch = bool(run.get("manual"))
        failed_over = bool(run.get("failover"))
        # 上一轮如果已经因「起不来」转过，这两项要从库里接着用：
        # 结算通知里「被接管账号」靠 failover_from 取，原因靠 failover_reason 说。
        failover_from = int(run.get("failover_from") or 0)
        failover_reason = str(run.get("failover_reason") or "")

        duty = repo.get_server(int(duty_member["server_id"]), decrypt_secret=True)
        if duty is None:
            self._clear_awaiting(group_id)
            return {"group_id": group_id, "skipped": "当班服务器已被删除"}

        others: list[dict[str, Any]] = []
        for member in active_members(group):
            if int(member["server_id"]) == int(duty_member["server_id"]):
                continue
            server = repo.get_server(int(member["server_id"]), decrypt_secret=True)
            if server is not None:
                others.append(server)
        if not others:
            self._clear_awaiting(group_id)
            return {"group_id": group_id, "skipped": "没有其他成员"}

        # 1) 并行读取全部成员实时状态
        #    加速轮（10 秒一次）**不写健康事件**：状态巡检的失败计数、升红阈值、
        #    以及事件里那句「每 N 秒重试」，都是按用户配的巡检间隔算的。10 秒
        #    一轮还照写的话，一次 30 秒的网络抖动就会把事件刷成 error，文案里
        #    写的重试频率也和实际对不上。健康统计交给日常巡检，加速轮只负责
        #    「读到预期状态就推进下一步」。
        refresh_errors = parallel_refresh([duty, *others], with_traffic=with_traffic)
        duty_exc = refresh_errors.get(int(duty["id"]))
        duty_error = str(duty_exc) if duty_exc is not None else ""
        healthy_others: list[dict[str, Any]] = []
        unreadable: set[int] = set()
        tz_name = config.get("timezone") or "Asia/Shanghai"
        for server in others:
            member_id = int(server["id"])
            member_label = str(server.get("label") or f"#{member_id}")
            exc = refresh_errors.get(member_id)
            if exc is None:
                healthy_others.append(server)
                if not fast:
                    _read_recovered(
                        server_id=member_id,
                        title=messages.ev("状态巡检已恢复", messages.obj_member(str(name), member_label)),
                        tz_name=tz_name,
                    )
            else:
                unreadable.add(member_id)
                if not fast:
                    _read_error(
                        server_id=member_id,
                        title=messages.ev("状态巡检异常", messages.obj_member(str(name), member_label)),
                        exc=exc,
                        group_id=group_id,
                        tz_name=tz_name,
                    )

        # 当班状态读不到：本轮不许凭库里的旧快照发指令。
        # 旧快照说「停着」而机器其实在跑，就会给运行中的实例发开机，阿里云回
        # IncorrectInstanceStatus，事件里冒出一条「当班启动失败」，看着像系统坏了；
        # 反过来旧快照说「跑着」而机器已经停了，就漏掉一次该有的拉起。
        # 读不到就等下一轮 —— 拿不到状态时「什么都不做」比「猜着做」安全。
        if duty_error:
            # 读不到状态，「等状态到位」这个前提已经不成立：关掉加速窗口回落成
            # 日常巡检节奏。不关的话故障期间每 10 秒重来一次，既刷接口又和事件里
            # 写的「每 N 秒重试」自相矛盾。
            self._clear_awaiting(group_id)
            if not fast:
                _read_error(
                    server_id=int(duty["id"]),
                    title=messages.ev("状态巡检异常", messages.obj_duty(str(name), str(duty.get('label') or ''))),
                    exc=duty_error,
                    group_id=group_id,
                    tz_name=tz_name,
                )
            return {"group_id": group_id, "state_unreadable": duty_error}
        if with_traffic:
            # 记下这一组真正读过流量的时刻，加速通道据此决定要不要补读一次
            self._traffic_checked[group_id] = now_ts
        if not fast:
            _read_recovered(
                server_id=int(duty["id"]),
                title=messages.ev("状态巡检已恢复", messages.obj_duty(str(name), str(duty.get('label') or ''))),
                tz_name=tz_name,
            )

        # 2) 当班超限（或处于探针临时锁）→ 找一台没超的接班；找不到就停机，绝不让超限的当班继续跑
        failover = False
        breaker = False
        breaker_reason = ""
        duty_held = guard.is_held(int(duty["id"]))
        duty_over = _over_threshold(duty) or duty_held
        if duty_over and group.get("failover_enabled") and not duty_error:
            candidates = [
                s
                for s in healthy_others
                if not guard.is_over_limit(s)
            ]
            # 无损模式下优先避开处于隔离期的异常机（若全员隔离则保底放行避免断服）
            if self._is_zero_downtime(group) and len(candidates) > 1:
                non_q = [s for s in candidates if not self._is_quarantined(int(s["id"]), now_ts)]
                if non_q:
                    candidates = non_q
            if candidates:
                replacement = min(candidates, key=lambda s: float(s.get("traffic_used") or 0))
                # 决策和结果写进同一条事件：这条先以「进行中」建出来，后续启动、
                # 停待机、DDNS 的每一步都往它里面追加，结算时改成「故障转移」。
                # 以前这里建的是一条 0 秒完成的决策事件，结算再建一条结果事件，
                # 一次转移在事件列表里留下两条标题几乎一样的记录。
                decision_event = repo.add_event(
                    "failover",
                    messages.ev("当班超限，故障转移", messages.obj_duty(str(name), str(duty.get('label') or ''))),
                    f"等待接管到位（{replacement.get('label')}）",
                    level="warning",
                    group_id=group_id,
                    server_id=int(replacement["id"]),
                    status="running",
                )
                # 摘要结算时会被改写成结论（当班 B / 待机 N 台），「谁烧超了、换给谁」
                # 这件事必须留在展开的步骤里，否则事件点开就只剩结果、没有原因。
                held_tag = "（探针预停机临时锁）" if duty_held and not _over_threshold(duty) else ""
                repo.add_event_progress(
                    decision_event,
                    f"当班 {duty.get('label')} 流量超限{held_tag}（{_used_gb(duty):.2f} GB / "
                    f"阈值 {float(duty.get('threshold_gb') or 0):g} GB），改由 "
                    f"{replacement.get('label')} 接班",
                )
                others = [s for s in others if int(s["id"]) != int(replacement["id"])]
                others.append(duty)
                failover_from = int(duty["id"])
                failover_reason = "traffic"
                duty = replacement
                failover = True
                # 和被接管者一起落库：结算通知里「被接管账号」按它取，
                # 多台都超限时才不会挑错人。
                #
                # 同时把这班次当成「开始切换」：新当班要开机、要等 IP、要停别人，
                # 这是一段新的换班过程，10 分钟超时也该从新当班重新算。
                repo.upsert_run(
                    group_id,
                    slot_key,
                    phase=PHASE_SWITCHING,
                    stage="",
                    event_id=decision_event,
                    started_at=int(time.time()),
                    failover_from=failover_from,
                    failover_reason=failover_reason,
                )
                # 本地 run 快照同步过来：下面 previously_settled 按它判断，
                # 还拿着旧的 settled 会把这次转移当成「已结算班次的恢复」，
                # 又开一条「当班自动拉起中」。
                run = repo.get_run(group_id, slot_key) or {}
            else:
                # 找不到替班的两种情形：其他成员都超了，或者其他成员状态读不到。
                # 两种都不该让已经超限的当班继续跑 —— 早先「读不到就保守维持当班」，
                # 等于让一台已经到阈值的机器接着烧流量，与「限流阈值」本身就矛盾了。
                # 一律按全局熔断处理：全部节省停机。
                breaker = True
                if not healthy_others:
                    breaker_reason = "其他成员状态巡检失败，无法确认可接班的成员"
                elif len(healthy_others) < len(others):
                    breaker_reason = "可读取的成员流量均已超限，其余成员状态巡检失败"
                else:
                    breaker_reason = "全部成员流量超限"

        if breaker:
            # 熔断/超限是「等外部条件（流量回落）」，不是等状态到位，不该加速：
            # 加速下去只会每 10 秒读一遍已经停稳的机器。
            self._clear_awaiting(group_id)
            return self._handle_breaker(
                group, config, now, slot_key, duty, others, notify_enabled, breaker_reason
            )

        if duty_over and not failover:
            self._clear_awaiting(group_id)
            return self._handle_limit_stop(group, config, now, slot_key, duty, others, notify_enabled)

        # 走到这里说明本班次既没熔断、当班也不超限（流量包重置 / 用户调高了阈值 /
        # 已换到另一台）。把这两个「这段已经报过」的标记清掉，否则本段之后再熔断、
        # 再超限时会被历史标记压住：事件照记，通知永远不发。
        repo.clear_flag(f"breaker:{group_id}:{slot_key}")
        repo.clear_flag(f"limit_stop:{group_id}:{slot_key}")

        # 抢占恢复跨多轮，用 flag 记住「这次是恢复而不是换班」（本地变量活不过一轮）；
        # event_id 是本班次正在进行的那条事件，后面「起不来」要复用它改成故障转移结论。
        recovery_flag = f"recovery:{group_id}:{slot_key}"
        event_id = int(run.get("event_id") or 0)

        # 2.5) 当班起不来 → 和「当班流量超限」走同一套故障转移。
        #      被抢占后拉不起来、或启动指令一直卡在中间态，超时后换一台顶这一班；
        #      否则整班空着只能等人工，与「只留一台在线」的目的相悖。
        #
        #      判死有两种口径，按状态分（都写在 README 的「流量保护」里）：
        #        - 确实没在跑（Stopped / 状态读不到）→ 按**次数**。试满
        #          DUTY_START_TRIES 次 start_instance 还起不来才换人。不能用墙钟：
        #          巡检间隔可配，180 秒在 30 秒间隔下是试 6 次、在 5 分钟间隔下是
        #          试 1 次，和「尝试 3 次无法拉起」对不上。
        #        - 正在起（Starting / Pending）→ 按**时间**。这一阶段不会再下发
        #          指令、次数不涨，只能靠宽限兜底；Windows 正常开机要 2–3 分钟，
        #          拿 180 秒去卡它等于把慢启动判成起不来，换完人还会把正在启动的
        #          原当班停机，白启动一次。这一段给 DUTY_START_GRACE（默认 480 秒，
        #          比 10 分钟的换班超时早一档，先转移再报警），真卡死照样转移。
        #
        #      计时/计次都用独立 flag 而不是 run.started_at：后者的语义是「本班次
        #      从什么时候开始处理」（换班超时按它算），不等同于「这次拉起多久了」。
        stall_flag = f"duty_stall:{group_id}:{slot_key}"
        tries_flag = f"duty_tries:{group_id}:{slot_key}"
        duty_now = str(duty.get("instance_status") or "")
        tries = repo.flag_value(tries_flag)
        stall_limit = (
            settings.DUTY_START_GRACE
            if duty_now in TRANSIENT_STATUS
            else settings.DUTY_STALL_SECONDS
        )
        stall = False
        if not failover and not manual_switch and duty_now != "Running":
            if repo.flag_age(stall_flag) < 0:
                # 第一次发现当班没在跑：先记时（中间态兜底要用），本轮照常拉起。
                repo.set_flag(stall_flag)
            if duty_now in TRANSIENT_STATUS:
                stall = repo.flag_age(stall_flag) >= stall_limit
            elif fast:
                # 加速轮（10 秒一轮）必须加墙钟下限：只看次数会在 30 秒内凑满
                # 3 次，一次状态同步稍慢就被判「起不来」，触发故障转移、连环
                # 换人。日常巡检轮不加这条 —— 间隔本来就是 30 秒以上，按次数的
                # 语义和改动前完全一致（把间隔调到 30 秒的用户不会被无谓推迟）。
                stall = (
                    tries >= settings.DUTY_START_TRIES
                    and repo.flag_age(stall_flag) >= settings.DUTY_STALL_SECONDS
                )
            else:
                stall = tries >= settings.DUTY_START_TRIES
            # 事件里说清「为什么判死」，两种口径说法不一样
            stall_reason = (
                f"已 {stall_limit} 秒未就绪"
                if duty_now in TRANSIENT_STATUS
                else f"已尝试 {tries} 次仍未能拉起"
            )
        else:
            # 当班已经在跑，或者这次是人手动切的（人盯着界面，系统别自作主张）
            repo.clear_flag(stall_flag)
            repo.clear_flag(tries_flag)
            stall_reason = ""

        if stall:
            if not group.get("failover_enabled"):
                # 组里关了「允许流量故障转移」：不替人做决定，但要留一条痕迹，
                # 否则用户只会看到「这台一直起不来」而不知道系统其实动过手。
                flag = f"stall_disabled:{group_id}:{slot_key}"
                if not repo.get_flag(flag):
                    repo.set_flag(flag)
                    repo.add_event(
                        "warning",
                        messages.ev("当班未就绪", messages.obj_duty(str(name), str(duty.get('label') or ''))),
                        f"保持等待（未启用故障转移） / {stall_reason}",
                        level="warning",
                        group_id=group_id,
                        server_id=int(duty["id"]),
                    )
            else:
                # 同一个班次里已经顶过班的不再重复挑，否则几台都起不来时会来回踢皮球。
                tried = {
                    int(s["id"])
                    for s in healthy_others
                    if repo.get_flag(f"failover_tried:{group_id}:{slot_key}:{int(s['id'])}")
                }
                candidates = [
                    s
                    for s in healthy_others
                    if int(s["id"]) not in tried and not guard.is_over_limit(s)
                ]
                if self._is_zero_downtime(group) and len(candidates) > 1:
                    non_q = [s for s in candidates if not self._is_quarantined(int(s["id"]), now_ts)]
                    if non_q:
                        candidates = non_q
                status_text = messages.STATUS_LABELS.get(
                    str(duty.get("instance_status") or ""), str(duty.get("instance_status") or "未知")
                )
                if candidates:
                    # 和流量超限挑人一致：优先流量用得最少的，接着省流量额度
                    replacement = min(candidates, key=lambda s: float(s.get("traffic_used") or 0))
                    repo.set_flag(f"failover_tried:{group_id}:{slot_key}:{int(duty['id'])}")
                    title = messages.ev(
                        "当班未就绪，故障转移",
                        messages.obj_duty(str(name), str(duty.get('label') or '')),
                    )
                    detail = f"等待接管到位（{replacement.get('label')}）"
                    if event_id:
                        # 本班次已经有一条在进行的事件（抢占恢复的「已自动拉起」，
                        # 或跨日复位后新建的「换班进行中」）。当班换人不是另开一件事，
                        # 而是同一件事的下一段：就地改题、继续往里记，结算时再统一
                        # 改成「故障转移（保活超时）」。—— 以前在这里 finish 掉、
                        # 另开一条，一次转移在事件列表里留下两条标题相近的记录。
                        repo.update_event(
                            event_id, title=title, detail=detail, kind="shift_failover"
                        )
                        repo.add_event_progress(
                            event_id,
                            f"{duty.get('label')}（{status_text}）{stall_reason}，"
                            f"改由 {replacement.get('label')} 接班",
                        )
                    else:
                        event_id = repo.add_event(
                            "shift_failover",
                            title,
                            detail,
                            level="warning",
                            group_id=group_id,
                            server_id=int(replacement["id"]),
                            status="running",
                        )
                    repo.clear_flag(recovery_flag)
                    others = [s for s in others if int(s["id"]) != int(replacement["id"])]
                    others.append(duty)
                    failover_from = int(duty["id"])
                    failover_reason = "stall"
                    duty = replacement
                    failover = True
                    repo.clear_flag(stall_flag)
                    # 次数归零：新当班要享有一份完整的「试 3 次」额度，
                    # 不清的话它一上来就继承原当班的 3 次，下一轮立刻又被判死。
                    repo.clear_flag(tries_flag)
                    # 当班换人等于开了一段新的换班过程：阶段回到切换中、计时与
                    # 10 分钟超时都从新当班重新算，但事件还是同一条（继续往下记）。
                    # 一月一轮额外记下「今天是哪一天代班的」，隔天 0 点靠它判断
                    # 该不该把班交回排班表；一天一轮段本来就短，用不到这个字段。
                    day_fields = (
                        {"duty_day": _day_key(group, now_ts)}
                        if is_month_cycle(group)
                        else {}
                    )
                    repo.upsert_run(
                        group_id,
                        slot_key,
                        phase=PHASE_SWITCHING,
                        stage="",
                        event_id=event_id,
                        started_at=int(time.time()),
                        failover=1,
                        failover_from=failover_from,
                        failover_reason=failover_reason,
                        **day_fields,
                    )
                    # 把本地的 run 快照同步过来：后面「previously_settled」按它判断，
                    # 还拿着旧的 settled 会再走一遍「恢复」分支，多记一条事件。
                    run = repo.get_run(group_id, slot_key) or {}
                    event_id = 0
                else:
                    flag = f"stall_nocand:{group_id}:{slot_key}"
                    if not repo.get_flag(flag):
                        repo.set_flag(flag)
                        repo.add_event(
                            "error",
                            messages.ev("当班未就绪，无成员接替", messages.obj_group(str(name))),
                            f"{duty.get('label')}（{status_text}）{stall_reason}，"
                            "其余成员要么流量也已超限，要么状态巡检失败",
                            level="error",
                            group_id=group_id,
                            server_id=int(duty["id"]),
                        )

        # 故障转移标志要在「启动当班」之前就确定并持久化，否则转移后下一轮会
        # 因为 run.failover 没写进去而重新判定超限、重复记「故障转移」事件。
        failover_flag = 1 if (failover or failed_over) else 0

        # 3) 保证当班运行 —— 只做「启动当班」，不碰非当班。
        #    整个换班过程（启动当班 → 停非当班 → DDNS）都记在同一条事件里：
        #    以前每一步都单开一条事件，界面上一轮换班会冒出三条互不相干的记录。
        previously_settled = (
            run.get("phase") in _SETTLED_LIKE_PHASES
            and int(run.get("duty_server_id") or 0) in (0, int(duty["id"]))
        )
        # 已经结算过的班次被打回 switching、又重新就绪时，本班次的换班事件早就
        # 收尾了。此时若按「没结算过」处理，就会新建一条「换班进行中」并在两秒后
        # 改成「换班完成」—— 事件里一条开关机步骤都没有，因为机器本来就都在位。
        # 实测触发场景：非换班时段网络抖了一下（成员状态巡检失败），恢复后凭空
        # 多出一条「换班完成」。所以这里除了看 phase，还看本班次事件是不是已收尾。
        settled_before = previously_settled
        if not settled_before and run.get("event_id"):
            previous_event = repo.get_event(int(run["event_id"]))
            settled_before = bool(
                previous_event
                and str(previous_event.get("status") or "") == "done"
                and str(previous_event.get("kind") or "") in _SETTLE_EVENT_KINDS
            )
        # 已结算的班次被打回 switching（比如待机确实被拉起来了、要重新停一遍），
        # 换班超时不能用建行时写死的 started_at —— 那可能是几天前，一算几千分钟、
        # 必报超时。打回时把锚点重置为当前时刻，之后仍按阈值正常计。
        restart_clock = {"started_at": int(now_ts)} if previously_settled else {}
        duty_status = str(duty.get("instance_status") or "")
        duty_not_running = duty_status not in ("Running",) and duty_status not in TRANSIENT_STATUS

        # 开机指令节流，**只在加速轮生效**：日常巡检每轮读的都是真实状态，
        # 读到 Stopped 就该重试（那正是「尝试 3 次」的语义），不能拿时间去猜。
        # 加速窗口 10 秒一轮才有必要拦一下，否则每轮砸一次 StartInstance。
        start_sent_key = f"start_sent:{group_id}:{slot_key}"
        if duty_not_running and fast:
            sent_age = repo.flag_age(start_sent_key)
            if 0 <= sent_age < settings.DUTY_START_RETRY_SECONDS:
                duty_status = "Starting"
                duty_not_running = False
                self._mark_awaiting(group_id, slot_key)

        if duty_not_running:
            if settled_before:
                # 已结算的班次里当班又不跑了（被抢占 / 被手动停掉）→ 单独记一条恢复事件。
                # 用 settled_before 而不是 phase：班次被网络抖动打回 switching 后，
                # 这一班依然算「结算过」，不该按新换班再开一条事件。
                # 这不是「换班」，不计换班超时：started_at 从这次拉起重新计时。
                repo.set_flag(recovery_flag)
                event_id = repo.add_event(
                    "recovery",
                    messages.ev("当班自动拉起中", messages.obj_duty(str(name), str(duty.get('label') or ''))),
                    # 概览只写「在等什么」，和单机保活的运行中事件同一套说法；
                    # 原来是什么状态放在展开的步骤里（检测到当班 X 未运行（Stopped））
                    "等待运行到位",
                    level="warning",
                    group_id=group_id,
                    server_id=int(duty["id"]),
                    status="running",
                )
                repo.add_event_progress(
                    event_id, f"检测到当班 {duty.get('label')} 未运行（{duty_status or '未知'}）"
                )
                repo.upsert_run(
                    group_id, slot_key, event_id=event_id, started_at=int(time.time())
                )
            else:
                event_id = self._shift_event(
                    group_id, slot_key, name, duty.get("label") or "", int(duty["id"])
                )

            # 记下这次下发的时刻，供上面的节流判断用。成败都记：节流按「两次尝试
            # 的间隔」算，下发失败后立刻重试只会白砸接口。必须 clear 再 set ——
            # bump_flag 只在首次写 created_at，刷新不了时间。
            repo.clear_flag(start_sent_key)
            repo.set_flag(start_sent_key)
            try:
                aliyun.start_instance(duty)
                repo.clear_flag(f"start_err:{group_id}:{slot_key}")
                # 指令已经在飞了：从这一刻起单独加密读状态，直到当班到位。
                self._mark_awaiting(group_id, slot_key)
                # 下发成功也得记一次尝试：StartInstance 返回 200 不等于机器起来了。
                # 库存不足回滚、欠费冻结、刚起来又被人抢占关机，这几种都是「接口成功、
                # 状态仍是 Stopped」，只在下发失败时计数的话 tries 永远停在 0，
                # 这一班就一直反复下发、永远判不死、也永远不会故障转移。
                repo.bump_flag(tries_flag)
                repo.add_event_progress(
                    event_id, f"已下发开机指令（当班 {duty.get('label')}）"
                )
                # 上一轮失败时概览写的是失败原因，这里开机成功就把它拨回「等待」，
                # 别让列表里刚发起的这次启动还挂着上次的「当班启动失败」。
                repo.update_event(event_id, detail="等待开机到位")
                duty_status = "Starting"
            except Exception as exc:  # noqa: BLE001
                # 记一次「尝试拉起」：判死只看次数，不看墙钟。但欠费/权限(auth)、
                # 限流(throttle) 这两类重试无解或属瞬时的失败不计入 —— 否则白烧
                # DUTY_START_TRIES 次尝试后触发无意义故障转移（换机同账号一样欠费）。
                kind = getattr(exc, "kind", "") or aliyun.classify_error(exc)
                if kind not in ("auth", "throttle"):
                    repo.bump_flag(tries_flag)
                flag = f"start_err:{group_id}:{slot_key}"
                if not repo.get_flag(flag):
                    repo.set_flag(flag)
                    repo.add_event(
                        "error",
                        messages.ev("当班启动失败", messages.obj_duty(str(name), str(duty.get('label') or ''))),
                        aliyun.brief_error(exc),
                        level="error",
                        group_id=group_id,
                        server_id=int(duty["id"]),
                    )
                # 启动失败不代表这场换班结束：下一轮还会再试。事件保持 running 别 finish、
                # 别把 event_id 清零，否则每轮巡检都会新开一条「换班进行中」，持续欠费 /
                # 库存不足时一小时就能堆出 60 条，把别的机器记录全挤掉。失败原因追加进
                # 进度（once 去重），概览改成失败态，点开能看到，收起也能一眼看出没起来。
                repo.update_event(event_id, detail=f"当班启动失败，等待重试：{_brief_exc(exc)}")
                repo.add_event_progress(event_id, f"当班启动失败：{_brief_exc(exc)}", once=True)
                repo.upsert_run(
                    group_id,
                    slot_key,
                    phase=PHASE_ERROR,
                    stage="",
                    event_id=event_id,
                    duty_server_id=int(duty["id"]),
                    standby_server_ids=_encode_ids(others),
                    failover=failover_flag,
                    note=str(exc)[:200],
                )
                # 「起不来」也算换班异常，得叫人 —— 以前这里直接 return，绕过了
                # 超时上报，而 error 事件本身不推通知（send_all 是唯一出口），
                # 于是欠费 / 库存不足时用户一条消息都收不到，只能自己翻事件。
                # 放到这里上报还顺带修掉一个怪现象：等了一小时才拉起来的那一轮，
                # 突然收到「已等待 60 分钟仍未就绪」——报警应该发生在等待期间。
                self._maybe_report_timeout(
                    group, config, now_ts, slot_key, shift_start, duty, others, notify_enabled
                )
                return {"group_id": group_id, "error": str(exc)}
        elif not settled_before:
            # 当班本来就在跑：先把本班次的换班事件建好，后续进度往里追加
            event_id = self._shift_event(
                    group_id, slot_key, name, duty.get("label") or "", int(duty["id"])
                )

        # 当班还在启动中（Starting/Pending），本轮不做任何停非当班的动作，等它 Running
        if duty_status in TRANSIENT_STATUS:
            repo.upsert_run(
                group_id,
                slot_key,
                phase=PHASE_SWITCHING,
                stage="starting_duty",
                event_id=event_id,
                duty_server_id=int(duty["id"]),
                standby_server_ids=_encode_ids(others),
                failover=failover_flag,
                attempts=int(run.get("attempts") or 0) + 1,
                **restart_clock,
            )
            self._maybe_report_timeout(
                group, config, now_ts, slot_key, shift_start, duty, others, notify_enabled
            )
            # 等当班起来这段最耗时间：保持加速读取，进程重启后也能靠状态自愈
            self._mark_awaiting(group_id, slot_key)
            return {"group_id": group_id, "slot": slot_key, "ready": False, "stage": "starting_duty"}

        # 4) 当班已 Running：先确认公网 IP（及绑定 AAAA 时的公网 IPv6）就绪。
        #    ECS 开机后 EIP / IPv6 绑定有几秒延迟，IP 没就绪就等下一轮，避免把空 IP 写进解析或双栈撕裂。
        ddns_enabled = config.get("ddns_enabled") == "1"
        has_ip = bool(str(duty.get("public_ip") or "").strip())
        need_v6 = ddns_enabled and dns.needs_ipv6(dns.TARGET_GROUP, group_id, int(duty["id"]))
        has_v6 = bool(str(duty.get("public_ipv6") or "").strip())
        v6_pending = False
        if need_v6 and not has_v6:
            v6_key = f"wait_v6:{group_id}:{slot_key}"
            v6_age = repo.flag_age(v6_key)
            if v6_age < 0:
                repo.set_flag(v6_key)
                v6_pending = True
            elif v6_age < IPV6_WAIT_TIMEOUT_SEC:
                v6_pending = True
            else:
                # 超过 60s 仍无公网 IPv6，不再无限阻塞 IPv4 切换，放行并在事件里留痕
                v6_pending = False
        elif need_v6 and has_v6:
            repo.clear_flag(f"wait_v6:{group_id}:{slot_key}")

        if ddns_enabled and (not has_ip or v6_pending):
            repo.upsert_run(
                group_id,
                slot_key,
                phase=PHASE_SWITCHING,
                stage="starting_duty",
                event_id=event_id,
                duty_server_id=int(duty["id"]),
                standby_server_ids=_encode_ids(others),
                failover=failover_flag,
                attempts=int(run.get("attempts") or 0) + 1,
                **restart_clock,
            )
            self._maybe_report_timeout(
                group, config, now_ts, slot_key, shift_start, duty, others, notify_enabled
            )
            # 等公网 IP / IPv6 就绪同样要加速，否则白等一轮巡检
            self._mark_awaiting(group_id, slot_key)
            if self._is_zero_downtime(group):
                self._schedule_next_poll(group_id, 3.0)
            return {
                "group_id": group_id,
                "slot": slot_key,
                "ready": False,
                "stage": "waiting_ipv6" if (has_ip and v6_pending) else "waiting_ip",
            }

        if not settled_before:
            repo.add_event_progress(event_id, f"当班 {duty.get('label')} 已开机", once=True)

        # 预热豁免集合：若已进入下一班的 Pre-Warm 窗口，豁免正在预热的下一班机不被 Step 5 误停；
        # 若回滚时显式保留了异常新机用于排障（keep_failed_running），同样豁免不被稳态巡检误停。
        exempt_ids: set[int] = set()
        prewarm_sid = int(run.get("prewarm_server_id") or 0)
        if prewarm_sid and prewarm_sid != int(duty["id"]):
            lead_sec = int(group.get("prewarm_sec") or 0)
            if self._is_zero_downtime(group) and lead_sec > 0 and upcoming_shift(group, now_ts, lead_sec + 60) is not None:
                exempt_ids.add(prewarm_sid)
        for srv_other in others:
            oid = int(srv_other["id"])
            if repo.get_flag(f"shift_keep_running:{group_id}:{slot_key}:{oid}"):
                exempt_ids.add(oid)

        # 无损换班流水线（pipeline_mode == "zero_downtime"）：
        # 先主动探活门禁 → 再原子并发切流 → 保留旧机热排空（前 60s Canary 自动热回滚）→ 优雅软停旧机
        if self._is_zero_downtime(group) and not settled_before:
            return self._reconcile_zero_downtime(
                group=group,
                config=config,
                now=now,
                now_ts=now_ts,
                slot_key=slot_key,
                shift_start=shift_start,
                run=run,
                duty=duty,
                others=others,
                unreadable=unreadable,
                exempt_ids=exempt_ids,
                event_id=event_id,
                failover_flag=failover_flag,
                failover=failover,
                failover_from=failover_from,
                failover_reason=failover_reason,
                manual_switch=manual_switch,
                notify_enabled=notify_enabled,
                fast=fast,
                restart_clock=restart_clock,
            )

        # 5) 停非当班（传统模式 / 已结算班次的稳态纠偏）。物理停机就算停好，不再重发。
        # 防断流护栏：短时间反复切排班或热回滚残留时，若某台运行中的非当班仍承接着当前 DDNS，
        # 必须先把 DNS 切回当班并确认成功后再停它（超限机例外，优先保护流量额度）。
        all_stopped = True
        ddns_hold_ids: set[int] = set()
        if (
            ddns_enabled
            and duty_status == "Running"
            and has_ip
            and (settled_before or self._is_zero_downtime(group))
        ):
            running_standbys = [
                s
                for s in others
                if int(s["id"]) not in exempt_ids
                and int(s["id"]) not in unreadable
                and not _is_stopped_any_mode(s)
                and s.get("instance_status") not in TRANSIENT_STATUS
            ]
            if running_standbys:
                bound_names = list(repo.dns_records_of(dns.TARGET_GROUP, group_id))
                for rec_name in repo.dns_records_of(dns.TARGET_SERVER, int(duty["id"])):
                    if rec_name not in bound_names:
                        bound_names.append(rec_name)
                duty_ips = {
                    ip
                    for ip in (
                        str(duty.get("public_ip") or "").strip(),
                        str(duty.get("public_ipv6") or "").strip(),
                    )
                    if ip
                }
                live_holders: dict[int, set[str]] = {}
                for rec_name in bound_names:
                    rec_row = repo.get_dns_record(rec_name) or {}
                    last_ip = str(rec_row.get("last_ip") or "").strip()
                    if not last_ip or last_ip in duty_ips:
                        continue
                    for sb in running_standbys:
                        sb_ips = {
                            ip
                            for ip in (
                                str(sb.get("public_ip") or "").strip(),
                                str(sb.get("public_ipv6") or "").strip(),
                            )
                            if ip
                        }
                        if last_ip in sb_ips:
                            live_holders.setdefault(int(sb["id"]), set()).add(rec_name)
                if live_holders:
                    pre_report = self._sync_ddns(
                        duty,
                        config,
                        dns.TARGET_GROUP,
                        group_id,
                        verify=True,
                    )
                    if dns.is_success(pre_report.status):
                        if event_id:
                            repo.add_event_progress(
                                event_id,
                                f"已先将 DDNS 切回当班 {duty.get('label')}（{pre_report.detail}），再停非当班",
                                once=True,
                            )
                    else:
                        for sb in running_standbys:
                            sb_id = int(sb["id"])
                            if sb_id in live_holders and not guard.is_over_limit(sb):
                                ddns_hold_ids.add(sb_id)
                        if ddns_hold_ids:
                            self._mark_awaiting(group_id, slot_key)
                            if event_id:
                                repo.add_event_progress(
                                    event_id,
                                    f"DDNS 切回当班暂未成功（{pre_report.status}），暂缓停非当班以避免断流",
                                    once=True,
                                )

        for server in others:
            if int(server["id"]) in exempt_ids:
                continue
            if int(server["id"]) in ddns_hold_ids:
                all_stopped = False
                continue
            if int(server["id"]) in unreadable:
                # 状态读不到的成员：不下发停机（不知道它现在是什么状态，重发也没用），
                # 但也不能算「已到位」—— 否则这一班会带着一台可能还在跑的机器结算。
                #
                # 例外：已经结算过的班次不因为「读不到」被打回换班中。结算是按
                # 「当班在跑 + 非当班都停着」确认过的，一次网络抖动推翻不了这个结论；
                # 打回反而会让恢复后凭空冒出一条零开关机的「换班完成」。真要是这台
                # 机器后来被拉起来了，下一轮读到 Running 时照样会停它。
                if not settled_before:
                    all_stopped = False
                continue
            if _is_stopped_any_mode(server):
                continue
            if server.get("instance_status") in TRANSIENT_STATUS:
                # 已在停机过程中，等它落地。
                # 例外：本班次里「起不来被换掉」的那台，卡在启动中不能再等 ——
                # 它已经不是当班了，等下去它真跑起来就是两台同时在线。
                stalled_out = (
                    failover_reason == "stall" and int(server["id"]) == failover_from
                )
                if not stalled_out:
                    all_stopped = False
                    continue
            # 停机指令节流，**只在加速轮生效**：接口成功但实例没停（被锁定 / 刚停
            # 又被拉起）时，10 秒一轮会变成 10 秒砸一次 StopInstance。日常巡检
            # 间隔本来就 ≥30 秒，读到 Running 照常发，语义和以前一致。
            stop_sent_key = f"stop_sent:{int(server['id'])}"
            if fast:
                sent_age = repo.flag_age(stop_sent_key)
                if 0 <= sent_age < settings.SHIFT_STOP_RETRY_SECONDS:
                    all_stopped = False
                    continue
            try:
                # 成败都记下发时刻：按「两次尝试的间隔」节流，失败后立刻重试只是白砸接口
                repo.clear_flag(stop_sent_key)
                repo.set_flag(stop_sent_key)
                stop_mode = stop_server_by_pref(server)
                repo.clear_flag(f"stop_err:{server['id']}")
                # 停机模式按实例设置走，事件里写实际生效的那个：选了节省停机但规格
                # 不支持会退化成普通停机，这里不写清就是在骗人。
                repo.add_event_progress(
                    event_id,
                    f"已下发停机指令（{server.get('label')}，{messages.mode_label(stop_mode)}）",
                )
                # 停机是一次性动作（之后状态变 Stopping，不会被重发），
                # 现在开始加速读它是否停稳，读到就立刻结算。
                self._mark_awaiting(group_id, slot_key)
            except Exception as exc:  # noqa: BLE001
                flag = f"stop_err:{server['id']}"
                if not repo.get_flag(flag):
                    repo.set_flag(flag)
                    repo.add_event(
                        "error",
                        messages.ev("非当班停机失败", messages.obj_member(str(name), str(server.get('label') or ''))),
                        aliyun.brief_error(exc),
                        level="error",
                        group_id=group_id,
                        server_id=int(server["id"]),
                    )
            all_stopped = False

        if all_stopped and not settled_before:
            repo.add_event_progress(event_id, f"非当班{messages.stop_tail(others)}", once=True)

        # 6) 全部实例状态确认到位之后才动 DDNS。
        #    以前是「当班一开机就同步」，非当班还在跑的时候域名已经指过去了；而且
        #    停机那一轮还会再同步一次，进度里冒出重复的「DDNS：✅ 已同步」这种没意义的一行。
        ddns_text = ""
        # 概览和通知是两套文案：status 给通知（短），brief 给事件概览（带「已更新 / IP 未变化」）。
        # 换班概览以前错用了 status，列表里就只剩「✅ 已同步」，和保活、手动开机不一致。
        ddns_brief = ""
        ddns_report: dns.DDNSReport | None = None
        ddns_ok = True
        if all_stopped:
            # 首次结算去 Cloudflare 查一次真实值（用户明确要求的时间点）；
            # 之后每轮结算仍走本地缓存，避免每分钟打一次读请求。
            ddns_report = self._sync_ddns(
                duty,
                config,
                dns.TARGET_GROUP,
                group_id,
                verify=not settled_before,
            )
            ddns_text = ddns_report.status
            ddns_brief = ddns_report.brief
            # DDNS 只有「已设置且已绑定」时才要求同步成功，否则不卡流程：
            #   - 未启用 / 未绑定（⏸ 开头）→ 跳过确认，不阻塞
            #   - 已绑定但同步失败（❌ / ⚠️ 开头）→ 本轮不算就绪，等下一轮重试
            # 换班组绑的域名和当班机器自己绑的域名都算：任何一条失败都要重试
            ddns_bound = bool(repo.dns_records_of(dns.TARGET_GROUP, group_id)) or bool(
                repo.dns_records_of(dns.TARGET_SERVER, int(duty["id"]))
            )
            # 一台机器可能挂着好几条域名，汇总文案「✅ 已同步 / ❌ 更新失败」开头也是 ✅，
            # 单看前缀会把「有一条没指过去」当成全部成功，于是事件打完成、通知照发。
            ddns_ok = (not ddns_enabled) or (not ddns_bound) or dns.is_success(ddns_text)
            if settled_before and not ddns_ok:
                # 已经结算过的班次不再因为 DDNS 失败被打回「换班中」：开机、停机
                # 都早就到位了，解析只是收尾动作。凭证过期这类问题会一直失败，
                # 打回 switching 会让徽章在「已就绪 / 换班中」之间来回跳，事件
                # 完成时间也被反复刷新；解析交给每分钟的 DNS 巡检重试（那边有
                # 自己的失败冷却与事件），换班这边只如实保留失败文案。
                ddns_ok = True

            # DDNS 失败不能无限期卡住结算：绑定记录被删、Token 过期这类配置问题
            # 重试到天亮也不会好，而每轮都「不算就绪」→ 10 分钟超时报告，看着像
            # 机器没切过去，实际早切好了。等满 _DDNS_WAIT_SECONDS 就照常往下走，
            # 失败原因仍在进度和报告里（ddns_text 带 ❌）。
            wait_key = f"ddns_wait:{group_id}:{slot_key}"
            if ddns_ok:
                repo.clear_flag(wait_key)
            else:
                waited = repo.flag_age(wait_key)
                if waited < 0:
                    repo.set_flag(wait_key)
                elif waited >= _DDNS_WAIT_SECONDS:
                    ddns_ok = True
                    repo.clear_flag(wait_key)
                    eid = repo.add_event(
                        "error",
                        messages.ev("DDNS 未同步，换班照常结算", messages.obj_group(str(name))),
                        f"已放行结算 / 等待 {_DDNS_WAIT_SECONDS // 60} 分钟仍未同步（{ddns_text}）",
                        level="warning",
                        group_id=group_id,
                    )
                    # 概览只陈述事实，排查建议放过程条目里，别让祈使句混进摘要。
                    repo.add_event_progress(
                        eid, "排查建议：检查记录名、Token 与 Zone"
                    )
            # 每班首次结算都写这一行：绑没绑域名、DDNS 开没开，详情里都要有
            # 「DDNS：…」。以前只在「开了 DDNS 且绑了域名」时才写，概览里明明写着
            # 「⏸ DDNS未绑定」，点开却找不到对应步骤，两处对不上。
            # 只会出现在首次结算（下面 settled_before 之后不再写），
            # 定时换班每分钟一轮也不会刷屏。
            if not settled_before:
                # 这一步要连「指到哪个 IP」一起写：域名从旧当班机换到新当班机，
                # 光一句「已同步」看不出变化，而且巡检有可能抢先同步过，当时的
                # 旧 IP 只能靠换班开始时存的快照还原。
                # 详情带前后 IP（来自 Cloudflare 实时值），概览由 report 给「已更新/未变化」。
                # 一条换班事件可能结算多轮：首次一定有这一行；之后只有这次真的改了
                # 才补，免得好几行「（IP 未变化）」把关键的前后对比挤走。
                text = f"DDNS：{ddns_report.detail}"
                existing = repo.get_event(event_id) or {}
                logged = any(
                    "DDNS：" in str(step.get("text") or "")
                    for step in (existing.get("progress") or [])
                )
                if not logged or any(r.changed for r in ddns_report.results):
                    # 跨轮可能先失败后成功，这里不用 once：文案变了就该补一条，
                    # 完全相同的相邻文案 add_event_progress 自己会吞掉。
                    repo.add_event_progress(event_id, text)

        # 机器已经全部到位、只差 DDNS 收尾时就不再加速：解析同步是慢操作，
        # 按日常巡检节奏重试即可，别把 Cloudflare 也拖进 10 秒一轮。
        if duty_status == "Running" and all_stopped:
            self._clear_awaiting(group_id)

        ready = duty_status == "Running" and all_stopped and (has_ip or not ddns_enabled) and ddns_ok

        # 抢占恢复用 flag 标记；恢复过程里某轮启动失败会把 phase 打成 error，
        # 下一轮 previously_settled 变 False，若不把恢复优先于「新换班」判断，
        # 好不容易拉起来的那条恢复事件会被误改题成「换班完成」。
        # 但也要排除故障转移 / 手动换班这两条同 slot 的结算路径，别让残留的恢复
        # 标记把一次真转移的结算误写成「当班已恢复运行」。
        recovered = (
            ready
            and bool(repo.get_flag(recovery_flag))
            and not failover_flag
            and not manual_switch
        )
        first_settle = ready and not settled_before and not recovered
        preserved_rollback = (
            ready
            and str(run.get("phase") or "") == PHASE_ROLLED_BACK
            and int(run.get("duty_server_id") or 0) == int(duty["id"])
            and not failover_flag
        )
        if not ready:
            phase = PHASE_SWITCHING
        elif failover_flag:
            # 真·流量超限转移优先：手动切的班次后续又超限，那也是故障转移
            phase = PHASE_FAILOVER
        elif preserved_rollback:
            # 回滚态进入稳态巡检时保留「已回滚」徽章与原回滚原因，不被误洗成 settled
            phase = PHASE_ROLLED_BACK
        else:
            # 手动切完也归「已完成」：徽章写「手动换班」会让人以为还在切，
            # 这次是人切的这件事，事件标题和报告标题里已经说清楚了。
            phase = PHASE_SETTLED
        stage = "" if ready else "stopping_standby"

        note_kwargs: dict[str, Any] = {"note": str(run.get("note") or "")} if preserved_rollback else {}
        repo.upsert_run(
            group_id,
            slot_key,
            phase=phase,
            stage=stage,
            event_id=event_id,
            duty_server_id=int(duty["id"]),
            standby_server_ids=_encode_ids(others),
            failover=failover_flag,
            attempts=int(run.get("attempts") or 0) + 1,
            **note_kwargs,
            **(restart_clock if not ready else {}),
        )

        summary: dict[str, Any] = {
            "group_id": group_id,
            "slot": slot_key,
            "duty": duty.get("label"),
            "mode": "manual" if manual_switch else ("failover" if failover_flag else "normal"),
            "ready": ready,
            "ddns": ddns_text,
        }

        if not ready:
            self._maybe_report_timeout(
                group, config, now_ts, slot_key, shift_start, duty, others, notify_enabled
            )
            return summary

        # 换班完成：确认全部到位，把同一条事件改写为最终标题并打上完成标志
        # （只在首次 settle 时做，之后每轮 reconcile 维持 settled 状态，不再重复追加、重复 finish）。
        # 复用「换班进行中」这条 running 事件而不是另开一条，这样事件全程耗时才是真实的换班过程。
        if first_settle and event_id:
            repo.add_event_progress(event_id, "全部状态确认完毕", once=True)
            # 标题按来源判：真故障转移 > 手动换班 > 新建换班组 > 普通换班。
            # 手动切班的事件从「手动换班进行中」一路走到「手动换班完成」，
            # 新建组的事件从头到尾都叫「新建换班组」，点进去能看到完整过程。
            if failover_flag:
                # 起不来那种在标题里带上原因：否则事件列表里跟「流量超限」长得一模一样，
                # 事后分不清这台是被抢了还是烧超了。
                # 原因写进结论里而不是套第二个括号：标题末尾的括号固定留给对象，
                # 「故障转移（保活超时）（换班组：X）」会变成两层括号。
                # 与创建时（「当班未就绪，故障转移」/「当班超限，故障转移」）同一套词：
                # 同一条事件从头到尾只有一个说法，事后不用在两句话之间对照。
                # 原因缺失（升级前留下的老 run）不做猜测，退回中性说法。
                if failover_reason == "stall":
                    label = "当班未就绪，故障转移"
                elif failover_reason == "traffic":
                    label = "当班超限，故障转移"
                else:
                    label = "故障转移"
                kind = "shift_failover"
            elif manual_switch:
                label, kind = "手动换班完成", "manual"
            elif str(run.get("origin") or "") == ORIGIN_NEW_GROUP:
                label, kind = "新建换班组", "group_new"
            else:
                label, kind = "换班完成", "shift_done"
            repo.update_event(
                event_id,
                title=messages.ev(label, messages.obj_group(str(name))),
                kind=kind,
            )
            repo.finish_event(event_id, "done")
            # 本班次的临时标记到此作废：粘性计时、候选黑名单、告警去重都只在这一班里有效，
            # 不清掉会随着班次累积（下一班 slot 不同本来就用不上，留着只是堆垃圾）。
            for prefix in (
                f"duty_stall:{group_id}:{slot_key}",
                f"duty_tries:{group_id}:{slot_key}",
                f"stall_nocand:{group_id}:{slot_key}",
                f"stall_disabled:{group_id}:{slot_key}",
                f"failover_tried:{group_id}:{slot_key}:",
            ):
                repo.clear_flags_like(prefix)

        # 抢占恢复：当班被拉起并重新就绪，收掉那条恢复事件。
        # flag 跨轮持久化，所以「这轮才拉起、下一轮才就绪」也能收尾。
        if recovered:
            repo.clear_flag(recovery_flag)
            if event_id:
                repo.add_event_progress(event_id, "当班已恢复运行", once=True)
                # 概览跟换班完成同一套：结果 + DDNS 那一段（未绑/未启用也写），
                # 以前只写「运行中」，详情里有 DDNS 行、概览里没有，两处对不上。
                repo.update_event(
                    event_id,
                    title=messages.ev(
                        "当班已恢复运行",
                        messages.obj_duty(str(name), str(duty.get('label') or '')),
                    ),
                    detail=(
                        f"运行中 / {ddns_brief}" if ddns_brief else "运行中"
                    ),
                    kind="recovery",
                )
                repo.finish_event(event_id, "done")

        if not notify_enabled:
            # 不发通知，但结算结论照样要写：新建换班组走的就是这条路
            # （notify_enabled=False 只摆状态、不推报告）。以前这里直接 return，
            # 事件的概览永远停在「等待当班 X 到位」这种过程句上，点开才知道
            # 这一班到底跑没跑起来。通知是加分项，事件是流水，不能混。
            if first_settle and event_id:
                self._record_settled(
                    group_id,
                    slot_key,
                    kind,
                    name,
                    duty,
                    others,
                    str(ddns_brief),
                    is_failover=failover_flag,
                    is_manual=manual_switch,
                )
            return summary

        # 全部确认（当班 Running + 非当班节省停机 + DDNS 已同步）后才发通知。
        # 手动换班同样走这条：报告标题带「(手动换班)」后缀，和自动换班、故障转移分开。
        if first_settle or failover:
            self._notify_settled(
                group, config, duty, others, ddns_text, failover_flag, slot_key,
                manual=manual_switch, shift_event_id=event_id, now_ts=now_ts,
                ddns_brief=ddns_brief,
            )
        elif recovered and config.get("notify_on_recovery") == "1":
            results = notify.send_all(
                config, messages.recovery(duty, ddns_text, group_name=name)
            )
            # 通知是流程的最后一步，写在事件最后，点开就能确认报告到底发出去没有
            notify.note_notify(event_id, results)

        return summary

    # -- 无损换班核心流水线（Readiness -> Cutover -> Canary/Drain -> Soft Stop） --
    def _reconcile_zero_downtime(
        self,
        *,
        group: dict[str, Any],
        config: dict[str, str],
        now: dt.datetime,
        now_ts: float,
        slot_key: str,
        shift_start: int,
        run: dict[str, Any],
        duty: dict[str, Any],
        others: list[dict[str, Any]],
        unreadable: set[int],
        exempt_ids: set[int],
        event_id: int,
        failover_flag: int,
        failover: bool,
        failover_from: int,
        failover_reason: str,
        manual_switch: bool,
        notify_enabled: bool,
        fast: bool,
        restart_clock: dict[str, Any],
    ) -> dict[str, Any]:
        group_id = int(group["id"])
        name = str(group.get("name") or f"#{group_id}")
        duty_id = int(duty["id"])
        ddns_enabled = config.get("ddns_enabled") == "1"
        is_urgent = bool(failover_flag and failover_reason in ("traffic", "stall"))

        # 确定原当班（热备/排空目标）：优先 run.prev_duty_id / failover_from，否则取运行中的非豁免旧机
        prev_duty_id = int(run.get("prev_duty_id") or failover_from or 0)
        if not prev_duty_id or prev_duty_id == duty_id:
            running_others = [
                s
                for s in others
                if int(s["id"]) not in exempt_ids
                and str(s.get("instance_status") or "") == "Running"
            ]
            if running_others:
                prev_duty_id = int(running_others[0]["id"])
        prev_srv = next((s for s in others if int(s["id"]) == prev_duty_id), None)

        # ---- 阶段 A：主动就绪门禁（Readiness Gate，切流前必须通过） ----
        readiness_ok_at = int(run.get("readiness_ok_at") or 0)
        cutover_at = int(run.get("cutover_at") or 0)
        if not cutover_at:
            need_probe = not readiness_ok_at or (now_ts - float(readiness_ok_at)) > 20.0
            if need_probe:
                passed, timed_out, probe_detail = self._check_readiness(
                    group,
                    duty,
                    group_id=group_id,
                    slot_key=slot_key,
                    now_ts=now_ts,
                    urgent=is_urgent,
                    stage_tag="cutover",
                )
                if not passed:
                    if timed_out:
                        # 探活门禁超时：若原当班仍在健康运行，立即中止切流并保持旧机 0 中断！
                        if (
                            prev_srv is not None
                            and str(prev_srv.get("instance_status") or "") == "Running"
                            and not guard.is_over_limit(prev_srv, now_ts=now_ts)
                        ):
                            return self._abort_before_cutover(
                                group=group,
                                config=config,
                                slot_key=slot_key,
                                now_ts=now_ts,
                                bad_new=duty,
                                keep_old=prev_srv,
                                event_id=event_id,
                                reason=f"新当班 {duty.get('label')} {probe_detail}",
                                notify_enabled=notify_enabled,
                            )
                        # 无热旧机兜底（例如紧急故障转移）：标异常并允许下一轮重试/切换其他候选
                        repo.add_event_progress(
                            event_id, f"新当班 {duty.get('label')} {probe_detail}", once=True
                        )
                        repo.upsert_run(
                            group_id,
                            slot_key,
                            phase=PHASE_ERROR,
                            stage="readiness_timeout",
                            event_id=event_id,
                            duty_server_id=duty_id,
                            standby_server_ids=_encode_ids(others),
                            failover=failover_flag,
                            note=probe_detail[:200],
                        )
                        self._clear_awaiting(group_id)
                        return {
                            "group_id": group_id,
                            "slot": slot_key,
                            "ready": False,
                            "stage": "readiness_timeout",
                            "error": probe_detail,
                        }
                    # 仍在连续探活中：绝不改 DNS、绝不停旧机
                    repo.upsert_run(
                        group_id,
                        slot_key,
                        phase=PHASE_SWITCHING,
                        stage="readiness_check",
                        event_id=event_id,
                        duty_server_id=duty_id,
                        standby_server_ids=_encode_ids(others),
                        prev_duty_id=prev_duty_id,
                        failover=failover_flag,
                        attempts=int(run.get("attempts") or 0) + 1,
                        **restart_clock,
                    )
                    self._mark_awaiting(group_id, slot_key)
                    self._schedule_next_poll(group_id, 2.0)
                    return {
                        "group_id": group_id,
                        "slot": slot_key,
                        "ready": False,
                        "stage": "readiness_check",
                        "detail": probe_detail,
                    }
                readiness_ok_at = int(now_ts)
                repo.add_event_progress(
                    event_id, f"就绪门禁通过：{duty.get('label')}（{probe_detail}）", once=True
                )

            # ---- 阶段 B：先原子并发切流（DNS Cutover FIRST，此时旧机保持热运行！） ----
            if not str(run.get("dns_before") or "").strip():
                repo.upsert_run(
                    group_id,
                    slot_key,
                    dns_before=dns_snapshot(group_id, duty_id),
                )
            ddns_report, ddns_ok, partial_rb = self._cutover_dns_zero_downtime(
                group, duty, config, slot_key=slot_key, verify=True
            )
            if not ddns_ok:
                wait_key = f"ddns_wait:{group_id}:{slot_key}"
                waited = repo.flag_age(wait_key)
                if waited < 0:
                    repo.set_flag(wait_key)
                    waited = 0
                rb_note = "（已自动回滚部分变更防裂脑）" if partial_rb else ""
                repo.add_event_progress(
                    event_id, f"切流等待重试：{ddns_report.status}{rb_note}", once=True
                )
                if waited < _DDNS_WAIT_SECONDS:
                    # 切流未成功前绝对不进入排空、绝对不停旧机！
                    repo.upsert_run(
                        group_id,
                        slot_key,
                        phase=PHASE_SWITCHING,
                        stage="cutover_dns",
                        event_id=event_id,
                        duty_server_id=duty_id,
                        standby_server_ids=_encode_ids(others),
                        prev_duty_id=prev_duty_id,
                        readiness_ok_at=readiness_ok_at,
                        failover=failover_flag,
                        attempts=int(run.get("attempts") or 0) + 1,
                    )
                    self._mark_awaiting(group_id, slot_key)
                    self._schedule_backoff(group_id, (2.0, 5.0, 10.0))
                    return {
                        "group_id": group_id,
                        "slot": slot_key,
                        "ready": False,
                        "stage": "cutover_dns",
                        "ddns": ddns_report.status,
                    }
                # 超过 _DDNS_WAIT_SECONDS 仍切流失败：若旧机安全在线则中止切班并停掉白起的新机
                repo.clear_flag(wait_key)
                if (
                    not is_urgent
                    and prev_srv is not None
                    and str(prev_srv.get("instance_status") or "") == "Running"
                    and not guard.is_over_limit(prev_srv, now_ts=now_ts)
                ):
                    return self._abort_before_cutover(
                        group=group,
                        config=config,
                        slot_key=slot_key,
                        now_ts=now_ts,
                        bad_new=duty,
                        keep_old=prev_srv,
                        event_id=event_id,
                        reason=f"DDNS 切流连续失败超时（{ddns_report.status}），已中止切班保持原当班",
                        notify_enabled=notify_enabled,
                    )
            else:
                repo.clear_flag(f"ddns_wait:{group_id}:{slot_key}")

            repo.add_event_progress(event_id, f"DDNS：{ddns_report.detail}", once=True)
            epoch = self._next_epoch(group_id)
            cutover_at = int(now_ts)

            # 持久化切流结果与有效 TTL，供后续排空与结算使用
            eff_ttl = max(10, int(ddns_report.effective_ttl or 60))
            dbmod.execute(
                "INSERT INTO flags(key, created_at, value) VALUES(?,?,?) "
                "ON CONFLICT(key) DO UPDATE SET created_at=excluded.created_at, value=excluded.value",
                (f"cutover_ttl:{group_id}:{slot_key}", cutover_at, eff_ttl),
            )
            # 缓存切流摘要供最终结算报告复用（无需排空完再重打一次 DNS API）
            repo.set_settings(
                {
                    f"_zdt_ddns_brief:{group_id}:{slot_key}": ddns_report.brief,
                    f"_zdt_ddns_status:{group_id}:{slot_key}": ddns_report.status,
                }
            )

            # 计算优雅排空时长（紧急超限压缩，抢占 stall 无需排空，计划换班用配置值）
            cfg_drain = max(0, int(group.get("drain_sec") if group.get("drain_sec") is not None else 120))
            if is_urgent and failover_reason == "stall":
                eff_drain = 0
            elif is_urgent and failover_reason == "traffic":
                old_critical = prev_srv is not None and (
                    guard.is_near_hard_limit(prev_srv, 0.98) or guard._over_threshold(prev_srv)
                )
                eff_drain = 0 if old_critical else min(15, cfg_drain)
            else:
                eff_drain = cfg_drain

            draining_candidates = [
                s
                for s in others
                if int(s["id"]) not in exempt_ids
                and str(s.get("instance_status") or "") == "Running"
            ]
            if draining_candidates and eff_drain > 0:
                drain_srv = (
                    prev_srv
                    if (prev_srv is not None and str(prev_srv.get("instance_status") or "") == "Running")
                    else draining_candidates[0]
                )
                drain_id = int(drain_srv["id"])
                drain_until = int(now_ts + eff_drain)
                with dbmod.transaction():
                    repo.upsert_run(
                        group_id,
                        slot_key,
                        phase=PHASE_DRAINING,
                        stage="draining_old",
                        event_id=event_id,
                        duty_server_id=duty_id,
                        standby_server_ids=_encode_ids(others),
                        prev_duty_id=drain_id,
                        draining_server_id=drain_id,
                        drain_until=drain_until,
                        epoch=epoch,
                        readiness_ok_at=readiness_ok_at,
                        cutover_at=cutover_at,
                        failover=failover_flag,
                        attempts=int(run.get("attempts") or 0) + 1,
                    )
                repo.add_event_progress(
                    event_id,
                    f"已切流至 {duty.get('label')}，旧机 {drain_srv.get('label')} 进入优雅排空（{eff_drain}s，保留热备可秒级回滚）",
                    once=True,
                )
                repo.update_event(
                    event_id,
                    detail=f"已切流至 {duty.get('label')} / 旧机排空中（{eff_drain}s）",
                )
                self._mark_awaiting(group_id, slot_key)
                self._schedule_next_poll(group_id, 2.0, reset_step=True)
                return {
                    "group_id": group_id,
                    "slot": slot_key,
                    "duty": duty.get("label"),
                    "ready": False,
                    "stage": "draining_old",
                    "drain_until": drain_until,
                    "ddns": ddns_report.status,
                }

            # 无需排空（drain_sec=0 或无运行中旧机）：直接落盘 cutover_at 并进入停旧机阶段
            repo.upsert_run(
                group_id,
                slot_key,
                phase=PHASE_SWITCHING,
                stage="stopping_standby",
                event_id=event_id,
                duty_server_id=duty_id,
                standby_server_ids=_encode_ids(others),
                prev_duty_id=prev_duty_id,
                draining_server_id=0,
                drain_until=0,
                epoch=epoch,
                readiness_ok_at=readiness_ok_at,
                cutover_at=cutover_at,
                failover=failover_flag,
            )
            run = repo.get_run(group_id, slot_key) or run

        # ---- 阶段 C：Canary 观察哨兵 + 优雅排空窗（DRAINING_OLD） ----
        draining_id = int(run.get("draining_server_id") or 0)
        drain_until = int(run.get("drain_until") or 0)
        if draining_id and drain_until > 0:
            drain_srv = next((s for s in others if int(s["id"]) == draining_id), None)
            if drain_srv is None or _is_stopped_any_mode(drain_srv):
                # 旧机已不在或已自然停机：直接结束排空
                repo.upsert_run(group_id, slot_key, draining_server_id=0, drain_until=0)
            else:
                # C1) 成本熔断最高优先级：排空期旧机一旦撞线或逼近 98% 红线，立刻打断排空强停止损
                if guard.is_over_limit(drain_srv, now_ts=now_ts) or guard.is_near_hard_limit(drain_srv, 0.98):
                    repo.add_event_progress(
                        event_id,
                        f"排空期旧机 {drain_srv.get('label')} 触发流量红线，立即打断排空并强停止损",
                        once=True,
                    )
                    self._flush_calibration(draining_id)
                    try:
                        mode = stop_server_by_pref(drain_srv, urgent=True)
                        repo.add_event_progress(
                            event_id,
                            f"已下发强制停机指令（{drain_srv.get('label')}，{messages.mode_label(mode)}）",
                        )
                    except Exception as exc:  # noqa: BLE001
                        log.warning("排空强停旧机失败 server=%s: %s", draining_id, exc)
                    repo.upsert_run(
                        group_id,
                        slot_key,
                        phase=PHASE_SWITCHING,
                        stage="stopping_standby",
                        draining_server_id=0,
                        drain_until=0,
                    )
                else:
                    # C2) Canary 哨兵（切流后前 60s 内持续盯新当班，连续 3 次失活自动秒级热回滚）
                    elapsed_since_cut = max(0.0, now_ts - float(cutover_at or now_ts))
                    in_canary = elapsed_since_cut <= CANARY_WINDOW_SEC
                    if in_canary and int(run.get("rollback_count") or 0) < 1:
                        canary_ok = str(duty.get("instance_status") or "") == "Running"
                        canary_detail = ""
                        if canary_ok and readiness.is_probe_enabled(group.get("health_check_json")):
                            records = self._group_cutover_records(group, duty_id)
                            res = readiness.probe_once(
                                str(duty.get("public_ip") or ""),
                                group.get("health_check_json"),
                                default_host=records[0] if records else "",
                            )
                            canary_ok = res.ok
                            canary_detail = res.detail
                        elif not canary_ok:
                            canary_detail = f"实例状态异常（{duty.get('instance_status') or '未知'}）"

                        cflag = f"canary_fail:{group_id}:{slot_key}"
                        if canary_ok:
                            repo.clear_flag(cflag)
                        else:
                            fails = repo.bump_flag(cflag)
                            if fails >= CANARY_FAIL_THRESHOLD:
                                repo.clear_flag(cflag)
                                return self._execute_hot_rollback(
                                    group=group,
                                    config=config,
                                    slot_key=slot_key,
                                    now_ts=now_ts,
                                    failed_new=duty,
                                    restore_old=drain_srv,
                                    event_id=event_id,
                                    reason=f"切流后观察期连续 {fails} 次异常（{canary_detail}），自动秒级热回滚",
                                    quarantine_minutes=QUARANTINE_DEFAULT_MINUTES,
                                    keep_failed_running=False,
                                    notify_enabled=notify_enabled,
                                )

                    # C3) 判断是否到期或满足探针空闲早退条件
                    total_drain = max(0, drain_until - cutover_at)
                    eff_ttl = max(10, repo.flag_value(f"cutover_ttl:{group_id}:{slot_key}") or 60)
                    min_drain = (
                        min(25, total_drain)
                        if eff_ttl <= 15
                        else max(min(30, total_drain), min(eff_ttl, total_drain))
                    )
                    early_exit = False
                    if elapsed_since_cut >= min_drain:
                        tel = self._get_telemetry(draining_id)
                        idle_key = f"drain_idle:{group_id}:{slot_key}"
                        if (
                            tel
                            and tel.get("online")
                            and int(tel.get("tcp") or 0) <= DRAIN_IDLE_TCP_MAX
                            and (float(tel.get("net_rx_bps") or 0.0) + float(tel.get("net_tx_bps") or 0.0))
                            <= DRAIN_IDLE_BPS_MAX
                        ):
                            idle_hits = repo.bump_flag(idle_key)
                            if idle_hits >= DRAIN_IDLE_TICKS_REQUIRED:
                                early_exit = True
                                repo.clear_flag(idle_key)
                                repo.add_event_progress(
                                    event_id,
                                    f"探针确认旧机 {drain_srv.get('label')} 已空闲（TCP≤{DRAIN_IDLE_TCP_MAX}），提前结束排空",
                                    once=True,
                                )
                        else:
                            repo.clear_flag(idle_key)

                    if now_ts < drain_until and not early_exit:
                        remain = max(1, int(drain_until - now_ts))
                        repo.update_event(
                            event_id,
                            detail=f"已切流至 {duty.get('label')} / 旧机排空剩余 {remain}s",
                        )
                        self._mark_awaiting(group_id, slot_key)
                        # Canary 期 2s 一探，之后 5s 查一次探针空闲
                        self._schedule_next_poll(group_id, 2.0 if in_canary else 5.0)
                        return {
                            "group_id": group_id,
                            "slot": slot_key,
                            "duty": duty.get("label"),
                            "ready": False,
                            "stage": "draining_old",
                            "drain_remaining": remain,
                        }

                    # 排空到期/早退：立即落盘旧机探针校准并解除排空锁，进入优雅软停
                    self._flush_calibration(draining_id)
                    repo.clear_flag(f"drain_idle:{group_id}:{slot_key}")
                    repo.clear_flag(f"canary_fail:{group_id}:{slot_key}")
                    repo.upsert_run(
                        group_id,
                        slot_key,
                        phase=PHASE_SWITCHING,
                        stage="stopping_standby",
                        draining_server_id=0,
                        drain_until=0,
                    )

        # ---- 阶段 D：优雅软停旧机并低频确认物理 Stopped ----
        all_stopped = True
        for server in others:
            sid = int(server["id"])
            if sid in exempt_ids:
                continue
            if sid in unreadable:
                all_stopped = False
                continue
            if _is_stopped_any_mode(server):
                continue
            if server.get("instance_status") in TRANSIENT_STATUS:
                stalled_out = failover_reason == "stall" and sid == failover_from
                if not stalled_out:
                    all_stopped = False
                    continue
            stop_sent_key = f"stop_sent:{sid}"
            if fast:
                sent_age = repo.flag_age(stop_sent_key)
                if 0 <= sent_age < settings.SHIFT_STOP_RETRY_SECONDS:
                    all_stopped = False
                    continue
            try:
                self._flush_calibration(sid)
                repo.clear_flag(stop_sent_key)
                repo.set_flag(stop_sent_key)
                over_now = guard.is_over_limit(server, now_ts=now_ts)
                # 常规排空停机强制优雅软停（ForceStop=False）；超限旧机仍按 urgent=True 强停
                stop_mode = stop_server_by_pref(
                    server, urgent=over_now, soft_graceful=not over_now
                )
                repo.clear_flag(f"stop_err:{sid}")
                repo.add_event_progress(
                    event_id,
                    f"已下发停机指令（{server.get('label')}，{messages.mode_label(stop_mode)}）",
                )
                self._mark_awaiting(group_id, slot_key)
                self._schedule_backoff(group_id, _STOP_BACKOFF_SEQ)
            except Exception as exc:  # noqa: BLE001
                flag = f"stop_err:{sid}"
                if not repo.get_flag(flag):
                    repo.set_flag(flag)
                    repo.add_event(
                        "error",
                        messages.ev("非当班停机失败", messages.obj_member(name, str(server.get("label") or ""))),
                        aliyun.brief_error(exc),
                        level="error",
                        group_id=group_id,
                        server_id=sid,
                    )
            all_stopped = False

        ddns_brief = repo.get_setting(f"_zdt_ddns_brief:{group_id}:{slot_key}", "") or dns.no_sync_report(config).brief
        ddns_text = repo.get_setting(f"_zdt_ddns_status:{group_id}:{slot_key}", "") or dns.no_sync_report(config).status

        if not all_stopped:
            repo.upsert_run(
                group_id,
                slot_key,
                phase=PHASE_SWITCHING,
                stage="stopping_standby",
                event_id=event_id,
                duty_server_id=duty_id,
                standby_server_ids=_encode_ids(others),
                failover=failover_flag,
                attempts=int(run.get("attempts") or 0) + 1,
            )
            self._mark_awaiting(group_id, slot_key)
            self._schedule_backoff(group_id, _STOP_BACKOFF_SEQ)
            return {
                "group_id": group_id,
                "slot": slot_key,
                "duty": duty.get("label"),
                "ready": False,
                "stage": "stopping_standby",
                "ddns": ddns_text,
            }

        # 全部旧机物理停稳 → 结算收尾
        self._clear_awaiting(group_id)
        repo.add_event_progress(event_id, f"非当班{messages.stop_tail(others)}", once=True)
        phase = PHASE_FAILOVER if failover_flag else PHASE_SETTLED
        repo.upsert_run(
            group_id,
            slot_key,
            phase=phase,
            stage="",
            event_id=event_id,
            duty_server_id=duty_id,
            standby_server_ids=_encode_ids(others),
            draining_server_id=0,
            drain_until=0,
            failover=failover_flag,
            attempts=int(run.get("attempts") or 0) + 1,
        )
        if event_id:
            repo.add_event_progress(event_id, "全部状态确认完毕", once=True)
            if failover_flag:
                label = (
                    "当班未就绪，故障转移"
                    if failover_reason == "stall"
                    else ("当班超限，故障转移" if failover_reason == "traffic" else "故障转移")
                )
                kind = "shift_failover"
            elif manual_switch:
                label, kind = "手动换班完成", "manual"
            elif str(run.get("origin") or "") == ORIGIN_NEW_GROUP:
                label, kind = "新建换班组", "group_new"
            else:
                label, kind = "换班完成", "shift_done"
            repo.update_event(
                event_id,
                title=messages.ev(label, messages.obj_group(name)),
                kind=kind,
            )
            repo.finish_event(event_id, "done")
            for prefix in (
                f"duty_stall:{group_id}:{slot_key}",
                f"duty_tries:{group_id}:{slot_key}",
                f"stall_nocand:{group_id}:{slot_key}",
                f"stall_disabled:{group_id}:{slot_key}",
                f"failover_tried:{group_id}:{slot_key}:",
                f"ready_ok:{group_id}:{slot_key}:",
                f"ready_since:{group_id}:{slot_key}:",
                f"canary_fail:{group_id}:{slot_key}",
                f"drain_idle:{group_id}:{slot_key}",
            ):
                repo.clear_flags_like(prefix)

        # 清理本班次临时 DDNS 文案缓存
        dbmod.execute(
            "DELETE FROM settings WHERE key IN (?,?)",
            (f"_zdt_ddns_brief:{group_id}:{slot_key}", f"_zdt_ddns_status:{group_id}:{slot_key}"),
        )

        if not notify_enabled:
            if event_id:
                self._record_settled(
                    group_id,
                    slot_key,
                    kind,
                    name,
                    duty,
                    others,
                    str(ddns_brief),
                    is_failover=bool(failover_flag),
                    is_manual=manual_switch,
                )
        else:
            self._notify_settled(
                group,
                config,
                duty,
                others,
                ddns_text,
                failover_flag,
                slot_key,
                manual=manual_switch,
                shift_event_id=event_id,
                now_ts=now_ts,
                ddns_brief=ddns_brief,
            )
        return {
            "group_id": group_id,
            "slot": slot_key,
            "duty": duty.get("label"),
            "mode": "manual" if manual_switch else ("failover" if failover_flag else "normal"),
            "ready": True,
            "ddns": ddns_text,
        }

    def _abort_before_cutover(
        self,
        *,
        group: dict[str, Any],
        config: dict[str, str],
        slot_key: str,
        now_ts: float,
        bad_new: dict[str, Any],
        keep_old: dict[str, Any],
        event_id: int,
        reason: str,
        notify_enabled: bool,
    ) -> dict[str, Any]:
        """切流前门禁失败：绝不改 DNS、保持原旧机运行（0s 中断）、停异常新机并写防震荡锁。"""
        group_id = int(group["id"])
        name = str(group.get("name") or f"#{group_id}")
        bad_id = int(bad_new["id"])
        old_id = int(keep_old["id"])
        self._quarantine_server(bad_id, QUARANTINE_DEFAULT_MINUTES, now_ts)
        repo.set_flag(f"shift_rollback_lock:{group_id}:{slot_key}")
        try:
            stop_server_by_pref(bad_new, urgent=False, soft_graceful=True)
        except Exception as exc:  # noqa: BLE001
            log.warning("中止切流后停异常新机失败 server=%s: %s", bad_id, exc)

        epoch = self._next_epoch(group_id)
        with dbmod.transaction():
            repo.upsert_run(
                group_id,
                slot_key,
                phase=PHASE_ROLLED_BACK,
                stage="",
                duty_server_id=old_id,
                prev_duty_id=bad_id,
                draining_server_id=0,
                drain_until=0,
                prewarm_server_id=0,
                epoch=epoch,
                rollback_count=1,
                note=reason[:200],
            )
        if event_id:
            repo.add_event_progress(event_id, f"{reason}；已中止切流并停掉新机，原当班 {keep_old.get('label')} 零中断继续运行")
            repo.update_event(
                event_id,
                title=messages.ev("切班中止，保持原当班", messages.obj_group(name)),
                detail=f"当班 {keep_old.get('label')}（0s 中断） / {reason}",
                level="warning",
                kind="rollback",
            )
            repo.finish_event(event_id, "done")
        if notify_enabled and config.get("notify_on_error") == "1":
            notify.send_all(
                config,
                notify.Message(
                    kind="error",
                    title=f"CDT 换班门禁拦截 · 换班组：{name}",
                    text=f"{reason}\n原当班 {keep_old.get('label')} 保持运行（0s 中断），异常机 {bad_new.get('label')} 已隔离 {QUARANTINE_DEFAULT_MINUTES} 分钟。",
                    html=f"<b>CDT 换班门禁拦截</b> · {name}<br>{reason}<br>原当班 <b>{keep_old.get('label')}</b> 保持运行（0s 中断）",
                ),
            )
        self._clear_awaiting(group_id)
        return {
            "group_id": group_id,
            "slot": slot_key,
            "duty": keep_old.get("label"),
            "ready": True,
            "rolled_back": True,
            "reason": reason,
        }

    def _execute_hot_rollback(
        self,
        *,
        group: dict[str, Any],
        config: dict[str, str],
        slot_key: str,
        now_ts: float,
        failed_new: dict[str, Any],
        restore_old: dict[str, Any],
        event_id: int,
        reason: str,
        quarantine_minutes: int,
        keep_failed_running: bool,
        notify_enabled: bool,
    ) -> dict[str, Any]:
        """排空期热回滚：1–3s 将 DNS 切回仍在运行的热旧机，隔离异常新机并锁定本班次防震荡。"""
        group_id = int(group["id"])
        name = str(group.get("name") or f"#{group_id}")
        bad_id = int(failed_new["id"])
        old_id = int(restore_old["id"])

        # 解除旧机可能存在的探针软锁（官方未超限时安全解锁）
        guard.clear_soft_hold_if_safe(restore_old, now_ts=now_ts)

        # 若旧机尚未在跑（如冷回滚），立刻下发开机
        old_running = str(restore_old.get("instance_status") or "") == "Running"
        if not old_running:
            try:
                aliyun.start_instance(restore_old)
            except Exception as exc:  # noqa: BLE001
                log.warning("回滚拉起旧机失败 server=%s: %s", old_id, exc)

        # 立即强刷 DNS 回旧机（有公网 IP 立刻切回，确认成功后再停异常新机以避免断流）
        ddns_text = ""
        ddns_ok = True
        if config.get("ddns_enabled") == "1" and str(restore_old.get("public_ip") or "").strip():
            rep, _, _ = self._cutover_dns_zero_downtime(
                group, restore_old, config, slot_key=slot_key, verify=True
            )
            ddns_text = rep.detail
            if self._group_cutover_records(group, old_id):
                ddns_ok = dns.is_success(rep.status)

        self._quarantine_server(bad_id, quarantine_minutes, now_ts)
        repo.set_flag(f"shift_rollback_lock:{group_id}:{slot_key}")
        epoch = self._next_epoch(group_id)
        cur_run = repo.get_run(group_id, slot_key) or {}
        rb_count = int(cur_run.get("rollback_count") or 0) + 1

        keep_key = f"shift_keep_running:{group_id}:{slot_key}:{bad_id}"
        if keep_failed_running:
            repo.set_flag(keep_key)
        else:
            repo.clear_flag(keep_key)
        if not keep_failed_running and old_running and (ddns_ok or guard.is_over_limit(failed_new)):
            try:
                self._flush_calibration(bad_id)
                stop_server_by_pref(failed_new, urgent=False, soft_graceful=True)
            except Exception as exc:  # noqa: BLE001
                log.warning("回滚后停异常新机失败 server=%s: %s", bad_id, exc)
        elif not keep_failed_running and old_running and not ddns_ok:
            log.warning(
                "回滚时 DDNS 切回失败，暂缓停机以避免断流 group=%s bad=%s", group_id, bad_id
            )

        extra_rb: dict[str, Any] = (
            {} if old_running else {"cutover_at": 0, "readiness_ok_at": 0}
        )
        with dbmod.transaction():
            repo.upsert_run(
                group_id,
                slot_key,
                phase=PHASE_ROLLED_BACK if old_running else PHASE_SWITCHING,
                stage="" if old_running else "starting_duty",
                duty_server_id=old_id,
                prev_duty_id=bad_id,
                draining_server_id=0,
                drain_until=0,
                prewarm_server_id=0,
                epoch=epoch,
                rollback_count=rb_count,
                manual=1 if reason.startswith("manual") else int(cur_run.get("manual") or 0),
                failover=0,
                note=reason[:200],
                **extra_rb,
            )

        summary_line = f"已回滚至 {restore_old.get('label')}（{'热回滚' if old_running else '正在开机恢复'}）"
        if ddns_text:
            summary_line += f" / DDNS：{ddns_text}"

        if event_id:
            repo.add_event_progress(event_id, f"触发回滚：{reason}")
            repo.add_event_progress(event_id, summary_line)
            repo.update_event(
                event_id,
                title=messages.ev("换班已自动回滚", messages.obj_group(name)),
                detail=summary_line,
                level="warning",
                kind="rollback",
            )
            repo.finish_event(event_id, "done")
        else:
            event_id = repo.add_event(
                "rollback",
                messages.ev("换班已回滚", messages.obj_group(name)),
                f"{summary_line}（{reason}）",
                level="warning",
                group_id=group_id,
                server_id=old_id,
                status="done",
            )

        if notify_enabled and config.get("notify_on_error") == "1":
            results = notify.send_all(
                config,
                notify.Message(
                    kind="error",
                    title=f"CDT 换班回滚告警 · 换班组：{name}",
                    text=f"原因：{reason}\n{summary_line}\n异常实例 {failed_new.get('label')} 已隔离 {quarantine_minutes} 分钟。",
                    html=f"<b>CDT 换班回滚告警</b> · {name}<br>原因：{reason}<br>{summary_line}",
                ),
            )
            notify.note_notify(event_id, results)

        if old_running and ddns_ok:
            self._clear_awaiting(group_id)
        elif old_running and not ddns_ok:
            self._mark_awaiting(group_id, slot_key)
            self._schedule_next_poll(group_id, 5.0, reset_step=True)
        else:
            self._mark_awaiting(group_id, slot_key)
            self._schedule_next_poll(group_id, 3.0, reset_step=True)
        return {
            "ok": True,
            "group_id": group_id,
            "slot": slot_key,
            "restored_server_id": old_id,
            "restored_label": restore_old.get("label") or "",
            "failed_server_id": bad_id,
            "hot_rollback": old_running,
            "ddns": ddns_text,
            "event_id": event_id,
            "reason": reason,
        }

    def rollback_group(
        self,
        group_id: int,
        *,
        target_server_id: int | None = None,
        quarantine_minutes: int = QUARANTINE_DEFAULT_MINUTES,
        keep_failed_running: bool = False,
        reason: str = "manual_rollback",
    ) -> dict[str, Any]:
        """原生原子一键回滚：在组锁内完成 DNS 回写 + 取消旧机停机/解锁拉起 + 隔离异常新机 + 防震荡锁。"""
        if not self._lock.acquire(timeout=30):
            raise ValueError("后台正在同步，请稍后再试")
        group_locked = False
        try:
            group = repo.get_group(group_id)
            if group is None:
                raise ValueError("换班组不存在")
            self._clear_awaiting(group_id)
            if not self._group_lock(group_id, timeout=_GROUP_LOCK_TIMEOUT):
                raise ValueError("该换班组正在后台同步，请稍后重试")
            group_locked = True

            config = repo.get_settings()
            tz_name = config.get("timezone") or "Asia/Shanghai"
            now = dt.datetime.now(_timezone(tz_name))
            now_ts = now.timestamp()
            group["_timezone"] = tz_name

            members = active_members(group)
            if len(members) < 2:
                raise ValueError("组内启用的成员不足两台，无法回滚")

            picked = actual_duty(group, now_ts)
            if picked is None:
                raise ValueError("无法确定当前当班成员")
            current_member, shift_start = picked
            slot_key = str(shift_start)
            cur_id = int(current_member["server_id"])
            run = repo.get_run(group_id, slot_key) or {}

            # 确定回滚目标：显式指定 > draining_server_id > prev_duty_id > 另一位成员
            want_id = int(target_server_id or 0)
            if not want_id:
                for cand in (
                    int(run.get("draining_server_id") or 0),
                    int(run.get("prev_duty_id") or 0),
                    int(run.get("failover_from") or 0),
                ):
                    if cand and cand != cur_id:
                        want_id = cand
                        break
            if not want_id:
                other_m = next((m for m in members if int(m["server_id"]) != cur_id), None)
                if other_m is not None:
                    want_id = int(other_m["server_id"])
            if not want_id or want_id == cur_id:
                raise ValueError("找不到可回滚的备用成员")

            cur_srv = repo.get_server(cur_id, decrypt_secret=True)
            tgt_srv = repo.get_server(want_id, decrypt_secret=True)
            if cur_srv is None or tgt_srv is None:
                raise ValueError("目标或当前实例不存在")

            # 实时刷新目标与当前状态（不查流量，保证秒级返回）
            try:
                guard.parallel_refresh([cur_srv, tgt_srv], with_traffic=False)
            except Exception:  # noqa: BLE001
                pass

            # 清理可能残留的旧运行中事件
            running_eid = int(run.get("event_id") or 0)
            ev = repo.get_event(running_eid) if running_eid else None
            use_eid = running_eid if (ev and str(ev.get("status") or "") == "running") else 0

            res = self._execute_hot_rollback(
                group=group,
                config=config,
                slot_key=slot_key,
                now_ts=now_ts,
                failed_new=cur_srv,
                restore_old=tgt_srv,
                event_id=use_eid,
                reason=str(reason or "manual_rollback"),
                quarantine_minutes=max(0, min(1440, int(quarantine_minutes))),
                keep_failed_running=bool(keep_failed_running),
                notify_enabled=True,
            )
            return res
        finally:
            if group_locked:
                self._group_unlock(group_id)
            self._lock.release()

    # -- 熔断 -------------------------------------------------------------
    def _handle_breaker(
        self,
        group: dict[str, Any],
        config: dict[str, str],
        now: dt.datetime,
        slot_key: str,
        duty: dict[str, Any],
        others: list[dict[str, Any]],
        notify_enabled: bool,
        reason: str = "",
    ) -> dict[str, Any]:
        group_id = int(group["id"])
        name = group.get("name")
        everyone = [duty, *others]
        # 为什么判熔断：其他成员都超了，或者根本读不到别人的状态。
        # 两者都必须停机，只是给用户看的说法不能一样 —— 读不到时我们并不知道
        # 别人用了多少流量，写成「N 台流量均已达到阈值」就是编造。
        why = reason or "全部成员流量超限"

        # 本班次若已有进行中的换班事件，熔断要把它关掉，否则前端永远转圈
        run = repo.get_run(group_id, slot_key) or {}
        _close_running_event(
            int(run.get("event_id") or 0), f"{why}，触发全局熔断"
        )

        for server in everyone:
            # 已经物理停机就不再下指令（含 Not-applicable，避免死循环）
            if _is_stopped_any_mode(server):
                continue
            server_id = int(server["id"])
            # 状态读不到的成员会一直「看起来在跑」：不加节流，每轮巡检都要重发一次
            # 停机指令、再刷一条失败事件。同一台 120 秒内只发一次。
            stamp = f"breaker_stop:{group_id}:{slot_key}:{server_id}"
            age = repo.flag_age(stamp)
            if 0 <= age < _BREAKER_STOP_COOLDOWN:
                continue
            try:
                stop_server_by_pref(server, urgent=True)
                repo.clear_flag(f"breaker_stop_err:{group_id}:{slot_key}:{server_id}")
            except Exception as exc:  # noqa: BLE001
                flag = f"breaker_stop_err:{group_id}:{slot_key}:{server_id}"
                if not repo.get_flag(flag):
                    repo.set_flag(flag)
                    repo.add_event(
                        "error",
                        messages.ev("熔断停机失败", messages.obj_member(str(name), str(server.get('label') or ''))),
                        aliyun.brief_error(exc),
                        level="error",
                        group_id=group_id,
                        server_id=server_id,
                    )
            finally:
                # 无论成败都重新计时，避免每轮都往阿里云打一次
                repo.clear_flag(stamp)
                repo.set_flag(stamp)

        repo.upsert_run(
            group_id,
            slot_key,
            phase=PHASE_BREAKER,
            event_id=0,
            duty_server_id=int(duty["id"]),
            standby_server_ids=_encode_ids(others),
            note=why,
        )

        flag = f"breaker:{group_id}:{slot_key}"
        if notify_enabled and config.get("notify_on_breaker") == "1" and not repo.get_flag(flag):
            # 全部成员物理停机到位才发通知。everyone 是 reconcile 开头 _refresh
            # 实时拉过的状态：本轮刚下发停机、实例可能还在 Stopping 中间态，
            # _all_stopped_any_mode 判定为 False，本轮不发，等下一轮 _refresh
            # 经 API 确认全部 Stopped 后再发，避免「指令下发≠状态到位」就误报。
            if _all_stopped_any_mode(everyone):
                results = notify.send_all(
                    config, messages.breaker(everyone, group_name=name, note=reason)
                )
                repo.set_flag(flag)
                event_id = repo.add_event(
                    "breaker",
                    messages.ev("全局熔断", messages.obj_group(str(name))),
                    f"{messages.stop_tail(everyone)}：{why}",
                    level="error",
                    group_id=group_id,
                )
                # 熔断是一条结论性事件，但用户点开要知道「凭什么说全停了」：
                # 逐台写实际状态与停机模式，最后一句给出确认口径。
                for member in everyone:
                    member_label = str(member.get("label") or f"#{member.get('id')}")
                    repo.add_event_progress(
                        event_id,
                        f"{member_label}：{messages.stop_phrase(member.get('stopped_mode'))}",
                    )
                repo.add_event_progress(event_id, "已确认全部停机，本轮未再下发指令")
                notify.note_notify(event_id, results)

        return {"group_id": group_id, "breaker": True}

    # -- 超限停机 ---------------------------------------------------------
    def _handle_limit_stop(
        self,
        group: dict[str, Any],
        config: dict[str, str],
        now: dt.datetime,
        slot_key: str,
        duty: dict[str, Any],
        others: list[dict[str, Any]],
        notify_enabled: bool,
    ) -> dict[str, Any]:
        group_id = int(group["id"])
        name = group.get("name")
        duty_status = str(duty.get("instance_status") or "")

        # 本班次若已有进行中的换班事件，超限停机要把它关掉，否则前端永远转圈
        run = repo.get_run(group_id, slot_key) or {}
        _close_running_event(int(run.get("event_id") or 0), "当班流量超限，触发超限停机")

        # 只有物理停机（Stopped 且 mode 合法）才算到位；否则（运行中/中间态）下指令
        if not _is_stopped_any_mode(duty):
            if duty_status not in TRANSIENT_STATUS:
                # 同一台机器 120 秒内只发一次指令、只记一条事件。
                # 以前每轮都发、每轮都记：指令被拒（IncorrectInstanceStatus）时
                # 「超限停机失败」一分钟一条，14 天保留期内能把「最近事件」刷满；
                # 指令成功了但状态迟迟不变时也一样刷。
                stamp = f"limit_stop_cmd:{group_id}:{slot_key}"
                age = repo.flag_age(stamp)
                if not (0 <= age < _BREAKER_STOP_COOLDOWN):
                    try:
                        mode = stop_server_by_pref(duty, urgent=True)
                        repo.clear_flag(f"limit_stop_err:{group_id}:{slot_key}")
                        event_flag = f"limit_stop_evt:{group_id}:{slot_key}"
                        if not repo.get_flag(event_flag):
                            repo.set_flag(event_flag)
                            event_id = repo.add_event(
                                "limit_stop",
                                messages.ev(
                                    f"当班流量超限，{messages.stop_phrase(mode)}",
                                    messages.obj_duty(str(name), str(duty.get('label') or '')),
                                ),
                                f"等待停机到位 / {_limit_usage(duty)}",
                                level="warning",
                                group_id=group_id,
                                server_id=int(duty["id"]),
                                status="running",
                                pending_status="Stopped",
                                pending_kind="limit_stop",
                            )
                            repo.add_event_progress(event_id, _limit_usage(duty))
                            repo.add_event_progress(event_id, f"已下发停机指令（{messages.mode_label(mode)}）")
                    except Exception as exc:  # noqa: BLE001
                        err_flag = f"limit_stop_err:{group_id}:{slot_key}"
                        if not repo.get_flag(err_flag):
                            repo.set_flag(err_flag)
                            repo.add_event(
                                "error",
                                messages.ev("当班流量超限停机失败", messages.obj_duty(str(name), str(duty.get('label') or ''))),
                                aliyun.brief_error(exc),
                                level="error",
                                group_id=group_id,
                                server_id=int(duty["id"]),
                            )
                    finally:
                        # 无论成败都重新计时，避免每轮都往阿里云打一次
                        repo.clear_flag(stamp)
                        repo.set_flag(stamp)
        else:
            # 已经停机到位：把本轮次的「已下发 / 失败 / 节流」标记清掉，
            # 这个班次之后再超限（重新开机后）还能正常记一条新事件。
            for prefix in ("limit_stop_evt", "limit_stop_err", "limit_stop_cmd"):
                repo.clear_flag(f"{prefix}:{group_id}:{slot_key}")
            flag = f"limit_stop:{group_id}:{slot_key}"
            if (
                notify_enabled
                and config.get("notify_on_limit_stop") == "1"
                and _is_stopped_any_mode(duty)
                and not repo.get_flag(flag)
            ):
                # duty 是 reconcile 开头 _refresh 实时拉过的状态，物理停机到位才发；
                # 不再用 repo.get_server 的旧快照覆盖，确保「API 确认到位」后才报告。
                results = notify.send_all(config, messages.limit_stop(duty, group_name=name))
                repo.set_flag(flag)
                # 报告算这条超限停机事件的最后一步（停机那条事件是上一轮记的）
                notify.note_notify(repo.latest_event_id("limit_stop", group_id), results)

        repo.upsert_run(
            group_id,
            slot_key,
            phase=PHASE_LIMIT_STOP,
            event_id=0,
            duty_server_id=int(duty["id"]),
            standby_server_ids=_encode_ids(others),
            note="当班流量超限且无法换班",
        )
        return {"group_id": group_id, "limit_stop": True}

    # -- 换班超时 ---------------------------------------------------------
    def _maybe_report_timeout(
        self,
        group: dict[str, Any],
        config: dict[str, str],
        now_ts: float,
        slot_key: str,
        shift_start: int,
        duty: dict[str, Any],
        others: list[dict[str, Any]],
        notify_enabled: bool,
    ) -> None:
        if not notify_enabled or config.get("notify_on_error") != "1":
            return
        # 手动换班也报：README 承诺「换班异常主动推给你」，手动换班起不来同样
        # 是换班异常。以前这里整段跳过，原因是时刻表模式的 slot 起点可能是几小时
        # 前、一算就误报超时；现在 manual_switch 会把 started_at 重置成点按钮的
        # 那一刻，按它算就是「这次手切等了多久」，不会误报。
        run = repo.get_run(group["id"], slot_key) or {}
        # 超时从「第一次开始处理这个班次」计时（run.started_at），而不是班次开始
        # 时刻。时刻表模式下 shift_start 是当天班次起点（如 18:00），容器在班次
        # 中途重启后第一次 reconcile 时 elapsed 已经很大，会被误判成超时。
        started_at = int(run.get("started_at") or shift_start)
        elapsed = (now_ts - started_at) / 60
        if elapsed < settings.SHIFT_TIMEOUT_MINUTES:
            return
        flag = f"timeout:{group['id']}:{slot_key}"
        if repo.get_flag(flag):
            return

        results = notify.send_all(
            config,
            messages.shift_error(
                duty,
                others,
                settings.SHIFT_TIMEOUT_MINUTES,
                group_name=group.get("name") or "",
                ddns_status=_ddns_state_of(int(group["id"]), int(duty.get("id") or 0)),
            ),
        )
        repo.set_flag(flag)
        event_id = repo.add_event(
            "error",
            messages.ev("换班超时", messages.obj_group(str(group.get('name') or ''))),
            f"已等待 {elapsed:.0f} 分钟仍未就绪",
            level="error",
            group_id=int(group["id"]),
        )
        notify.note_notify(event_id, results)

    # -- DDNS -------------------------------------------------------------
    def _sync_ddns(
        self,
        server: dict[str, Any],
        config: dict[str, str],
        kind: str,
        target_id: int,
        ip: str | None = None,
        verify: bool = False,
    ) -> dns.DDNSReport:
        """把「这台机器正在跑」写进它该占的记录，返回三种说法（详情/概览/通知）。

        同步的不止一条：
          - 目标自己绑的（换班组 → 该组绑的域名；单机 → 这台机器绑的域名）
          - 换班组当班时，还要把**这台机器自己**绑的域名一起指过来 ——
            一台机器可能既在换班组里、又单独挂了别的域名，开机了就该都指向它
        没绑任何记录时返回「⏸ 未绑定」。

        ip 由调用方从刚查到的实时状态传进来：`server` 往往是轮询开始前的数据库
        快照，实例停机时快照里的 public_ip 是空的，拿它去同步只会得到「IP 无效跳过」。

        verify=True 只给「刚换班/刚开机」那一次用：去 Cloudflare 查真实值再决定
        改不改。之后每轮结算仍走本地缓存，不会每分钟打一次读请求。
        """
        ip = str(ip or server.get("public_ip") or "")
        # DDNS 整个关着：统一写成「⏸ 未启用」，一条记录都不碰。走 sync_record
        # 虽然也会返回同一个状态，但会顺手把 last_status 覆盖成「未启用」——
        # DNS 页原本「✅ 已同步」的记录突然变灰，像是这边出了问题。
        if config.get("ddns_enabled") != "1":
            return dns.no_sync_report(config)
        names, results = dns.sync_target_full(
            kind, target_id, config, ip=ip, verify=verify
        )
        if kind == dns.TARGET_GROUP:
            own_names, own_results = dns.sync_target_full(
                dns.TARGET_SERVER, int(server.get("id") or 0), config, ip=ip, verify=verify
            )
            names = names + own_names
            results = results + own_results
        return dns.report(names, results)

    # -- 换班进行中的事件（动态化）----------------------------------------
    def _shift_event(
        self, group_id: int, slot_key: str, name: str, duty_label: str, duty_id: int = 0
    ) -> int:
        """取本班次「进行中」的换班事件 ID；没有就新建一条 running 事件。

        换班跨多轮 reconcile，这里用 shift_runs.event_id 记住事件，后续轮次
        追加进度（add_event_progress），最终 finish_event 打完成标志。
        """
        run = repo.get_run(group_id, slot_key) or {}
        event_id = int(run.get("event_id") or 0)
        if event_id:
            # 只复用还在转的那条。已经收尾的事件（组停用后重启、恢复事件已结算）
            # 再往上写，会把它改题成「换班完成」，时间戳还停在上一次。
            current = repo.get_event(event_id)
            if current and str(current.get("status") or "") == "running":
                return event_id
        self._close_superseded_group_state(
            group_id,
            {slot_key},
            reason=f"已被新班次取代（当班 {duty_label}）",
            group_name=str(name),
        )
        event_id = repo.add_event(
            "shift_done",
            messages.ev("换班进行中", messages.obj_group(str(name))),
            f"等待当班 {duty_label} 到位",
            level="info",
            group_id=group_id,
            status="running",
        )
        # 开工前记下各域名此刻指向哪，留作排查依据；事件里的「旧 → 新」以同步时
        # 从 Cloudflare 读到的实际值为准（见 dns.report），不依赖这份快照。
        repo.upsert_run(
            group_id,
            slot_key,
            event_id=event_id,
            dns_before=dns_snapshot(group_id, int(duty_id or 0)),
        )
        repo.add_event_progress(event_id, f"换班开始：当班 {duty_label}")
        return event_id

    # -- 结算通知 ---------------------------------------------------------
    def _notify_settled(
        self,
        group: dict[str, Any],
        config: dict[str, str],
        duty: dict[str, Any],
        others: list[dict[str, Any]],
        ddns_status: str,
        failover: int,
        slot_key: str,
        manual: bool = False,
        shift_event_id: int = 0,
        now_ts: float = 0.0,
        ddns_brief: str = "",
    ) -> None:
        # ddns_status 进通知（短），ddns_brief 进事件概览（带「已更新 / IP 未变化」）。
        # 没传 brief 的旧调用退回 status，概览不至于缺一段。
        ddns_brief = ddns_brief or str(ddns_status)
        group_id = int(group["id"])
        name = group.get("name") or ""
        is_failover = bool(failover)
        is_manual = bool(manual) and not is_failover
        kind = "shift_failover" if is_failover else "shift_done"
        # 换班完成 / 手动换班 / 临时换班共用同一个 slot，去重键必须分开，
        # 否则「已结算过又临时换班」时这条报告会被当成重复直接吞掉。
        #
        # 手动换班再细一层：同一个 slot 里可以连点好几次（切过去又切回来），
        # 用 slot 做键会让第二次起全被当成重复静默吞掉 —— 用户点了三次只收到
        # 一条报告。手动换班每次都会新建一条事件，就用事件 ID 做键。
        scope = "failover" if is_failover else ("manual" if is_manual else "settled")
        if is_manual and shift_event_id:
            flag = f"notify:{group_id}:manual:{shift_event_id}"
        elif is_failover and is_month_cycle(group):
            # 一月一轮按天代班：同一个段（slot）里每天都可能转移一次，去重键必须带上
            # 日期。否则 1 号那条发完，后面几天全被当成重复静默吞掉 —— 用户明确要的
            # 是「每天起不来都要有一条」，事件有、通知也得有。
            day = _day_key(group, float(now_ts or time.time()))
            flag = f"notify:{group_id}:{slot_key}:failover:{day}"
        else:
            flag = f"notify:{group_id}:{slot_key}:{scope}"
        if repo.get_flag(flag):
            # 通知已经发过、这次不再重发，但事件摘要还是要写 —— 否则同一个 slot 里
            # 第二次结算（典型：熔断停机后流量回落重新拉起）时，事件概览会永远停在
            # 「等待当班 X 到位」的过程句，点开才知道这一班到底跑没跑起来。
            self._record_settled(
                group_id,
                slot_key,
                kind,
                name,
                duty,
                others,
                str(ddns_brief),
                is_failover=is_failover,
                is_manual=is_manual,
            )
            return

        enabled_key = "notify_on_failover" if is_failover else "notify_on_shift"
        if config.get(enabled_key) != "1":
            # 通知开关只决定「发不发」，不决定「记不记」。以前这里直接 return，
            # 关掉通知后那条 running 事件就永远停在「正在启动当班 X」：界面看着像
            # 系统卡死，其实班早就换完了。
            repo.set_flag(flag)
            repo.clear_flag(f"timeout:{group_id}:{slot_key}")
            self._record_settled(
                group_id,
                slot_key,
                kind,
                name,
                duty,
                others,
                str(ddns_brief),
                is_failover=is_failover,
                is_manual=is_manual,
            )
            return

        if is_failover:
            # 被接管的那台按 run.failover_from 精确取。以前靠「谁超限」反推，
            # 保活超时场景下原当班根本没超限，会退化成「第一台」，
            # 把一台无关的成员写成被接管（通知里就是错的信息）。
            run = repo.get_run(group_id, slot_key) or {}
            from_id = int(run.get("failover_from") or 0)
            reason = str(run.get("failover_reason") or "")
            over = [server for server in others if int(server["id"]) == from_id] if from_id else []
            if not over:
                over = [server for server in others if _over_threshold(server)]
            if not over and others:
                over = [others[0]]
            # 按 id 比较，不要用内置 id()：后者比的是 dict 对象地址，一旦哪天
            # 有人 copy 一份 server 传进来，这里就会静默算错。
            over_ids = {int(server["id"]) for server in over}
            standby = [server for server in others if int(server["id"]) not in over_ids]
            message = messages.shift_failover(
                duty, over, standby, str(ddns_status), group_name=name, reason=reason
            )
        else:
            # 本班次如果先发过「换班异常」，成功时按脚本换标题；
            # 手动切班的报告标题带「(手动换班)」，与自动换班区分
            delayed = bool(repo.get_flag(f"timeout:{group_id}:{slot_key}"))
            period = _shift_span(group, duty, config, now_ts or None)
            message = messages.shift_done(
                duty,
                others,
                period,
                str(ddns_status),
                group_name=name,
                delayed=delayed,
                manual=is_manual,
            )
            if delayed:
                repo.clear_flag(f"timeout:{group_id}:{slot_key}")

        results = notify.send_all(config, message)
        repo.set_flag(flag)
        # 本班次已经结算，超时标记到此为止。以前只在上面 delayed 那条分支清，
        # 走故障转移结算时标记会留到下一班：这一班后来被打回 switching（待机被
        # 拉起来要重新停一遍）再超时，`_maybe_report_timeout` 一看到标记就直接
        # return —— 既不发通知也不记事件，等于彻底静默。
        repo.clear_flag(f"timeout:{group_id}:{slot_key}")
        self._record_settled(
            group_id,
            slot_key,
            kind,
            name,
            duty,
            others,
            str(ddns_brief),
            is_failover=is_failover,
            is_manual=is_manual,
            results=results,
        )

    def _record_settled(
        self,
        group_id: int,
        slot_key: str,
        kind: str,
        name: str,
        duty: dict[str, Any],
        others: list[dict[str, Any]],
        ddns_brief: str,
        *,
        is_failover: bool,
        is_manual: bool,
        results: list[Any] | None = None,
    ) -> dict[str, Any] | None:
        """把结算结论写进本班次那条事件：改写概览摘要，并把通知结果追加到最后一步。

        换班过程的那条 running 事件已经在 reconcile 里改题、finish 过了，这里只补
        摘要，不再另开一条 0 秒完成的 done 事件。results 为 None 表示这次没发通知
        （通知开关关着或调用方没发）—— 摘要照样写，事件是系统自己的流水。
        DDNS 这段用 brief（「✅ DDNS已同步（…）」），与保活、手动开机的概览一致；
        通知里仍用 status，保持短句。
        """
        # 三个字段并列，用逗号；「 / 」只留给「结论 / 细节」。
        detail = f"当班 {duty.get('label')}，待机 {len(others)} 台，{ddns_brief}"
        run = repo.get_run(group_id, slot_key) or {}
        run_event_id = int(run.get("event_id") or 0)
        if run_event_id:
            repo.update_event(run_event_id, detail=detail)
            # 报告是整条换班流程的最后一步：写进事件详情，事后能确认发没发出去
            if results is not None:
                notify.note_notify(run_event_id, results)
            return None

        # 兜底：理论上不会走到（_shift_event 一定先建了 running 事件），
        # 万一 run 里丢了 event_id，仍补一条结果事件，别让这次换班无迹可寻
        event_id = repo.add_event(
            kind,
            messages.ev(
                f"{'故障转移' if is_failover else ('手动换班完成' if is_manual else '换班完成')}",
                messages.obj_group(str(name)),
            ),
            detail,
            group_id=group_id,
            server_id=int(duty["id"]),
        )
        if results is not None:
            notify.note_notify(event_id, results)
        return event_id

    # ==================================================================
    # 换班组的建立与解散
    # ==================================================================
    def bootstrap_group(self, group_id: int) -> dict[str, Any]:
        """新建换班组后，立刻按排班表把组员摆到该有的状态。

        用户点「保存」时组员的真实状态往往和排班表对不上：该当班的停着，
        该休班的还在跑。这里马上对一次，顺序和自动换班完全一致 ——
        先开当班 → 等它 Running → 其余成员节省停机 → 状态全部到位后同步 DDNS。

        开机要几十秒，跨轮的等待交给后面的例行对账继续推进（run.event_id 已指向
        这条事件），所以一条「组名：新建换班组」事件能从「下发启动」一路追加到
        「全部状态确认完毕」，点进去就是完整过程。

        本班次不发结算通知：用户刚点完保存，不需要再收一份自己刚做过的事的报告。
        """
        if not self._lock.acquire(timeout=30):
            raise ValueError("后台正在同步，请稍后再试")
        try:
            group = repo.get_group(group_id)
            if group is None:
                raise ValueError("换班组不存在")
            name = group.get("name") or f"#{group_id}"
            config = repo.get_settings()
            group["_timezone"] = config.get("timezone") or "Asia/Shanghai"
            now = dt.datetime.now(_timezone(group["_timezone"]))
            now_ts = now.timestamp()

            if not group.get("enabled"):
                repo.add_event(
                    "group_new",
                    messages.ev("新建换班组", messages.obj_group(str(name))),
                    "换班组未启用，没有对组员下发任何启停指令",
                    group_id=group_id,
                )
                return {"group_id": group_id, "skipped": "disabled"}

            picked = actual_duty(group, now_ts)
            if picked is None:
                repo.add_event(
                    "group_new",
                    messages.ev("新建换班组", messages.obj_group(str(name))),
                    "启用成员不足两台，排不出当班，未下发任何启停指令",
                    group_id=group_id,
                )
                return {"group_id": group_id, "skipped": "成员不足两台"}

            duty_member, shift_start = picked
            slot_key = str(shift_start)
            duty = repo.get_server(int(duty_member["server_id"]), decrypt_secret=True)
            if duty is None:
                repo.add_event(
                    "group_new",
                    messages.ev("新建换班组", messages.obj_group(str(name))),
                    "排班表指定的当班服务器已被删除，未下发任何启停指令",
                    group_id=group_id,
                )
                return {"group_id": group_id, "skipped": "当班服务器已被删除"}

            others: list[dict[str, Any]] = []
            for member in active_members(group):
                if int(member["server_id"]) == int(duty_member["server_id"]):
                    continue
                server = repo.get_server(int(member["server_id"]), decrypt_secret=True)
                if server is not None:
                    others.append(server)

            slot_name = str(duty_member.get("slot_name") or "").strip()
            when = slot_name or "当前时刻"
            event_id = repo.add_event(
                "group_new",
                messages.ev("新建换班组", messages.obj_group(str(name))),
                f"等待当班 {duty.get('label')} 到位 / 其余 {len(others)} 台待停机",
                group_id=group_id,
                server_id=int(duty["id"]),
                status="running",
            )
            repo.add_event_progress(
                event_id, f"按排班表核对组员状态：{when} / 当班 {duty.get('label')}"
            )
            # 事件先挂进 run：这一轮之后的巡检沿用同一条事件追加进度，
            # origin 让结算时把标题固定成「新建换班组」，不改叫「换班完成」
            repo.upsert_run(
                group_id,
                slot_key,
                event_id=event_id,
                origin=ORIGIN_NEW_GROUP,
                phase=PHASE_SWITCHING,
                duty_server_id=int(duty["id"]),
                standby_server_ids=_encode_ids(others),
            )
            # 占掉本班次的换班通知去重键：新建组只摆状态，不推报告
            repo.set_flag(f"notify:{group_id}:{slot_key}:settled")

            # 逐台核对现状，把「符不符合排班表」写进事件里，
            # 用户不用等动作下发完就能看出哪几台要动
            mismatched = 0
            targets = [(duty, True)] + [(server, False) for server in others]
            for server, should_run in targets:
                label = server.get("label") or f"#{server.get('id')}"
                try:
                    guard._refresh(server)
                except Exception as exc:  # noqa: BLE001
                    mismatched += 1
                    repo.add_event_progress(
                        event_id, f"{label}：状态巡检失败（{_brief_exc(exc)}），交给下一轮同步重试"
                    )
                    continue
                status = str(server.get("instance_status") or "")
                suffix = messages.status_suffix(status, server.get("stopped_mode"))
                if should_run:
                    if status == "Running":
                        repo.add_event_progress(
                            event_id, f"当班 {label}：{status}{suffix}，符合排班表", once=True
                        )
                    else:
                        mismatched += 1
                        repo.add_event_progress(
                            event_id, f"当班 {label}：{status}{suffix}，需要开机", once=True
                        )
                elif _is_stopped_any_mode(server):
                    repo.add_event_progress(
                        event_id, f"{label}：{status}{suffix}，符合排班表", once=True
                    )
                else:
                    mismatched += 1
                    repo.add_event_progress(
                        event_id, f"{label}：{status}{suffix}，需要节省停机", once=True
                    )

            if not mismatched:
                repo.add_event_progress(
                    event_id, "组员状态已符合排班表，无需下发启停指令", once=True
                )

            # 交给换班流程真正下发指令：启动当班 → 停非当班 → DDNS → 结算。
            # 状态没到位（还在开机）时它只推进一轮就返回，事件保持 running，
            # 后面的例行对账接着走，过程一直追加在同一条事件上。
            #
            # 必须先拿组锁：加速通道（10 秒一轮）随时可能在推进同一组，两边都读到
            # 「当班没起来」就会各发一次开机。先把加速窗口收掉，再等正在跑的那轮结束。
            self._clear_awaiting(group_id)
            if not self._group_lock(group_id, timeout=_GROUP_LOCK_TIMEOUT):
                # 等到超时说明后台确实卡在这一组上：不并发下发指令，交给正在跑的
                # 那一轮继续推进（事件已经在里，进度不会丢）。
                return {"group_id": group_id, "event_id": event_id, "deferred": True}
            try:
                result = self.reconcile_group(group, config, now, now_ts, notify_enabled=False)
            finally:
                self._group_unlock(group_id)
            return {"group_id": group_id, "event_id": event_id, **result}
        finally:
            self._lock.release()

    def dissolve_group(self, group_id: int) -> dict[str, Any]:
        """解散换班组：组员保持当前状态，回到闲散手动。

        解散不是停机 —— 跑着的继续跑，停着的继续停着，全程不给实例下发任何
        启停指令，之后怎么用由用户手动决定。

        组员如果挂着单机保活，一并暂停：解散后它们不归任何流程管，被保活顺手
        拉起来就不叫「保持当前状态」了，也就不是「闲散手动」了。记录本身留着，
        需要的话在单机保活页一键开回来。
        """
        if not self._lock.acquire(timeout=30):
            raise ValueError("后台正在同步，请稍后再试")
        group_locked = False
        try:
            group = repo.get_group(group_id)
            if group is None:
                raise ValueError("换班组不存在")
            # 先拿组锁再动手：加速通道可能正拿着这一组的对象推进换班，若此刻把组
            # 删掉，它会在「解散不下发任何指令」的承诺外继续发停机/开机。收掉加速
            # 窗口 + 等那一轮结束，才能保证「保持原状」这句话是真的。
            self._clear_awaiting(group_id)
            if not self._group_lock(group_id, timeout=_GROUP_LOCK_TIMEOUT):
                raise ValueError("该换班组正在后台同步，请稍后重试")
            group_locked = True
            name = group.get("name") or f"#{group_id}"
            member_ids = [int(m["server_id"]) for m in (group.get("members") or [])]
            bound = repo.dns_records_of(dns.TARGET_GROUP, group_id)
            keepalives = {int(item["server_id"]): item for item in repo.list_keepalives()}

            # 概览同样带 DDNS 那一段：解散会把组绑的域名一起解掉，用户看列表
            # 那一行就该知道，不用点开才发现。
            detail = f"已解散 / {len(member_ids)} 台保持原状，未下发指令"
            if bound:
                detail += " / DDNS 绑定已解除"
            event_id = repo.add_event(
                "group_dissolve",
                messages.ev("解散换班组", messages.obj_group(str(name))),
                detail,
                group_id=0,  # 组马上就没了，事件别再挂到不存在的组上
                status="running",
            )

            for server_id in member_ids:
                server = repo.get_server(server_id, decrypt_secret=True)
                if server is None:
                    repo.add_event_progress(event_id, f"#{server_id}：服务器已被删除，跳过")
                    continue
                label = server.get("label") or f"#{server_id}"
                try:
                    guard._refresh(server)
                    status = str(server.get("instance_status") or "")
                    suffix = messages.status_suffix(status, server.get("stopped_mode"))
                    repo.add_event_progress(event_id, f"{label}：{status}{suffix}，保持不动")
                except Exception as exc:  # noqa: BLE001
                    repo.add_event_progress(
                        event_id, f"{label}：状态巡检失败（{_brief_exc(exc)}），保持不动"
                    )

                item = keepalives.get(server_id)
                if item is not None and item.get("enabled"):
                    repo.set_keepalive_enabled(int(item["id"]), False)
                    repo.add_event_progress(
                        event_id, f"{label}：单机保活已暂停，不会被自动拉起"
                    )

            # 该组可能正有换班事件在转圈：解散后没人再推进它，先把这类事件收掉，
            # 否则「最近事件」里会永远挂着一条进行中
            for row in dbmod.query(
                "SELECT id FROM events WHERE group_id=? AND status='running'", (group_id,)
            ):
                repo.add_event_progress(
                    int(row["id"]), "换班组已解散，本次换班流程中止"
                )
                repo.finish_event(int(row["id"]), "done", "换班组已解散，流程未走完")

            repo.delete_group(group_id)
            if bound:
                repo.add_event_progress(event_id, f"DDNS 绑定已解除：{'、'.join(bound)}")
            repo.add_event_progress(event_id, "组员均已回到闲散手动，可随时手动开关机")
            repo.finish_event(event_id, "done")
            return {"ok": True, "event_id": event_id, "servers": len(member_ids)}
        finally:
            if group_locked:
                self._group_unlock(group_id)
            self._lock.release()

    # -- 手动操作 ---------------------------------------------------------
    def manual_switch(
        self, group_id: int, *, target_server_id: int | None = None
    ) -> dict[str, Any]:
        """立即跳到下一台（或指定目标）当班。

        一天一轮的 hours 模式：把轮换起点 anchor_at 平移到目标班次的开头。
        按真实时钟决定当班的模式（固定时刻表、一月一轮）：anchor 不起作用，
        改走 shift_runs 的 manual/duty_server_id 覆盖 —— reconcile_group 会沿用
        这个手动指定，走完整流程后发报告。
        """
        # 和后台调度抢同一把锁：否则两边会同时给同一批实例下指令
        if not self._lock.acquire(timeout=30):
            raise ValueError("后台正在同步，请稍后再试")
        group_locked = False
        try:
            group = repo.get_group(group_id)
            if group is None:
                raise ValueError("换班组不存在")
            # 手动换班要改 run 并下发启停指令：先把加速窗口收掉、再拿住组锁，
            # 免得加速通道正在推进同一组时两条线各发一次开机/停机。
            self._clear_awaiting(group_id)
            if not self._group_lock(group_id, timeout=_GROUP_LOCK_TIMEOUT):
                raise ValueError("该换班组正在后台同步，请稍后重试")
            group_locked = True
            config = repo.get_settings()
            now = dt.datetime.now(_timezone(config.get("timezone") or "Asia/Shanghai"))
            now_ts = now.timestamp()

            members = active_members(group)
            if len(members) < 2:
                raise ValueError("组内启用的成员不足两台")

            if is_month_cycle(group) or _is_timetable_group(group):
                return self._finish_manual(
                    self._manual_switch_timetable(
                        group, config, now, now_ts, target_server_id=target_server_id
                    )
                )

            picked_now = actual_duty(group, now_ts)
            current_member = picked_now[0] if picked_now else members[0]

            size = len(members)
            if target_server_id:
                next_index = next(
                    (
                        idx
                        for idx, member in enumerate(members)
                        if int(member["server_id"]) == int(target_server_id)
                    ),
                    -1,
                )
                if next_index < 0:
                    raise ValueError("指定的目标实例不在该换班组启用成员中")
            else:
                current_index = next(
                    (
                        index
                        for index, member in enumerate(members)
                        if int(member["server_id"]) == int(current_member["server_id"])
                    ),
                    -1,
                )
                next_index = (current_index + 1) % size

            # 手动切向目标机时：安全清除探针预停机软锁与隔离锁（若官方 CDT 未超限）
            tgt_id = int(members[next_index]["server_id"])
            tgt_srv = repo.get_server(tgt_id)
            if tgt_srv is not None:
                guard.clear_soft_hold_if_safe(tgt_srv, now_ts=now_ts)
            self._clear_quarantine(tgt_id)

            # 「下一台」在一个周期里的累计起点；把 anchor 挪到 now - 该起点，
            # 此刻就正好落在下一班的开头。
            cum_before_next = sum(float(m["hours"]) for m in members[:next_index]) * 3600

            new_anchor = int(now_ts - cum_before_next)
            dbmod.execute(
                "UPDATE shift_groups SET anchor_at=? WHERE id=?", (new_anchor, group_id)
            )
            fresh = repo.get_group(group_id) or group
            picked = duty_at(fresh, now_ts)
            if picked is not None:
                slot_key = str(picked[1])
                repo.upsert_run(
                    group_id,
                    slot_key,
                    manual=1,
                    failover=0,
                    duty_server_id=int(picked[0]["server_id"]),
                    prev_duty_id=int(current_member["server_id"]),
                    draining_server_id=0,
                    drain_until=0,
                    readiness_ok_at=0,
                    cutover_at=0,
                    started_at=int(now_ts),
                )
                self._manual_event(
                    group_id, slot_key, group.get("name") or "", current_member, picked[0]
                )
            return self._finish_manual(self.reconcile_group(fresh, config, now, now_ts))
        finally:
            if group_locked:
                self._group_unlock(group_id)
            self._lock.release()

    def _finish_manual(self, result: dict[str, Any]) -> dict[str, Any]:
        """手动换班还没走完（多在等开机 / 等排空 / 等原当班停稳）时立刻唤醒加速线程。"""
        self._wake_shift()
        return result

    def _manual_event(
        self,
        group_id: int,
        slot_key: str,
        name: str,
        current: dict[str, Any],
        target: dict[str, Any],
    ) -> int:
        """开一条「手动换班」事件，并把 ID 记进本班次 run。

        整轮换班（确认成员状态 → 停原当班 → DDNS → 结算）都追加到这一条上，
        点进去就是完整流程；和自动换班「一次换班只留一条事件」保持一致。
        """
        from_label = current.get("label") or current.get("server_id")
        to_label = target.get("label") or target.get("server_id")
        # 上一次换班还没走完就又被点了一次：那条事件马上会被新事件顶掉
        # （run.event_id 被覆盖），界面上它就永远停在「进行中」转圈。
        # 先把它收掉并写明原因，别留一条转不完的假进度。
        # 新建组 / 故障转移 / 恢复这类事件同样会被顶掉，一并收尾。
        for stale in repo.running_events(group_id, _GROUP_EVENT_KINDS):
            stale_id = int(stale["id"])
            repo.add_event_progress(
                stale_id, f"已被新的手动换班取代（改为 {to_label}）"
            )
            if str(stale.get("kind") or "") in ("manual", "shift_done"):
                # 标题改成「已取消」之后，概览不能还停在「等待接管到位…」——
                # 那两行会自相矛盾（已经取消了还在等）。写清改成了谁。
                repo.update_event(
                    stale_id,
                    title=messages.ev("手动换班已取消", messages.obj_group(str(name))),
                    detail=f"已取消 / 改为 {to_label}",
                )
            repo.finish_event(stale_id, "done")
        event_id = repo.add_event(
            "manual",
            messages.ev("手动换班进行中", messages.obj_group(str(name))),
            f"等待接管到位（{to_label}，原当班 {from_label}）",
            level="info",
            group_id=group_id,
            status="running",
        )
        repo.add_event_progress(event_id, f"手动换班：{from_label} → {to_label}")
        # 切之前记下各域名的当前指向，留作排查依据（事件里的前后 IP 来自同步时
        # 从 Cloudflare 读到的真实值）
        repo.upsert_run(
            group_id,
            slot_key,
            event_id=event_id,
            dns_before=dns_snapshot(group_id, int(target.get("server_id") or 0)),
        )
        return event_id

    def _manual_switch_timetable(
        self,
        group: dict[str, Any],
        config: dict[str, str],
        now: dt.datetime,
        now_ts: float,
        *,
        target_server_id: int | None = None,
    ) -> dict[str, Any]:
        """按真实时钟决定当班的模式（固定时刻表 / 一月一轮）下的手动换班：
        把目标机写进本班次 run 的 duty_server_id，借 reconcile_group 的 manual 分支完成切换。"""
        group_id = int(group["id"])
        members = active_members(group)
        picked = actual_duty(group, now_ts)
        if picked is None:
            raise ValueError("组内启用的成员不足两台")
        current_member, shift_start = picked
        slot_key = str(shift_start)

        if target_server_id:
            next_member = next(
                (m for m in members if int(m["server_id"]) == int(target_server_id)),
                None,
            )
            if next_member is None:
                raise ValueError("指定的目标实例不在该换班组启用成员中")
        else:
            current_index = next(
                (i for i, m in enumerate(members) if int(m["server_id"]) == int(current_member["server_id"])),
                -1,
            )
            next_member = members[(current_index + 1) % len(members)] if current_index >= 0 else members[0]

        tgt_id = int(next_member["server_id"])
        tgt_srv = repo.get_server(tgt_id)
        if tgt_srv is not None:
            guard.clear_soft_hold_if_safe(tgt_srv, now_ts=now_ts)
        self._clear_quarantine(tgt_id)

        repo.upsert_run(
            group_id,
            slot_key,
            phase=PHASE_SWITCHING,
            stage="",
            duty_server_id=tgt_id,
            prev_duty_id=int(current_member["server_id"]),
            draining_server_id=0,
            drain_until=0,
            readiness_ok_at=0,
            cutover_at=0,
            failover=0,
            manual=1,
            started_at=int(now_ts),
        )
        # 只开一条事件，后面启动 / 停机 / DDNS / 结算全部追加到它上面
        self._manual_event(group_id, slot_key, group.get("name") or "", current_member, next_member)
        return self.reconcile_group(repo.get_group(group_id) or group, config, now, now_ts)

    def _group_of_server(self, server_id: int) -> int:
        """这台机器被哪个**启用**的换班组接管；没有就返回 0。

        手动开关机靠它拿组锁：托管中的机器必须和换班流程互斥，否则会出现
        「用户点开机、换班流程同一秒给它停机」这种反向指令同时飞的情况。
        """
        for group in repo.list_groups():
            if not group.get("enabled"):
                continue
            for member in group.get("members") or []:
                if member.get("enabled") and int(member["server_id"]) == server_id:
                    return int(group["id"])
        return 0

    def _managed_note(self, server_id: int) -> tuple[str, str, int]:
        """这台机器归谁管：返回（归属说明, 流程类型, 组 id）。闲散机器返回空串。

        说法按流程分开，因为「下一轮会不会被纠正」并不相同：
        换班组和保活每轮都对账，手动操作会被拉回；均衡组非当班不会被巡检纠正
        （评估点只比流量差值），只有它被换下来那一刻才按「下班后」设置处理。
        """
        for group in repo.list_groups():
            if not group.get("enabled"):
                continue
            for member in group.get("members") or []:
                if member.get("enabled") and int(member["server_id"]) == server_id:
                    return f"换班组「{group.get('name')}」", "shift", int(group["id"])
        for item in repo.list_keepalives():
            if int(item["server_id"]) == server_id and item.get("enabled"):
                return "单机保活", "keepalive", 0
        for group in repo.list_balance_groups():
            if not group.get("enabled"):
                continue
            hit = any(
                member.get("enabled") and int(member["server_id"]) == server_id
                for member in group.get("members") or []
            )
            if not hit:
                continue
            state = repo.get_balance_state(int(group["id"])) or {}
            if int(state.get("duty_server_id") or 0) == server_id:
                return f"均衡组「{group.get('name')}」（当班）", "balance_duty", int(group["id"])
            return f"均衡组「{group.get('name')}」（非当班）", "balance_off", int(group["id"])
        return "", "", 0

    def _managed_detail(self, note: str, mode: str) -> str:
        """把归属说明拼成「由谁托管、之后会怎样」，事件详情和接口提示共用。"""
        if not note:
            return ""
        if mode == "balance_off":
            # 评估点只比流量差值，不动开关机：手动开机不会被巡检打回，
            # 别写成「会被纠正」吓人
            return f"由{note}托管，汇总评估只比流量差值，不做启停纠正"
        if mode == "balance_duty":
            return f"由{note}托管，掉线会触发故障转移"
        return f"由{note}托管，下一轮同步会按流程纠正"

    def manual_action(self, server_id: int, action: str) -> dict[str, Any]:
        """手动开关机。闲散服务器（没编进任何自动化流程）可以随便用；
        托管中的机器也允许操作，返回的提示会说明这一台随后会不会被自动纠正。

        流程：下发指令 → 创建 running 事件 → 立即返回。实例状态由后台
        事件确认器每 5 秒轮询，到位后把事件标记为完成。
        """
        if action not in ("start", "stop"):
            raise ValueError("只支持 start / stop")
        server = repo.get_server(server_id, decrypt_secret=True)
        if server is None:
            raise ValueError("实例不存在")
        if not str(server.get("instance_id") or "").strip():
            raise ValueError("该实例尚未填写实例 ID，无法启停")

        label = "开机" if action == "start" else "停机"
        target_status = "Running" if action == "start" else "Stopped"
        note, managed_mode, managed_group_id = self._managed_note(server_id)
        hint = self._managed_detail(note, managed_mode)

        # 均衡组正在给新当班开机 / 切 DNS 的窗口里，手动启停会和那条在飞的指令
        # 打架（一边起一边停，最后状态谁也说不清）。等它这轮走完再操作。
        if managed_mode.startswith("balance") and managed_group_id:
            state = repo.get_balance_state(managed_group_id) or {}
            if str(state.get("phase") or "") in ("starting", "switching"):
                raise ValueError("该机器所在的均衡组正在切换，请稍后重试")

        # 幂等：同一台机器同一目标状态已有进行中的手动事件，直接返回，不再重复
        # 下发指令。否则快速连点会连发两次启停、产生多条转圈事件。
        if repo.pending_manual_exists(server_id, target_status):
            return {
                "status": "pending",
                "duplicate": True,
                "target_status": target_status,
                "managed_note": hint,
                "instance_status": server.get("instance_status") or "Unknown",
                "stopped_mode": server.get("stopped_mode") or "",
            }

        # 1) 下发指令。停机按实例设置里的停机模式（默认节省停机，不支持时退化普通停机）。
        #    手动操作也要和换班流程互斥：加速通道 10 秒一轮，撞上「刚停机又开机」
        #    就是两条反向指令同时飞。拿不到锁说明后台正推这一组，让用户等一下。
        group_id = self._group_of_server(server_id)
        group_locked = False
        if group_id:
            group_locked = self._group_lock(group_id, timeout=_GROUP_LOCK_TIMEOUT)
            if not group_locked:
                raise ValueError("该机器所在的换班组正在后台同步，请稍后重试")
        stop_mode = ""
        try:
            if action == "start":
                # 手动开机也不能绕过流量阈值：以前这里不判断，点一下就把一台已经到
                # 阈值的机器点起来，下一轮巡检才把它停掉 —— 中间那几十秒白烧的流量
                # 补不回来。先拉一次实时流量再判，库里的快照最多可能旧一分钟。
                try:
                    guard._refresh(server)
                except Exception:  # noqa: BLE001
                    # 读不到就按库里的旧值判断：宁可少拦一次，也别把人挡在门外
                    pass
                if _over_threshold(server):
                    raise ValueError(
                        f"已用 {_used_gb(server):.2f} GB，已达阈值 "
                        f"{float(server.get('threshold_gb') or 0):g} GB，不能开机；"
                        "请先调高阈值，或等流量包重置后再试"
                    )
                aliyun.start_instance(server)
            else:
                stop_mode = stop_server_by_pref(server)
        finally:
            if group_locked:
                self._group_unlock(group_id)

        # 2) 建 running 事件，交给后台确认器轮询确认，不在这里同步等状态。
        detail = f"等待{label}到位"
        if action == "stop" and stop_mode:
            # 写实际生效的模式：选了节省停机但规格不支持会退化成普通停机，
            # 事件里再写死「节省停机」就是骗人（账单照扣规格费）。
            detail += f"（{messages.mode_label(stop_mode)}）"
        if hint:
            detail += f" / {hint}"

        event_id = repo.add_event(
            "manual",
            messages.ev(f"手动{label}", messages.obj_server(str(server.get('label') or ''))),
            detail,
            level="info",
            server_id=server_id,
            status="running",
            pending_status=target_status,
            pending_kind="manual",
        )
        repo.add_event_progress(event_id, f"已下发{label}指令")

        # 3) 立即返回。卡片状态由确认器轮询到位后刷新。
        return {
            "status": "pending",
            "event_id": event_id,
            "target_status": target_status,
            "managed_note": hint,
            "instance_status": server.get("instance_status") or "Unknown",
            "stopped_mode": server.get("stopped_mode") or "",
        }

    def refresh(self, server_id: int) -> dict[str, Any]:
        server = repo.get_server(server_id, decrypt_secret=True)
        if server is None:
            raise ValueError("服务器不存在")
        guard._refresh(server)
        fresh = repo.get_server(server_id) or {}
        return {
            "traffic_used": fresh.get("traffic_used"),
            "instance_status": fresh.get("instance_status"),
            "stopped_mode": fresh.get("stopped_mode"),
            "public_ip": fresh.get("public_ip"),
        }

    # -- 日报 -------------------------------------------------------------
    def daily_report(self) -> bool:
        config = repo.get_settings()
        tz = _timezone(config.get("timezone") or "Asia/Shanghai")
        today = dt.datetime.now(tz).date().isoformat()
        flag = f"daily_report:{today}"
        if repo.get_flag(flag):
            return False

        servers = []
        for server in repo.list_servers(decrypt_secret=True):
            try:
                guard._refresh(server)
            except Exception:  # noqa: BLE001
                pass
            servers.append(repo.get_server(int(server["id"])) or server)
        if not servers:
            return False

        message = messages.daily_report(
            servers, dt.datetime.now(tz).strftime("%Y-%m-%d %H:%M")
        )
        results = notify.send_all(config, message)
        repo.set_flag(flag)
        event_id = repo.add_event("daily_report", messages.ev("每日简报已推送"), f"已推送 / {len(servers)} 台实例")
        notify.note_notify(event_id, results)
        return True


# --------------------------------------------------------------------------
# 工具
# --------------------------------------------------------------------------

# 时区、共享刷新与保活辅助已统一收口至 app/owners.py、app/guard.py 与 app/keepalive.py；
# 以下保留兼容别名，便于既有单测与换班引擎直接引用。
_timezone = owners._timezone
_TZ_CACHE = owners._TZ_CACHE
timezone_name = owners.timezone_name
_group_timezone = owners._group_timezone


def _encode_ids(servers: list[dict[str, Any]]) -> str:
    return json.dumps([int(s["id"]) for s in servers])


def _hours_of(group: dict[str, Any], server: dict[str, Any]) -> float:
    """这台机器在组里设的班次时长；读不到就按 12 小时，别让文案变成问号。"""
    for member in group.get("members") or []:
        if int(member.get("server_id") or 0) == int(server.get("id") or 0):
            return float(member.get("hours") or 12)
    return 12.0


def _member_of(group: dict[str, Any], server_id: int) -> dict[str, Any]:
    """按 server_id 找组成员；找不到返回空 dict。"""
    for member in group.get("members") or []:
        if int(member.get("server_id") or 0) == int(server_id):
            return member
    return {}


def _shift_span(
    group: dict[str, Any],
    duty: dict[str, Any],
    config: dict[str, str],
    now_ts: float | None = None,
) -> str:
    """当前班次文案：一月一轮写日期区间，一天一轮优先「班次名称（起–止）」。

    一月一轮按「今天是哪一段」写，不看当班是谁：手动换班 / 故障转移会把别的
    成员顶到这一段来，按当班成员去找他自己的排班段，10 月 5 号就会报出
    「10 月 16–31 日」，与今天的日期自相矛盾。当班是谁正文里已经写清楚了。
    """
    member = _member_of(group, int(duty.get("id") or 0))
    slot_name = member.get("slot_name") or ""
    if is_month_cycle(group):
        # 按月轮换没有小时边界，只报本段覆盖哪几天
        stamp = int(now_ts if now_ts is not None else time.time())
        now = dt.datetime.fromtimestamp(stamp, _timezone(_group_timezone(group)))
        for item, start_day, end_day in _month_layout(group, now.year, now.month):
            if start_day <= now.day <= end_day:
                # 段的名字属于「这一段」，不是当班那个人
                name = str(item.get("slot_name") or "").strip()
                span = f"{now.month} 月 {start_day}–{end_day} 日"
                return f"{name}（{span}）" if name else span
        return slot_name
    start = member.get("start_time") or ""
    end = member.get("end_time") or ""
    if slot_name or start or end:
        return messages.shift_period(slot_name, start, end)
    # 老 hours 累加模式：没有时刻表，退回「机名（N 小时）」式表达
    hours = float(member.get("hours") or _hours_of(group, duty))
    label = str(duty.get("label") or "")
    return f"{label}（{hours:g} 小时）"


def member_span_label(group: dict[str, Any], member: dict[str, Any], now_ts: float) -> str:
    """成员「这一班」在人眼里的写法，给界面用，不带班次名称。

    - 一月一轮 → `1–15 日`（本月这一段覆盖哪几天）
    - 固定时刻表 → `08:00–20:00`
    - 其余（老 hours 累加）→ 空串，界面自己退回「N 小时」

    界面三处（换班页成员行、轮换顺序、概览组卡片）都读这一个字段，
    免得前端各算一套，跟引擎排出来的段对不上。
    """
    if is_month_cycle(group):
        now = dt.datetime.fromtimestamp(now_ts, _timezone(_group_timezone(group)))
        target = int(member.get("server_id") or 0)
        for item, start_day, end_day in _month_layout(group, now.year, now.month):
            if int(item.get("server_id") or 0) == target:
                return f"{start_day}–{end_day} 日"
        return ""
    start = str(member.get("start_time") or "")
    end = str(member.get("end_time") or "")
    if start and end:
        # 复用通知那套写法：结束 00:00 显示成 24:00，不写「次日」
        return messages.shift_period("", start, end)
    return ""


_over_threshold = guard._over_threshold
_used_gb = guard._used_gb
_limit_usage = guard._limit_usage
_STOPPED_MODES = guard._STOPPED_MODES
_is_stopped_any_mode = guard._is_stopped_any_mode
stop_mode_of = guard.stop_mode_of
stop_server_by_pref = guard.stop_server_by_pref
_all_stopped_any_mode = guard._all_stopped_any_mode
_BILL_TZ = guard._BILL_TZ
_month_key = guard._month_key
_resolve_empty_traffic = guard._resolve_empty_traffic

_keepalive_retry_note = keepalive._keepalive_retry_note
_close_keepalive_event = keepalive._close_keepalive_event
_keepalive_one_shot = keepalive._keepalive_one_shot
_keepalive_pause_note = keepalive._keepalive_pause_note
_keepalive_pause_progress = keepalive._keepalive_pause_progress
_keepalive_rest_recovered = keepalive._keepalive_rest_recovered
_keepalive_rest_fail_note = keepalive._keepalive_rest_fail_note
_keepalive_resume_note = keepalive._keepalive_resume_note

_READ_ERROR_ESCALATE = guard._READ_ERROR_ESCALATE
_READ_ERROR_MILESTONES = guard._READ_ERROR_MILESTONES
_hms = guard._hms
_retry_interval = guard._retry_interval
_brief_exc = guard._brief_exc
_read_error = guard._read_error
_read_recovered = guard._read_recovered
_close_orphan_read_errors = guard._close_orphan_read_errors
_check_traffic_warn = guard._check_traffic_warn
parallel_refresh = guard.parallel_refresh
_refresh = guard._refresh

engine = Engine()
