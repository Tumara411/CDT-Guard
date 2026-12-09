import { Fragment, useEffect, useRef, useState } from 'react'
import {
  Activity,
  ArrowUpCircle,
  BellRing,
  Check,
  ChevronDown,
  ChevronUp,
  Cloud,
  Copy,
  DatabaseBackup,
  Download,
  ExternalLink,
  Github,
  Globe2,
  Info,
  KeyRound,
  LoaderCircle,
  Palette,
  Plus,
  RefreshCw,
  RotateCcw,
  Save,
  Send,
  ShieldCheck,
  SlidersHorizontal,
  Sparkles,
  Trash2,
  TriangleAlert,
  Upload,
  UserRound,
} from 'lucide-react'
import { SLOW_TIMEOUT_MS, api, del, post } from '../api'
import type {
  ApiTokenItem,
  ProbeSettings,
  ProbeTestResult,
  SceneMode,
  Settings,
  UpdateCheck,
  UpdateStatus,
} from '../types'
import { Badge, Segmented, Switch } from './ui'
import Time24Input from './Time24Input'

export type SettingsTab =
  | 'general'
  | 'account'
  | 'security'
  | 'notify'
  | 'ddns'
  | 'probe'
  | 'ops'
  | 'backup'
  | 'about'

type Props = {
  settings: Settings
  scene: SceneMode
  initialTab?: SettingsTab
  onSelectScene: (next: SceneMode) => void
  onSaved: (message: string) => void
  /** 有没有未保存的改动：父层据此在切页 / 退出登录前拦一下，别让草稿静默丢掉 */
  onDirtyChange?: (dirty: boolean) => void
}

type Tab = SettingsTab

const MONITOR_COMPOSE_SNIPPET = `services:
  monitor:
    image: ghcr.io/monitor-probe/monitor
    container_name: monitor
    restart: unless-stopped
    ports:
      - "28080:28080"   # 公网建议改为 127.0.0.1:28080:28080 并前置 HTTPS 反代
    environment:
      TZ: Asia/Shanghai
    volumes:
      - monitor-data:/data

volumes:
  monitor-data:`

const TIMEZONES = [
  'Asia/Shanghai',
  'Asia/Hong_Kong',
  'Asia/Taipei',
  'Asia/Singapore',
  'Asia/Tokyo',
  'UTC',
]

/** 统一 2 字视觉等宽、按「基础 / 集成 / 维护」3×3 分组排布 */
const TAB_GROUPS: { key: Tab; label: string; icon: typeof SlidersHorizontal }[][] = [
  [
    { key: 'general', label: '常规', icon: SlidersHorizontal },
    { key: 'account', label: '账号', icon: UserRound },
    { key: 'security', label: '安全', icon: ShieldCheck },
  ],
  [
    { key: 'notify', label: '通知', icon: BellRing },
    { key: 'ddns', label: 'DDNS', icon: Cloud },
    { key: 'probe', label: '探针', icon: Activity },
  ],
  [
    { key: 'ops', label: '运维', icon: Sparkles },
    { key: 'backup', label: '备份', icon: DatabaseBackup },
    { key: 'about', label: '关于', icon: Info },
  ],
]

const DEFAULT_PROBE: ProbeSettings = {
  enabled: false,
  url: '',
  auth_mode: 'none',
  password_configured: false,
  cookie_configured: false,
  headers_configured: false,
  poll_interval: '5',
  auto_match: true,
  burst_mbps: '0',
  burst_seconds: '60',
  assist_stop: false,
  adaptive_poll: false,
  ping_hours: '6',
}

const MATCH_MODE_TAG: Record<string, { label: string; tone: 'green' | 'blue' | 'amber' | 'gray' }> = {
  manual: { label: '手动绑定', tone: 'blue' },
  ip: { label: 'IP 匹配', tone: 'green' },
  name: { label: '名称匹配', tone: 'green' },
  disabled: { label: '已禁用', tone: 'gray' },
  manual_missing: { label: '节点缺失', tone: 'amber' },
  none: { label: '未匹配', tone: 'gray' },
}

/** 把接口拿到的设置整理成可编辑草稿：兼容老版本字段与空值 */
function makeDraft(settings: Settings): Settings {
  const draft = structuredClone(settings)
  // 老版本的响应里只有单条 record，补成数组，后面全按数组处理
  if (!Array.isArray(draft.ddns.records)) draft.ddns.records = []
  if (draft.ddns.records.length === 0 && draft.ddns.record) {
    draft.ddns.records = [draft.ddns.record]
  }
  // 1.2.6 及以前没有这个字段，补 0 让输入框保持受控
  if (!draft.reconcile_offset) draft.reconcile_offset = '0'
  if (draft.theme !== 'dark' && draft.theme !== 'light') draft.theme = 'system'
  if (draft.traffic_warn_pct === undefined) draft.traffic_warn_pct = '0'
  if (draft.force_stop_on_limit === undefined) draft.force_stop_on_limit = true
  if (draft.balance_warn_cny === undefined) draft.balance_warn_cny = '0'
  if (draft.balance_warn_usd === undefined) draft.balance_warn_usd = '0'
  if (draft.cost_warn_cny === undefined) draft.cost_warn_cny = '0'
  if (draft.cost_warn_usd === undefined) draft.cost_warn_usd = '0'
  if (draft.notify_on_warn === undefined) draft.notify_on_warn = true
  if (draft.ddns.ali_ak === undefined) draft.ddns.ali_ak = ''
  if (draft.ddns.auto_create === undefined) draft.ddns.auto_create = false
  if (draft.telegram.api_base === undefined) draft.telegram.api_base = ''
  if (!draft.bark) {
    draft.bark = {
      enabled: false,
      server: 'https://api.day.app',
      key_configured: false,
      group: 'CDT Guard',
      sound: '',
      level: 'auto',
      icon: '',
    }
  }
  if (!draft.probe) {
    draft.probe = { ...DEFAULT_PROBE }
  }
  return draft
}

/** 递归按 key 排序：只比内容不比顺序，避免「键序不同」被当成有改动 */
function sortKeys(value: unknown): unknown {
  if (Array.isArray(value)) return value.map(sortKeys)
  if (value && typeof value === 'object') {
    return Object.fromEntries(
      Object.entries(value as Record<string, unknown>)
        .sort(([a], [b]) => (a < b ? -1 : a > b ? 1 : 0))
        .map(([key, item]) => [key, sortKeys(item)]),
    )
  }
  return value
}

/** 表单快照：用来判断「改过没有」，和保存用的 payload 无关 */
function fingerprint(value: unknown): string {
  return JSON.stringify(sortKeys(value))
}

export default function SettingsView({
  settings,
  scene,
  initialTab,
  onSelectScene,
  onSaved,
  onDirtyChange,
}: Props) {
  const [tab, setTab] = useState<Tab>(initialTab ?? 'general')
  const [showNotifyPreview, setShowNotifyPreview] = useState(false)
  const [guideOpen, setGuideOpen] = useState(
    () => !(settings.probe?.enabled || settings.probe?.url?.trim()),
  )
  const [guideCopied, setGuideCopied] = useState(false)

  useEffect(() => {
    if (initialTab) setTab(initialTab)
  }, [initialTab])
  const [form, setForm] = useState(() => makeDraft(settings))
  const [error, setError] = useState('')
  const [busy, setBusy] = useState(false)
  const [testing, setTesting] = useState('')
  const [testResult, setTestResult] = useState('')
  const [probePreview, setProbePreview] = useState<ProbeTestResult | null>(null)
  const [newUsername, setNewUsername] = useState(settings.admin_username ?? '')
  const [newPassword, setNewPassword] = useState('')

  // 判断「改过没有」的基线：后端最近一次返回的设置 / 用户名
  const baseline = useRef<string | null>(null)
  const baselineUser = useRef(settings.admin_username ?? '')
  // 回调每轮渲染都是新的内联函数，放进依赖会让 effect 反复触发，用 ref 兜住
  const dirtyNotify = useRef(onDirtyChange)
  dirtyNotify.current = onDirtyChange

  // 设置被后台刷新（如保存后重新拉取）时，草稿跟着走，避免显示过期值
  useEffect(() => {
    const draft = makeDraft(settings)
    // 基线 = 后端当前的样子；保存成功后会 loadAll，settings 引用一变这里就重设，
    // 于是 dirty 自动回落到 false
    baseline.current = fingerprint(draft)
    baselineUser.current = settings.admin_username ?? ''
    setForm(draft)
    setNewUsername(settings.admin_username ?? '')
    dirtyNotify.current?.(false)
  }, [settings])

  // 只依赖草稿本身：settings 变更那一轮 form 还是旧值，把 settings 放进依赖会
  // 先报一次「有改动」再改回 false，切页拦一下的窗口期里可能误弹
  useEffect(() => {
    if (baseline.current === null) return
    dirtyNotify.current?.(
      fingerprint(form) !== baseline.current ||
        newUsername !== baselineUser.current ||
        newPassword !== '',
    )
  }, [form, newUsername, newPassword])

  function patch(updater: (draft: Settings) => void) {
    setForm((current) => {
      const draft = structuredClone(current)
      updater(draft)
      return draft
    })
  }

  async function save() {
    setError('')
    setBusy(true)
    const oldTheme = settings.theme
    try {
      await post('/api/v1/settings', {
        theme: form.theme,
        timezone: form.timezone,
        traffic_threshold_pct: Number(form.traffic_threshold_pct),
        traffic_warn_pct: Number(form.traffic_warn_pct || 0),
        force_stop_on_limit: Boolean(form.force_stop_on_limit),
        balance_warn_cny: Number(form.balance_warn_cny || 0),
        balance_warn_usd: Number(form.balance_warn_usd || 0),
        cost_warn_cny: Number(form.cost_warn_cny || 0),
        cost_warn_usd: Number(form.cost_warn_usd || 0),
        reconcile_interval: Number(form.reconcile_interval),
        reconcile_offset: Number(form.reconcile_offset),
        billing_enabled: form.billing_enabled,
        billing_interval: Number(form.billing_interval),
        daily_report_enabled: form.daily_report_enabled,
        daily_report_time: form.daily_report_time,
        notify_on_shift: form.notify_on_shift,
        notify_on_balance: form.notify_on_balance,
        notify_on_balance_error: form.notify_on_balance_error,
        notify_on_failover: form.notify_on_failover,
        notify_on_recovery: form.notify_on_recovery,
        notify_on_breaker: form.notify_on_breaker,
        notify_on_limit_stop: form.notify_on_limit_stop,
        notify_on_error: form.notify_on_error,
        notify_on_keepalive: form.notify_on_keepalive,
        notify_on_warn: Boolean(form.notify_on_warn),
        ddns: {
          enabled: form.ddns.enabled,
          provider: form.ddns.provider,
          cf_auth_mode: form.ddns.cf_auth_mode,
          cf_token: (form.ddns as unknown as { cf_token?: string }).cf_token || '',
          cf_email: form.ddns.cf_email,
          cf_key: (form.ddns as unknown as { cf_key?: string }).cf_key || '',
          ali_ak: form.ddns.ali_ak || '',
          ali_sk: (form.ddns as unknown as { ali_sk?: string }).ali_sk || '',
          auto_create: Boolean(form.ddns.auto_create),
          zone_id: form.ddns.zone_id,
          ttl: form.ddns.ttl,
          proxied: form.ddns.proxied,
        },
        telegram: {
          enabled: form.telegram.enabled,
          token: (form.telegram as unknown as { token?: string }).token || '',
          chat_id: form.telegram.chat_id,
          proxy: form.telegram.proxy,
          api_base: form.telegram.api_base || '',
        },
        email: {
          enabled: form.email.enabled,
          host: form.email.host,
          port: form.email.port,
          security: form.email.security,
          username: form.email.username,
          password: (form.email as unknown as { password?: string }).password || '',
          to: form.email.to,
        },
        webhook: {
          enabled: form.webhook.enabled,
          url: form.webhook.url,
          method: form.webhook.method,
          headers: (form.webhook as unknown as { headers?: string }).headers || '',
          body: form.webhook.body,
        },
        bark: form.bark
          ? {
              enabled: form.bark.enabled,
              server: form.bark.server,
              key: (form.bark as unknown as { key?: string }).key || '',
              group: form.bark.group,
              sound: form.bark.sound,
              level: form.bark.level,
              icon: form.bark.icon,
            }
          : undefined,
        probe: form.probe
          ? {
              enabled: form.probe.enabled,
              url: form.probe.url.trim(),
              auth_mode: form.probe.auth_mode,
              password: (form.probe as unknown as { password?: string }).password || '',
              cookie: (form.probe as unknown as { cookie?: string }).cookie || '',
              headers: (form.probe as unknown as { headers?: string }).headers || '',
              clear_headers: Boolean(
                (form.probe as unknown as { clear_headers?: boolean }).clear_headers,
              ),
              poll_interval: Number(form.probe.poll_interval || 5),
              auto_match: Boolean(form.probe.auto_match),
              burst_mbps: Number(form.probe.burst_mbps || 0),
              burst_seconds: Number(form.probe.burst_seconds || 60),
              assist_stop: Boolean(form.probe.assist_stop),
              adaptive_poll: Boolean(form.probe.adaptive_poll),
              ping_hours: Number(form.probe.ping_hours || 6),
            }
          : undefined,
        new_username: newUsername || undefined,
        new_password: newPassword || undefined,
      })
      // 密码不回显：保存成功后清空，否则密码框一直是「有输入」状态，
      // 明明已经保存完了，切页还会被判成有未保存的改动
      setNewPassword('')
      if (form.theme !== oldTheme) {
        onSaved('设置已保存，界面外观已更新')
      } else {
        onSaved('设置已保存')
      }
    } catch (err) {
      setError(err instanceof Error ? err.message : '保存失败')
    } finally {
      setBusy(false)
    }
  }

  async function test(channel: string) {
    setTesting(channel)
    setTestResult('')
    try {
      // 把当前表单草稿一起发过去，测的是「此刻填的值」而不是已保存的旧配置；
      // 留空的敏感字段（token / 密码）后端会回退到已保存值。
      const result = await post<{ ok: boolean; detail: string; status?: string }>(
        `/api/v1/settings/test/${channel}`,
        form,
        // 测试连接要真连 Cloudflare / Telegram / SMTP，DNS 那边还会逐条查记录
        SLOW_TIMEOUT_MS,
      )
      // DDNS 后端返回的 status 已带 emoji（如「✅ 连接正常」「❌ DDNS 异常」），
      // 真正的原因在 detail 里，得一起露出来；其它渠道只有不带 emoji 的 detail。
      const status = result.status || ''
      const detail = result.detail && result.detail !== status ? `：${result.detail}` : ''
      const text = status
        ? `${status}${detail}`
        : `${result.ok ? '✅' : '❌'} ${result.detail || '测试完成'}`
      setTestResult(text)
    } catch (err) {
      setTestResult(`❌ ${err instanceof Error ? err.message : '测试失败'}`)
    } finally {
      setTesting('')
    }
  }

  async function testProbe() {
    setTesting('probe')
    setTestResult('')
    setProbePreview(null)
    try {
      const result = await post<ProbeTestResult>(
        '/api/v1/settings/test/probe',
        form,
        SLOW_TIMEOUT_MS,
      )
      setProbePreview(result)
      const status = result.status || (result.ok ? '✅ 连接正常' : '❌ 连接失败')
      setTestResult(result.detail ? `${status}：${result.detail}` : status)
    } catch (err) {
      setTestResult(`❌ ${err instanceof Error ? err.message : '探针连接测试失败'}`)
    } finally {
      setTesting('')
    }
  }

  const tgToken = (form.telegram as unknown as { token?: string }).token || ''
  const cfToken = (form.ddns as unknown as { cf_token?: string }).cf_token || ''
  const cfKey = (form.ddns as unknown as { cf_key?: string }).cf_key || ''
  const aliSk = (form.ddns as unknown as { ali_sk?: string }).ali_sk || ''
  const mailPassword = (form.email as unknown as { password?: string }).password || ''
  const barkKey = (form.bark as unknown as { key?: string } | undefined)?.key || ''
  const bark = form.bark ?? {
    enabled: false,
    server: 'https://api.day.app',
    key_configured: false,
    group: 'CDT Guard',
    sound: '',
    level: 'auto',
    icon: '',
  }
  const probeCfg = form.probe ?? DEFAULT_PROBE
  const probePassword = (form.probe as unknown as { password?: string } | undefined)?.password || ''
  const probeCookie = (form.probe as unknown as { cookie?: string } | undefined)?.cookie || ''
  const probeHeaders = (form.probe as unknown as { headers?: string } | undefined)?.headers || ''
  const probeClearHeaders = Boolean(
    (form.probe as unknown as { clear_headers?: boolean } | undefined)?.clear_headers,
  )

  return (
    <>
      <div className="page-head">
        <div>
          <h1>系统设置</h1>
        </div>
      </div>

      <div className="settings-layout">
        <nav className="settings-nav" role="tablist" aria-label="设置分类">
          {TAB_GROUPS.map((group, gi) => (
            <Fragment key={gi}>
              {gi > 0 && <div className="settings-nav-sep" role="separator" />}
              {group.map((item) => {
                const Icon = item.icon
                return (
                  <button
                    key={item.key}
                    type="button"
                    role="tab"
                    aria-selected={tab === item.key}
                    className={tab === item.key ? 'on' : ''}
                    onClick={(e) => {
                      setTab(item.key)
                      setTestResult('')
                      e.currentTarget.scrollIntoView({ behavior: 'smooth', inline: 'center', block: 'nearest' })
                    }}
                  >
                    <Icon size={14} />
                    {item.label}
                  </button>
                )
              })}
            </Fragment>
          ))}
        </nav>

        <div className="settings-main">
          <div className="settings-body">
            {tab === 'general' && (
              <>
                <div className="section-head">
                  <h2>
                    <SlidersHorizontal size={14} /> 运行参数
                  </h2>
                </div>
                <div className="grid-2">
                  <div className="field">
                    <label htmlFor="interval">巡检间隔（秒）</label>
                    <input
                      id="interval"
                      className="input"
                      type="number"
                      min={30}
                      max={3600}
                      value={form.reconcile_interval}
                      onChange={(event) =>
                        patch((draft) => (draft.reconcile_interval = event.target.value))
                      }
                    />
                    <div className="hint">流量 / 状态 / 保活的查询间隔，默认 60 秒。</div>
                  </div>
                  <div className="field">
                    <label htmlFor="offset">巡检起始秒（0–59）</label>
                    <input
                      id="offset"
                      className="input"
                      type="number"
                      min={0}
                      max={59}
                      value={form.reconcile_offset}
                      onChange={(event) =>
                        patch((draft) => (draft.reconcile_offset = event.target.value))
                      }
                    />
                    <div className="hint">
                      每轮巡检从这一秒开始，默认 0；多台实例串行查询，设一次即可，也可用于错开其他项目。
                    </div>
                  </div>
                  <div className="field">
                    <label htmlFor="tz">
                      <Globe2 size={12} /> 时区
                    </label>
                    <select
                      id="tz"
                      className="select"
                      value={form.timezone}
                      onChange={(event) => patch((draft) => (draft.timezone = event.target.value))}
                    >
                      {TIMEZONES.map((zone) => (
                        <option key={zone} value={zone}>
                          {zone}
                        </option>
                      ))}
                    </select>
                    <div className="hint">排班、日报、事件时间都按这个时区显示。</div>
                  </div>
                  <div className="field">
                    <label htmlFor="billingInterval">费用查询间隔（秒）</label>
                    <input
                      id="billingInterval"
                      className="input"
                      type="number"
                      min={60}
                      max={86400}
                      value={form.billing_interval}
                      onChange={(event) =>
                        patch((draft) => (draft.billing_interval = event.target.value))
                      }
                    />
                    <div className="hint">账单 / 余额是慢数据，默认 600（10 分钟）。</div>
                  </div>
                </div>

                <div className="field">
                  <label htmlFor="pct">新建实例默认阈值（% 配额）</label>
                  <input
                    id="pct"
                    className="input"
                    type="number"
                    min={50}
                    max={100}
                    value={form.traffic_threshold_pct}
                    onChange={(event) =>
                      patch((draft) => (draft.traffic_threshold_pct = event.target.value))
                    }
                  />
                  <div className="hint">
                    每台实例的绝对阈值在「实例管理」里单独配置；这里只是新增时的预填值。
                  </div>
                </div>

                <div className="section-head">
                  <h2>
                    <TriangleAlert size={14} /> 防烧钱保护与预警
                  </h2>
                  <span className="section-sub">提前提醒，超限强停兜底</span>
                </div>

                <div>
                  <Switch
                    label="流量超限 / 全局熔断时强制停机（ForceStop）"
                    hint="开启后，触发流量超限停机或全局熔断时直接带 ForceStop=true 断电，避免高负载卡死导致软关机超时继续烧流量"
                    checked={Boolean(form.force_stop_on_limit)}
                    onChange={(value) => patch((draft) => (draft.force_stop_on_limit = value))}
                  />
                </div>

                <div className="field">
                  <label htmlFor="warnPct">流量提前预警比例（% 停机阈值，0 表示关闭）</label>
                  <div style={{ display: 'flex', gap: 8, alignItems: 'center', flexWrap: 'wrap' }}>
                    <input
                      id="warnPct"
                      className="input"
                      style={{ width: 120 }}
                      type="number"
                      min={0}
                      max={99}
                      value={form.traffic_warn_pct ?? '0'}
                      onChange={(event) =>
                        patch((draft) => (draft.traffic_warn_pct = event.target.value))
                      }
                    />
                    {['0', '80', '85', '90'].map((v) => (
                      <button
                        key={v}
                        type="button"
                        className={`btn sm${String(form.traffic_warn_pct ?? '0') === v ? ' primary' : ''}`}
                        onClick={() => patch((draft) => (draft.traffic_warn_pct = v))}
                      >
                        {v === '0' ? '关闭' : `${v}%`}
                      </button>
                    ))}
                  </div>
                  <div className="hint">
                    例如填 85，当单台实例流量达到其停机阈值的 85% 时推送一次预警通知（按自然月去重）。
                  </div>
                </div>

                <div className="grid-2">
                  <div className="field">
                    <label htmlFor="balCny">低余额预警（CNY，0=关闭）</label>
                    <input
                      id="balCny"
                      className="input"
                      type="number"
                      min={0}
                      step="any"
                      value={form.balance_warn_cny ?? '0'}
                      onChange={(event) =>
                        patch((draft) => (draft.balance_warn_cny = event.target.value))
                      }
                    />
                  </div>
                  <div className="field">
                    <label htmlFor="balUsd">低余额预警（USD，0=关闭）</label>
                    <input
                      id="balUsd"
                      className="input"
                      type="number"
                      min={0}
                      step="any"
                      value={form.balance_warn_usd ?? '0'}
                      onChange={(event) =>
                        patch((draft) => (draft.balance_warn_usd = event.target.value))
                      }
                    />
                  </div>
                  <div className="field">
                    <label htmlFor="costCny">月账单预算预警（CNY，0=关闭）</label>
                    <input
                      id="costCny"
                      className="input"
                      type="number"
                      min={0}
                      step="any"
                      value={form.cost_warn_cny ?? '0'}
                      onChange={(event) =>
                        patch((draft) => (draft.cost_warn_cny = event.target.value))
                      }
                    />
                  </div>
                  <div className="field">
                    <label htmlFor="costUsd">月账单预算预警（USD，0=关闭）</label>
                    <input
                      id="costUsd"
                      className="input"
                      type="number"
                      min={0}
                      step="any"
                      value={form.cost_warn_usd ?? '0'}
                      onChange={(event) =>
                        patch((draft) => (draft.cost_warn_usd = event.target.value))
                      }
                    />
                  </div>
                </div>

                <div>
                  <Switch
                    label="费用与余额"
                    hint="按上方间隔查本月账单和账户余额，显示在实例卡片上；需要 RAM 具备 BSS 只读权限"
                    checked={form.billing_enabled}
                    onChange={(value) => patch((draft) => (draft.billing_enabled = value))}
                  />
                </div>

                <div>
                  <Switch
                    label="每日报告"
                    hint="到点把所有实例的费用、余额、流量与状态推送一次"
                    checked={form.daily_report_enabled}
                    onChange={(value) => patch((draft) => (draft.daily_report_enabled = value))}
                  />
                  {form.daily_report_enabled && (
                    <div className="field" style={{ marginTop: 10 }}>
                      <label htmlFor="reportTime">推送时间（24 小时制）</label>
                      <Time24Input
                        id="reportTime"
                        value={form.daily_report_time}
                        onChange={(val) =>
                          patch((draft) => (draft.daily_report_time = val))
                        }
                        placeholder="08:00"
                        title="每日报告推送时间（24 小时制）"
                      />
                    </div>
                  )}
                </div>

                <div className="section-head">
                  <h2>
                    <Palette size={14} /> 外观与互动场景
                  </h2>
                  <span className="section-sub">深浅模式保存在后端，互动场景即时生效</span>
                </div>
                <div className="grid-2">
                  <div className="field">
                    <label>深浅模式</label>
                    <Segmented
                      value={form.theme}
                      options={[
                        { value: 'light', label: '浅色' },
                        { value: 'dark', label: '深色' },
                        { value: 'system', label: '跟随系统' },
                      ]}
                      onChange={(value) => patch((draft) => (draft.theme = value))}
                    />
                    <div className="hint">
                      选「浅色 / 深色」会固定到所有客户端；「跟随系统」随设备深浅自动切换。
                    </div>
                  </div>
                  <div className="field">
                    <label>
                      <Sparkles size={12} /> 首屏互动场景
                    </label>
                    <Segmented
                      value={scene}
                      options={[
                        { value: 'koi', label: '锦鲤' },
                        { value: 'wraith', label: '幽灵' },
                        { value: 'off', label: '收起' },
                      ]}
                      onChange={(value) => onSelectScene(value as SceneMode)}
                    />
                    <div className="hint">
                      锦鲤（ascii-pond）点击留白投食；幽灵（ascii-ghost）点击或静置鼠标吸引靠近；与顶栏菜单同步。
                    </div>
                  </div>
                </div>
              </>
            )}

            {tab === 'ddns' && (
              <>
                <Switch
                  label="启用动态解析（DDNS）"
                  hint="当班实例 IP（IPv4/IPv6）变化时自动更新 A / AAAA 记录，先同步再发通知"
                  checked={form.ddns.enabled}
                  onChange={(value) => patch((draft) => (draft.ddns.enabled = value))}
                />

                <div className="field">
                  <label>
                    <Cloud size={12} /> DNS 服务商
                  </label>
                  <Segmented
                    value={form.ddns.provider === 'aliyun' || form.ddns.provider === 'alidns' ? 'aliyun' : 'cloudflare'}
                    options={[
                      { value: 'cloudflare', label: 'Cloudflare' },
                      { value: 'aliyun', label: '阿里云 DNS (Alidns)' },
                    ]}
                    onChange={(value) => patch((draft) => (draft.ddns.provider = value))}
                  />
                  <div className="hint">
                    支持多级后缀（如 .com.cn / .co.uk / .eu.org）自动识别根域；记录类型（A / AAAA）在左侧「DNS 解析」页逐条设置。
                  </div>
                </div>

                {form.ddns.provider === 'aliyun' || form.ddns.provider === 'alidns' ? (
                  <div className="grid-2">
                    <div className="field">
                      <label htmlFor="aliak">阿里云 AccessKey ID</label>
                      <input
                        id="aliak"
                        className="input mono"
                        value={form.ddns.ali_ak ?? ''}
                        onChange={(event) =>
                          patch((draft) => (draft.ddns.ali_ak = event.target.value))
                        }
                        placeholder="LTAI5t…"
                        autoComplete="off"
                      />
                    </div>
                    <div className="field">
                      <label htmlFor="alisk">阿里云 AccessKey Secret</label>
                      <input
                        id="alisk"
                        className="input mono"
                        type="password"
                        value={aliSk}
                        onChange={(event) =>
                          patch(
                            (draft) =>
                              (draft.ddns as unknown as { ali_sk: string }).ali_sk =
                                event.target.value,
                          )
                        }
                        placeholder={form.ddns.ali_sk_configured ? '已配置，留空不修改' : '粘贴 Secret'}
                        autoComplete="new-password"
                      />
                    </div>
                    <div className="hint" style={{ gridColumn: '1 / -1' }}>
                      建议给 RAM 子账号单独授予 <code>AliyunDNSFullAccess</code>；免费版云解析最小 TTL 为 600 秒，低于 600 时会自动兜底为 600。
                    </div>
                  </div>
                ) : (
                  <>
                    <div className="field">
                      <label>
                        <Cloud size={12} /> Cloudflare 认证方式
                      </label>
                      <Segmented
                        value={form.ddns.cf_auth_mode}
                        options={[
                          { value: 'token', label: 'API Token' },
                          { value: 'global_key', label: 'Global Key' },
                        ]}
                        onChange={(value) => patch((draft) => (draft.ddns.cf_auth_mode = value))}
                      />
                      <div className="hint">
                        {form.ddns.cf_auth_mode === 'token'
                          ? '推荐：Cloudflare 后台创建 Token，权限选 Zone.DNS:Edit，范围限定单个域名。'
                          : 'Global API Key 权限过大，泄露等于整个 Cloudflare 账号失守，能用 Token 就别用这个。'}
                      </div>
                    </div>

                    {form.ddns.cf_auth_mode === 'token' ? (
                      <div className="field">
                        <label htmlFor="cftoken">API Token</label>
                        <input
                          id="cftoken"
                          className="input"
                          type="password"
                          value={cfToken}
                          onChange={(event) =>
                            patch(
                              (draft) =>
                                (draft.ddns as unknown as { cf_token: string }).cf_token =
                                  event.target.value,
                            )
                          }
                          placeholder={form.ddns.cf_token_configured ? '已配置，留空不修改' : '粘贴 Token'}
                          autoComplete="new-password"
                        />
                      </div>
                    ) : (
                      <div className="grid-2">
                        <div className="field">
                          <label htmlFor="cfemail">注册邮箱</label>
                          <input
                            id="cfemail"
                            className="input"
                            value={form.ddns.cf_email}
                            onChange={(event) =>
                              patch((draft) => (draft.ddns.cf_email = event.target.value))
                            }
                            placeholder="noreply@example.com"
                          />
                        </div>
                        <div className="field">
                          <label htmlFor="cfkey">Global API Key</label>
                          <input
                            id="cfkey"
                            className="input"
                            type="password"
                            value={cfKey}
                            onChange={(event) =>
                              patch(
                                (draft) =>
                                  (draft.ddns as unknown as { cf_key: string }).cf_key =
                                    event.target.value,
                              )
                            }
                            placeholder={form.ddns.cf_key_configured ? '已配置，留空不修改' : ''}
                            autoComplete="new-password"
                          />
                        </div>
                      </div>
                    )}
                  </>
                )}

                <div className="field">
                  <label>域名记录</label>
                  <div className="hint" style={{ lineHeight: 1.7 }}>
                    记录名、类型（A / AAAA）和绑定在左侧「DNS解析」页管理。这里负责服务商认证、TTL 与自动创建选项。
                    {form.ddns.records.length > 0 && (
                      <div style={{ marginTop: 6, display: 'flex', gap: 6, flexWrap: 'wrap' }}>
                        {form.ddns.records.map((name) => (
                          <code key={name}>{name}</code>
                        ))}
                      </div>
                    )}
                  </div>
                </div>

                <div className="field">
                  <label htmlFor="ttl">TTL（秒）</label>
                  <input
                    id="ttl"
                    className="input"
                    type="number"
                    min={1}
                    value={form.ddns.ttl}
                    onChange={(event) => patch((draft) => (draft.ddns.ttl = event.target.value))}
                  />
                </div>

                {form.ddns.provider !== 'aliyun' && form.ddns.provider !== 'alidns' && (
                  <>
                    <div className="field">
                      <label htmlFor="zone">Zone ID（可留空自动识别）</label>
                      <input
                        id="zone"
                        className="input"
                        value={form.ddns.zone_id}
                        onChange={(event) => patch((draft) => (draft.ddns.zone_id = event.target.value))}
                        placeholder="留空则按记录名反查（支持 .com.cn 等多级后缀）"
                      />
                    </div>

                    <Switch
                      label="走 Cloudflare 代理（小云朵）"
                      hint="开启后源站 IP 不会暴露，但非标端口与部分协议不可用；换班场景通常关闭"
                      checked={form.ddns.proxied}
                      onChange={(value) => patch((draft) => (draft.ddns.proxied = value))}
                    />
                  </>
                )}

                <Switch
                  label="云端记录不存在时自动创建"
                  hint="开启后若目标 A / AAAA 记录在云端尚未创建，同步时会自动新建该记录"
                  checked={Boolean(form.ddns.auto_create)}
                  onChange={(value) => patch((draft) => (draft.ddns.auto_create = value))}
                />

                <div style={{ display: 'flex', alignItems: 'center', gap: 10 }}>
                  <button className="btn" onClick={() => test('ddns')} disabled={testing !== ''}>
                    {testing === 'ddns' ? <LoaderCircle size={14} className="spin" /> : <Send size={14} />}
                    测试连接
                  </button>
                  {form.ddns.last_status && (
                    <span style={{ fontSize: 12, color: 'var(--muted)' }}>
                      上次：{form.ddns.last_status} · {form.ddns.last_ip || '—'}
                    </span>
                  )}
                </div>
              </>
            )}

            {tab === 'notify' && (
              <div className="notify-flat-stack">
                <>
                  <div className="section-head" style={{ marginBottom: 2 }}>
                    <h2>
                      <BellRing size={13} /> Telegram
                    </h2>
                    <div className="section-actions">
                      <button
                        type="button"
                        className="btn ghost sm"
                        onClick={() => setShowNotifyPreview((v) => !v)}
                      >
                        {showNotifyPreview ? '收起样式预览' : '预览推送样式'}
                      </button>
                    </div>
                  </div>
                  {showNotifyPreview && <NotificationPreview />}
                    <Switch
                      label="启用 Telegram"
                      checked={form.telegram.enabled}
                      onChange={(value) => patch((draft) => (draft.telegram.enabled = value))}
                    />
                    <div className="grid-2">
                      <div className="field">
                        <label htmlFor="tgtoken">Bot Token</label>
                        <input
                          id="tgtoken"
                          className="input"
                          type="password"
                          value={tgToken}
                          onChange={(event) =>
                            patch(
                              (draft) =>
                                (draft.telegram as unknown as { token: string }).token =
                                  event.target.value,
                            )
                          }
                          placeholder={form.telegram.token_configured ? '已配置，留空不修改' : '123456:AA…'}
                          autoComplete="new-password"
                        />
                      </div>
                      <div className="field">
                        <label htmlFor="tgchat">Chat ID</label>
                        <input
                          id="tgchat"
                          className="input"
                          value={form.telegram.chat_id}
                          onChange={(event) =>
                            patch((draft) => (draft.telegram.chat_id = event.target.value))
                          }
                          placeholder="123456789"
                        />
                      </div>
                    </div>
                    <div className="grid-2">
                      <div className="field">
                        <label htmlFor="tgproxy">代理（可选）</label>
                        <input
                          id="tgproxy"
                          className="input"
                          value={form.telegram.proxy}
                          onChange={(event) =>
                            patch((draft) => (draft.telegram.proxy = event.target.value))
                          }
                          placeholder="http://127.0.0.1:7890 或 socks5h://127.0.0.1:1080"
                        />
                      </div>
                      <div className="field">
                        <label htmlFor="tgapibase">自定义反代 API 地址（可选）</label>
                        <input
                          id="tgapibase"
                          className="input"
                          value={form.telegram.api_base ?? ''}
                          onChange={(event) =>
                            patch((draft) => (draft.telegram.api_base = event.target.value))
                          }
                          placeholder="留空默认 https://api.telegram.org"
                        />
                      </div>
                    </div>
                    <div className="test-row">
                      <button
                        className="btn"
                        onClick={() => test('telegram')}
                        disabled={testing !== ''}
                      >
                        {testing === 'telegram' ? (
                          <LoaderCircle size={14} className="spin" />
                        ) : (
                          <Send size={14} />
                        )}
                        发送测试
                      </button>
                    </div>

                    <hr style={{ border: 0, borderTop: '1px solid var(--line)', margin: '6px 0' }} />

                    <div className="section-head" style={{ marginBottom: 2 }}>
                      <h2>邮件（SMTP）</h2>
                    </div>
                    <Switch
                      label="启用邮件通知"
                      checked={form.email.enabled}
                      onChange={(value) => patch((draft) => (draft.email.enabled = value))}
                    />
                    <div className="grid-2">
                      <div className="field">
                        <label htmlFor="mailhost">SMTP 主机</label>
                        <input
                          id="mailhost"
                          className="input"
                          value={form.email.host}
                          onChange={(event) =>
                            patch((draft) => (draft.email.host = event.target.value))
                          }
                          placeholder="smtp.example.com"
                        />
                      </div>
                      <div className="field">
                        <label htmlFor="mailport">端口</label>
                        <input
                          id="mailport"
                          className="input"
                          type="number"
                          value={form.email.port}
                          onChange={(event) =>
                            patch((draft) => (draft.email.port = event.target.value))
                          }
                        />
                      </div>
                    </div>
                    <div className="grid-2">
                      <div className="field">
                        <label htmlFor="mailsec">加密方式</label>
                        <select
                          id="mailsec"
                          className="select"
                          value={form.email.security}
                          onChange={(event) =>
                            patch((draft) => (draft.email.security = event.target.value))
                          }
                        >
                          <option value="ssl">SSL（465）</option>
                          <option value="starttls">STARTTLS（587）</option>
                          <option value="none">不加密</option>
                        </select>
                      </div>
                      <div className="field">
                        <label htmlFor="mailto">收件人</label>
                        <input
                          id="mailto"
                          className="input"
                          value={form.email.to}
                          onChange={(event) =>
                            patch((draft) => (draft.email.to = event.target.value))
                          }
                          placeholder="noreply@example.com"
                        />
                      </div>
                    </div>
                    <div className="grid-2">
                      <div className="field">
                        <label htmlFor="mailuser">用户名</label>
                        <input
                          id="mailuser"
                          className="input"
                          value={form.email.username}
                          onChange={(event) =>
                            patch((draft) => (draft.email.username = event.target.value))
                          }
                          autoComplete="off"
                        />
                      </div>
                      <div className="field">
                        <label htmlFor="mailpass">密码 / 授权码</label>
                        <input
                          id="mailpass"
                          className="input"
                          type="password"
                          value={mailPassword}
                          onChange={(event) =>
                            patch(
                              (draft) =>
                                (draft.email as unknown as { password: string }).password =
                                  event.target.value,
                            )
                          }
                          placeholder={form.email.password_configured ? '已配置，留空不修改' : ''}
                          autoComplete="new-password"
                        />
                      </div>
                    </div>
                    <div className="test-row">
                      <button className="btn" onClick={() => test('email')} disabled={testing !== ''}>
                        {testing === 'email' ? (
                          <LoaderCircle size={14} className="spin" />
                        ) : (
                          <Send size={14} />
                        )}
                        发送测试
                      </button>
                    </div>

                    <hr style={{ border: 0, borderTop: '1px solid var(--line)', margin: '6px 0' }} />

                    <div className="section-head" style={{ marginBottom: 2 }}>
                      <h2>Webhook</h2>
                    </div>
                    <Switch
                      label="启用 Webhook"
                      checked={form.webhook.enabled}
                      onChange={(value) => patch((draft) => (draft.webhook.enabled = value))}
                    />
                    <div className="grid-2">
                      <div className="field">
                        <label htmlFor="whurl">地址</label>
                        <input
                          id="whurl"
                          className="input"
                          value={form.webhook.url}
                          onChange={(event) =>
                            patch((draft) => (draft.webhook.url = event.target.value))
                          }
                          placeholder="https://example.com/hook"
                        />
                      </div>
                      <div className="field">
                        <label htmlFor="whmethod">方法</label>
                        <select
                          id="whmethod"
                          className="select"
                          value={form.webhook.method}
                          onChange={(event) =>
                            patch((draft) => (draft.webhook.method = event.target.value))
                          }
                        >
                          <option value="POST">POST</option>
                          <option value="GET">GET</option>
                        </select>
                      </div>
                    </div>
                    <div className="field">
                      <label htmlFor="whbody">请求体模板（留空用内置 JSON）</label>
                      <textarea
                        id="whbody"
                        className="textarea"
                        value={form.webhook.body}
                        onChange={(event) =>
                          patch((draft) => (draft.webhook.body = event.target.value))
                        }
                        placeholder={'{"text":"{title}\\n{text}"}'}
                      />
                      <div className="hint">可用占位符：{'{title}'} {'{text}'} {'{kind}'}</div>
                    </div>
                    <button
                      className="btn"
                      onClick={() => test('webhook')}
                      disabled={testing !== ''}
                    >
                      {testing === 'webhook' ? (
                        <LoaderCircle size={14} className="spin" />
                      ) : (
                        <Send size={14} />
                      )}
                      发送测试
                    </button>

                    <hr style={{ border: 0, borderTop: '1px solid var(--line)', margin: '6px 0' }} />

                    <div className="section-head" style={{ marginBottom: 2 }}>
                      <h2>Bark（iOS 推送）</h2>
                      <span className="section-sub">支持官方 api.day.app 与自建 Bark Server</span>
                    </div>
                    <Switch
                      label="启用 Bark 推送"
                      checked={bark.enabled}
                      onChange={(value) =>
                        patch((draft) => {
                          if (!draft.bark) draft.bark = { ...bark }
                          draft.bark.enabled = value
                        })
                      }
                    />
                    <div className="grid-2">
                      <div className="field">
                        <label htmlFor="barkserver">服务端地址</label>
                        <input
                          id="barkserver"
                          className="input"
                          value={bark.server}
                          onChange={(event) =>
                            patch((draft) => {
                              if (!draft.bark) draft.bark = { ...bark }
                              draft.bark.server = event.target.value
                            })
                          }
                          placeholder="https://api.day.app"
                        />
                      </div>
                      <div className="field">
                        <label htmlFor="barkkey">Device Key（或直接粘贴完整推送 URL）</label>
                        <input
                          id="barkkey"
                          className="input"
                          type="password"
                          value={barkKey}
                          onChange={(event) =>
                            patch((draft) => {
                              if (!draft.bark) draft.bark = { ...bark }
                              ;(draft.bark as unknown as { key: string }).key = event.target.value
                            })
                          }
                          placeholder={
                            bark.key_configured
                              ? '已配置，留空不修改'
                              : '粘贴 Key 或 https://api.day.app/你的Key/'
                          }
                          autoComplete="new-password"
                        />
                      </div>
                    </div>
                    <div className="grid-2">
                      <div className="field">
                        <label htmlFor="barkgroup">通知分组</label>
                        <input
                          id="barkgroup"
                          className="input"
                          value={bark.group}
                          onChange={(event) =>
                            patch((draft) => {
                              if (!draft.bark) draft.bark = { ...bark }
                              draft.bark.group = event.target.value
                            })
                          }
                          placeholder="CDT Guard"
                        />
                      </div>
                      <div className="field">
                        <label htmlFor="barklevel">通知级别（iOS 专注模式）</label>
                        <select
                          id="barklevel"
                          className="select"
                          value={bark.level}
                          onChange={(event) =>
                            patch((draft) => {
                              if (!draft.bark) draft.bark = { ...bark }
                              draft.bark.level = event.target.value
                            })
                          }
                        >
                          <option value="auto">智能分级（超限 / 熔断 / 故障自动时效穿透）</option>
                          <option value="active">默认（active · 亮屏提示）</option>
                          <option value="timeSensitive">时效性（timeSensitive · 穿透专注模式）</option>
                          <option value="passive">静默（passive · 仅放入通知中心）</option>
                          <option value="critical">重要警告（critical · 忽略静音）</option>
                        </select>
                      </div>
                    </div>
                    <div className="grid-2">
                      <div className="field">
                        <label htmlFor="barksound">提示铃声（可选）</label>
                        <select
                          id="barksound"
                          className="select"
                          value={bark.sound}
                          onChange={(event) =>
                            patch((draft) => {
                              if (!draft.bark) draft.bark = { ...bark }
                              draft.bark.sound = event.target.value
                            })
                          }
                        >
                          <option value="">跟随系统默认</option>
                          <option value="minuet">minuet（轻柔）</option>
                          <option value="bell">bell（清脆铃声）</option>
                          <option value="alarm">alarm（警报）</option>
                          <option value="calypso">calypso</option>
                          <option value="telegraph">telegraph</option>
                          <option value="glass">glass</option>
                          <option value="silence">silence（静音）</option>
                        </select>
                      </div>
                      <div className="field">
                        <label htmlFor="barkicon">自定义图标 URL（可选）</label>
                        <input
                          id="barkicon"
                          className="input"
                          value={bark.icon}
                          onChange={(event) =>
                            patch((draft) => {
                              if (!draft.bark) draft.bark = { ...bark }
                              draft.bark.icon = event.target.value
                            })
                          }
                          placeholder="留空使用 Bark 默认图标（iOS 15+）"
                        />
                      </div>
                    </div>
                    <div className="hint" style={{ marginTop: -4 }}>
                      Device Key 将使用与 AccessKey 相同的本地密钥加密保存；直接粘贴 Bark App 复制的完整地址会自动拆分服务端与 Key。
                    </div>
                    <div className="test-row">
                      <button
                        className="btn"
                        onClick={() => test('bark')}
                        disabled={testing !== ''}
                      >
                        {testing === 'bark' ? (
                          <LoaderCircle size={14} className="spin" />
                        ) : (
                          <Send size={14} />
                        )}
                        发送测试
                      </button>
                    </div>
                  </>

                <hr className="ops-divider" />

                <div className="section-head notify-cat-head">
                  <h2>
                    <BellRing size={13} /> 推送事件
                  </h2>
                </div>
                    <div className="switch-group">
                      <span className="switch-group-label">流程完成</span>
                      <Switch
                        label="联合换班完成"
                        hint="按排班表把域名和运行权交给下一位成员后提醒"
                        checked={form.notify_on_shift}
                        onChange={(value) => patch((draft) => (draft.notify_on_shift = value))}
                      />
                      <Switch
                        label="流量均衡完成"
                        hint="域名切到当前累计用得最少的成员后提醒"
                        checked={form.notify_on_balance}
                        onChange={(value) => patch((draft) => (draft.notify_on_balance = value))}
                      />
                    </div>

                    <div className="switch-group">
                      <span className="switch-group-label">流程异常</span>
                      <Switch
                        label="联合换班异常"
                        hint="准点换班超过 10 分钟仍未就绪时提醒"
                        checked={form.notify_on_error}
                        onChange={(value) => patch((draft) => (draft.notify_on_error = value))}
                      />
                      <Switch
                        label="流量均衡异常"
                        hint="切换超过 10 分钟仍未就绪时提醒，同一组一小时内只提醒一次"
                        checked={form.notify_on_balance_error}
                        onChange={(value) =>
                          patch((draft) => (draft.notify_on_balance_error = value))
                        }
                      />
                    </div>

                    <div className="switch-group">
                      <span className="switch-group-label">实例与保护</span>
                      <Switch
                        label="故障转移"
                        hint="当班流量超限、被抢占后多次拉不起来，或保活超时，自动交给备用实例 / 用量最少的成员接替时提醒"
                        checked={form.notify_on_failover}
                        onChange={(value) => patch((draft) => (draft.notify_on_failover = value))}
                      />
                      <Switch
                        label="实例恢复运行"
                        hint="实例被停掉后自动拉起成功时提醒（掉线被抢占、手动关机后重新开保活都算）；运行窗口到点的自动开关不提醒"
                        checked={form.notify_on_recovery || form.notify_on_keepalive}
                        onChange={(value) =>
                          patch((draft) => {
                            draft.notify_on_recovery = value
                            draft.notify_on_keepalive = value
                          })
                        }
                      />
                      <Switch
                        label="超限停机 / 全局熔断"
                        hint="流量达到阈值被迫停机：换班组无处可换停一台、均衡组全员到阈值整组停；单机保活与闲散机器超限也停"
                        checked={form.notify_on_limit_stop || form.notify_on_breaker}
                        onChange={(value) =>
                          patch((draft) => {
                            draft.notify_on_limit_stop = value
                            draft.notify_on_breaker = value
                          })
                        }
                      />
                      <Switch
                        label="流量 / 低余额 / 账单预算预警"
                        hint="在「常规」配置阈值后，触达预警线时推送"
                        checked={Boolean(form.notify_on_warn)}
                        onChange={(value) => patch((draft) => (draft.notify_on_warn = value))}
                      />
                    </div>
              </div>
            )}

            {tab === 'probe' && (
              <div className="ops-stack">
                <div className="probe-guide">
                  <button
                    type="button"
                    className="probe-guide-toggle"
                    aria-expanded={guideOpen}
                    onClick={() => setGuideOpen((v) => !v)}
                  >
                    <span>
                      首次接入？3 分钟部署 Monitor 探针
                      <em>完全可选 · 不接入也能正常护盾与排班</em>
                    </span>
                    {guideOpen ? <ChevronUp size={14} /> : <ChevronDown size={14} />}
                  </button>
                  {guideOpen && (
                    <div className="probe-guide-body">
                      <ol className="probe-guide-steps">
                        <li>
                          <strong>部署 Monitor Hub（管理端）</strong>：在管理机新建{' '}
                          <code>docker-compose.yml</code> 后执行 <code>docker compose up -d</code>
                          （首次访问 <code>http://&lt;地址&gt;:28080</code> 完成初始化）：
                          <div className="probe-guide-code">
                            <button
                              type="button"
                              className="btn ghost sm probe-guide-copy"
                              onClick={() => {
                                void navigator.clipboard?.writeText(MONITOR_COMPOSE_SNIPPET)
                                setGuideCopied(true)
                                window.setTimeout(() => setGuideCopied(false), 1800)
                              }}
                            >
                              {guideCopied ? <Check size={12} /> : <Copy size={12} />}
                              {guideCopied ? '已复制' : '复制'}
                            </button>
                            <pre>{MONITOR_COMPOSE_SNIPPET}</pre>
                          </div>
                        </li>
                        <li>
                          <strong>在 ECS 安装 Agent（被控端）</strong>：Agent 需直接运行在 Linux
                          宿主机（支持 <code>systemd / OpenRC</code>，不提供 Docker
                          镜像）。登录 Monitor Hub →「节点」→ 添加节点 →
                          复制专属安装命令，在对应 ECS 上以 <code>root</code>{' '}
                          执行即可；如需三网延迟图，在 Hub 中添加电信 / 联通 / 移动 Ping 探测任务。
                        </li>
                        <li>
                          <strong>回填 Hub 地址并测试</strong>：在下方粘贴 Hub 地址并点击「测试连接并预览匹配」。若
                          CDT Guard 与 Monitor 同机 Docker 部署，请勿填{' '}
                          <code>127.0.0.1</code>，改填反代 HTTPS 域名、宿主机局域网 IP 或{' '}
                          <code>http://host.docker.internal:28080</code>。
                        </li>
                      </ol>
                      <div className="probe-guide-foot">
                        <span>自动按公网 IP / 别名匹配，亦可在「实例管理 → 编辑」中手动指定。</span>
                        <a
                          href="https://github.com/monitor-probe/monitor"
                          target="_blank"
                          rel="noopener noreferrer"
                        >
                          monitor-probe/monitor 文档
                          <ExternalLink size={11} />
                        </a>
                      </div>
                    </div>
                  )}
                </div>

                <div className="ops-card">
                  <div className="section-head">
                    <h2>
                      <Activity size={13} /> Monitor 探针连接
                    </h2>
                  </div>

                  <Switch
                    label="启用 Monitor 探针遥测"
                    hint="开启后，运行概览首屏展示实时上下行速率与 10 分钟双线曲线（可一键切回 CDT 额度），分析抽屉新增「实时探针与延迟」标签页。"
                    checked={probeCfg.enabled}
                    onChange={(value) =>
                      patch((draft) => {
                        if (!draft.probe) draft.probe = { ...DEFAULT_PROBE }
                        draft.probe.enabled = value
                      })
                    }
                  />

                  <div className="field">
                    <label htmlFor="probeUrl">Hub 地址</label>
                    <input
                      id="probeUrl"
                      className="input mono"
                      value={probeCfg.url}
                      onChange={(e) =>
                        patch((draft) => {
                          if (!draft.probe) draft.probe = { ...DEFAULT_PROBE }
                          draft.probe.url = e.target.value
                        })
                      }
                      placeholder="https://monitor.example.com 或 http://monitor-hub:28080"
                    />
                    <div className="hint">
                      支持公网 HTTPS 及内网 / Docker 服务地址；自动拦截云厂商元数据地址（如{' '}
                      <code>169.254.169.254</code>、<code>100.100.100.200</code>）。
                    </div>
                  </div>

                  <div className="field">
                    <label>认证方式</label>
                    <Segmented
                      value={probeCfg.auth_mode}
                      options={[
                        { value: 'none', label: '公开免密' },
                        { value: 'password', label: '应急密码' },
                        { value: 'cookie', label: '会话 Cookie' },
                      ]}
                      onChange={(value) =>
                        patch((draft) => {
                          if (!draft.probe) draft.probe = { ...DEFAULT_PROBE }
                          draft.probe.auth_mode = value as ProbeSettings['auth_mode']
                        })
                      }
                    />
                    <div className="hint">
                      {probeCfg.auth_mode === 'none'
                        ? '适用于已开启公开状态页的 Monitor Hub，直接读取 /api/nodes。'
                        : probeCfg.auth_mode === 'password'
                          ? '通过 POST /api/auth/login 自动换取 monitor_session；失败自动退避 5 分钟，避免触发 Hub 锁定。'
                          : '手动粘贴浏览器中的 monitor_session 值（适用于 OAuth / Passkey 登录的私有 Hub）。'}
                    </div>
                  </div>

                  {probeCfg.auth_mode === 'password' && (
                    <div className="field">
                      <label htmlFor="probePwd">Hub 应急密码</label>
                      <input
                        id="probePwd"
                        className="input mono"
                        type="password"
                        autoComplete="new-password"
                        value={probePassword}
                        onChange={(e) =>
                          patch((draft) => {
                            if (!draft.probe) draft.probe = { ...DEFAULT_PROBE }
                            ;(draft.probe as unknown as { password?: string }).password =
                              e.target.value
                          })
                        }
                        placeholder={
                          probeCfg.password_configured ? '已加密保存，留空不修改' : '输入 Hub 管理员密码'
                        }
                      />
                    </div>
                  )}

                  {probeCfg.auth_mode === 'cookie' && (
                    <div className="field">
                      <label htmlFor="probeCk">monitor_session Cookie</label>
                      <input
                        id="probeCk"
                        className="input mono"
                        type="password"
                        autoComplete="off"
                        value={probeCookie}
                        onChange={(e) =>
                          patch((draft) => {
                            if (!draft.probe) draft.probe = { ...DEFAULT_PROBE }
                            ;(draft.probe as unknown as { cookie?: string }).cookie = e.target.value
                          })
                        }
                        placeholder={
                          probeCfg.cookie_configured
                            ? '已加密保存，留空不修改'
                            : '填写 monitor_session=... 或纯 token 值'
                        }
                      />
                    </div>
                  )}

                  <div className="field">
                    <div style={{ display: 'flex', alignItems: 'center', justifyContent: 'space-between' }}>
                      <label htmlFor="probeHdrs" style={{ margin: 0 }}>
                        自定义请求头（可选 JSON，如 Cloudflare Access）
                      </label>
                      {probeCfg.headers_configured && (
                        <button
                          type="button"
                          className="btn ghost sm"
                          onClick={() =>
                            patch((draft) => {
                              if (!draft.probe) draft.probe = { ...DEFAULT_PROBE }
                              ;(draft.probe as unknown as { clear_headers?: boolean }).clear_headers =
                                !probeClearHeaders
                              ;(draft.probe as unknown as { headers?: string }).headers = ''
                            })
                          }
                        >
                          {probeClearHeaders ? '取消清空' : '清空已存请求头'}
                        </button>
                      )}
                    </div>
                    <textarea
                      id="probeHdrs"
                      className="textarea mono"
                      style={{ minHeight: 62 }}
                      disabled={probeClearHeaders}
                      value={probeHeaders}
                      onChange={(e) =>
                        patch((draft) => {
                          if (!draft.probe) draft.probe = { ...DEFAULT_PROBE }
                          ;(draft.probe as unknown as { headers?: string }).headers = e.target.value
                        })
                      }
                      placeholder={
                        probeClearHeaders
                          ? '保存后将清空已存请求头'
                          : probeCfg.headers_configured
                            ? '已加密保存，留空不修改'
                            : '{"CF-Access-Client-Id":"...","CF-Access-Client-Secret":"..."}'
                      }
                    />
                  </div>

                  <div className="grid-2">
                    <div className="field">
                      <label htmlFor="probeInterval">轮询间隔（秒，3–60）</label>
                      <input
                        id="probeInterval"
                        className="input"
                        type="number"
                        min={3}
                        max={60}
                        value={probeCfg.poll_interval}
                        onChange={(e) =>
                          patch((draft) => {
                            if (!draft.probe) draft.probe = { ...DEFAULT_PROBE }
                            draft.probe.poll_interval = e.target.value
                          })
                        }
                      />
                    </div>
                    <div className="field">
                      <label htmlFor="probePingHours">延迟色块默认窗口</label>
                      <select
                        id="probePingHours"
                        className="select"
                        value={probeCfg.ping_hours}
                        onChange={(e) =>
                          patch((draft) => {
                            if (!draft.probe) draft.probe = { ...DEFAULT_PROBE }
                            draft.probe.ping_hours = e.target.value
                          })
                        }
                      >
                        <option value="1">最近 1 小时</option>
                        <option value="6">最近 6 小时（推荐）</option>
                        <option value="24">最近 24 小时</option>
                        <option value="168">最近 7 天</option>
                      </select>
                    </div>
                  </div>

                  <Switch
                    label="按公网 IP / 别名自动匹配实例"
                    hint="优先精确匹配公网 IPv4/IPv6，其次按归一化名称匹配；也可在「实例管理 → 编辑」中为单台实例手动指定或取消绑定。"
                    checked={probeCfg.auto_match}
                    onChange={(value) =>
                      patch((draft) => {
                        if (!draft.probe) draft.probe = { ...DEFAULT_PROBE }
                        draft.probe.auto_match = value
                      })
                    }
                  />

                  <div className="test-row">
                    <button
                      type="button"
                      className="btn"
                      onClick={() => void testProbe()}
                      disabled={testing !== '' || !probeCfg.url.trim()}
                    >
                      {testing === 'probe' ? (
                        <LoaderCircle size={14} className="spin" />
                      ) : (
                        <RefreshCw size={14} />
                      )}
                      测试连接并预览匹配
                    </button>
                  </div>

                  {probePreview?.ok && probePreview.matches && probePreview.matches.length > 0 && (
                    <table className="probe-match-table tnum">
                      <thead>
                        <tr>
                          <th>ECS 实例</th>
                          <th>匹配探针节点</th>
                          <th>方式</th>
                          <th>状态</th>
                        </tr>
                      </thead>
                      <tbody>
                        {probePreview.matches.map((m) => {
                          const tag = MATCH_MODE_TAG[m.match_mode] ?? {
                            label: m.match_mode,
                            tone: 'gray' as const,
                          }
                          return (
                            <tr key={m.server_id}>
                              <td>{m.server_label}</td>
                              <td>{m.node_name || '—'}</td>
                              <td>
                                <Badge tone={tag.tone} dot={false}>
                                  {tag.label}
                                </Badge>
                              </td>
                              <td>
                                {m.node_id > 0 ? (
                                  <Badge tone={m.node_online ? 'green' : 'gray'}>
                                    {m.node_online ? '在线' : '离线'}
                                  </Badge>
                                ) : (
                                  '—'
                                )}
                              </td>
                            </tr>
                          )
                        })}
                      </tbody>
                    </table>
                  )}
                </div>

                <div className="ops-card">
                  <div className="section-head">
                    <h2>
                      <ShieldCheck size={13} /> 实时带宽护盾与双轨权责
                    </h2>
                    <span className="section-desc">
                      利用探针秒级反馈补齐阿里云 CDT 账单延迟窗口
                    </span>
                  </div>

                  <div className="grid-2">
                    <div className="field">
                      <label htmlFor="probeBurstMbps">突发上行告警阈值（MB/s，0 = 关闭）</label>
                      <input
                        id="probeBurstMbps"
                        className="input"
                        type="number"
                        min={0}
                        step="any"
                        value={probeCfg.burst_mbps}
                        onChange={(e) =>
                          patch((draft) => {
                            if (!draft.probe) draft.probe = { ...DEFAULT_PROBE }
                            draft.probe.burst_mbps = e.target.value
                          })
                        }
                      />
                      <div className="probe-presets">
                        {[
                          { v: '0', label: '关闭' },
                          { v: '10', label: '10 MB/s' },
                          { v: '20', label: '20 MB/s' },
                          { v: '50', label: '50 MB/s' },
                        ].map((p) => (
                          <button
                            key={p.v}
                            type="button"
                            className={`probe-preset-btn${
                              Number(probeCfg.burst_mbps || 0) === Number(p.v) ? ' on' : ''
                            }`}
                            onClick={() =>
                              patch((draft) => {
                                if (!draft.probe) draft.probe = { ...DEFAULT_PROBE }
                                draft.probe.burst_mbps = p.v
                              })
                            }
                          >
                            {p.label}
                          </button>
                        ))}
                      </div>
                    </div>
                    <div className="field">
                      <label htmlFor="probeBurstSec">持续触发时长（秒，15–600）</label>
                      <input
                        id="probeBurstSec"
                        className="input"
                        type="number"
                        min={15}
                        max={600}
                        value={probeCfg.burst_seconds}
                        onChange={(e) =>
                          patch((draft) => {
                            if (!draft.probe) draft.probe = { ...DEFAULT_PROBE }
                            draft.probe.burst_seconds = e.target.value
                          })
                        }
                      />
                      <div className="hint">同台实例告警后冷却 30 分钟，防止刷屏。</div>
                    </div>
                  </div>

                  <div className="probe-caution-box">
                    <TriangleAlert size={15} />
                    <div>
                      <strong>双轨口径说明：</strong>
                      阿里云 CDT 官方接口只计公网出向计费流量，是默认唯一的超限停机权威依据；Monitor
                      探针读取系统网卡计数（可能包含内网、重传或重启归零）。下方「探针辅助预停机」默认关闭，仅建议在大流量突发且担心账单延迟扣费时开启。
                    </div>
                  </div>

                  <Switch
                    label="启用探针辅助预停机护盾（滞后窗双轨校准）"
                    hint="按 15 分钟滞后窗保留在途未入账流量并合并同账号同池多机增量；撞线瞬间立刻向阿里云 CDT 实时复核，挂 15 分钟临时锁防保活拉起，换班/均衡组自动无感故障转移。"
                    checked={probeCfg.assist_stop}
                    onChange={(value) =>
                      patch((draft) => {
                        if (!draft.probe) draft.probe = { ...DEFAULT_PROBE }
                        draft.probe.assist_stop = value
                      })
                    }
                  />

                  <Switch
                    label="按余量动态变频校准官方 CDT"
                    hint="探针在线且全员余量充裕时拉长至 5 分钟低频巡航；余量进入警戒区、高速出向（预计 30 分钟内触顶）或触发临时锁时自动加密至 30 秒高频校准。"
                    checked={Boolean(probeCfg.adaptive_poll)}
                    onChange={(value) =>
                      patch((draft) => {
                        if (!draft.probe) draft.probe = { ...DEFAULT_PROBE }
                        draft.probe.adaptive_poll = value
                      })
                    }
                  />
                </div>
              </div>
            )}

            {(tab === 'account' || tab === 'security') && (
              <SecurityPanel
                section={tab}
                newUsername={newUsername}
                newPassword={newPassword}
                onUsernameChange={setNewUsername}
                onPasswordChange={setNewPassword}
              />
            )}

            {(tab === 'ops' || tab === 'backup') && (
              <BackupOpsPanel section={tab} onRestored={onSaved} />
            )}

            {tab === 'about' && (
              <AboutPanel
                repo={form.repo ?? ''}
                version={form.version ?? ''}
                initialProxy={form.update_github_proxy ?? ''}
              />
            )}

            {testResult && (
              <div
                className="auth-error"
                style={{
                  background: testResult.startsWith('✅') ? 'var(--green-soft)' : 'var(--red-soft)',
                  color: testResult.startsWith('✅') ? 'var(--green)' : 'var(--red)',
                }}
              >
                {testResult}
              </div>
            )}

            {error && (
              <div className="auth-error">
                <TriangleAlert size={14} />
                {error}
              </div>
            )}
          </div>

          {tab !== 'about' && tab !== 'ops' && tab !== 'backup' && tab !== 'security' && (
            <div className="settings-actions">
              <span className="foot-note">改动在点「保存」后生效</span>
              <span className="spacer" />
              <button className="btn primary" onClick={save} disabled={busy}>
                {busy ? <LoaderCircle size={14} className="spin" /> : <Save size={14} />}
                保存
              </button>
            </div>
          )}
        </div>
      </div>
    </>
  )
}

function NotificationPreview() {
  const [channel, setChannel] = useState<'telegram' | 'bark' | 'email'>('telegram')
  const [scene, setScene] = useState<'shift' | 'failover' | 'breaker' | 'daily'>('shift')

  const samples = {
    shift: {
      tone: 'ok' as const,
      badge: '联合换班',
      mark: '●',
      title: 'CDT 换班完成 · 换班组：港新联合',
      lead: '当前班次  第 2 班（12:00–24:00）',
      barkLevel: 'active',
      blocks: [
        {
          head: '🟢 当班实例  香港-主力',
          rows: [
            ['实例', 'i-j6c8a001', true],
            ['地址', '47.243.12.32', true],
            ['解析', '已同步', false],
            ['地域', '中国香港', false],
            ['流量', '148.62 GB', false],
            ['状态', '运行中', false],
          ],
        },
        {
          head: '⚪ 停机实例  香港-备用',
          rows: [
            ['实例', 'i-j6c8a002', true],
            ['地址', '47.243.13.33', true],
            ['地域', '中国香港', false],
            ['流量', '121.35 GB', false],
            ['状态', '已停机（节省停机）', false],
          ],
        },
      ],
    },
    failover: {
      tone: 'warn' as const,
      badge: '故障转移',
      mark: '▲',
      title: 'CDT 故障转移 · 换班组：港新联合',
      lead: '当班实例流量已达停机阈值，已平滑切换至备用实例。',
      barkLevel: 'active',
      blocks: [
        {
          head: '🟢 接替实例  新加坡-二线',
          rows: [
            ['实例', 'i-t4n9b003', true],
            ['地址', '47.243.14.34', true],
            ['解析', '已同步', false],
            ['地域', '新加坡', false],
            ['流量', '96.08 GB', false],
            ['状态', '运行中', false],
          ],
        },
        {
          head: '⚪ 超限实例  香港-主力',
          rows: [
            ['实例', 'i-j6c8a001', true],
            ['地址', '47.243.12.32', true],
            ['地域', '中国香港', false],
            ['流量', '189.40 GB', false],
            ['状态', '已停机（节省停机）', false],
          ],
        },
      ],
    },
    breaker: {
      tone: 'danger' as const,
      badge: '全局熔断',
      mark: '■',
      title: 'CDT 全局熔断 · 换班组：港新联合',
      lead: '双实例流量均已达停机阈值，已触发全局熔断，均已节省停机。',
      barkLevel: 'timeSensitive · 穿透专注模式',
      blocks: [
        {
          head: '⚪ 香港-主力',
          rows: [
            ['实例', 'i-j6c8a001', true],
            ['地址', '47.243.12.32', true],
            ['地域', '中国香港', false],
            ['已用', '189.40 GB（阈值 188 GB）', false],
            ['状态', '已停机（节省停机）', false],
          ],
        },
      ],
    },
    daily: {
      tone: 'info' as const,
      badge: '每日简报',
      mark: '◆',
      title: 'CDT Guard 每日运行简报',
      lead: '共纳管 3 台实例（1 台运行中） · 09:00',
      barkLevel: 'active',
      blocks: [
        {
          head: '🟢 香港-主力',
          rows: [
            ['实例', 'i-j6c8a001', true],
            ['地域', '中国香港', false],
            ['账单', '¥12.34  ·  余额 ¥1234.56', false],
            ['流量', '148.62 / 200 GB（余 51.38 GB）', false],
            ['占比', '74.3%  🟡 注意', false],
          ],
        },
      ],
    },
  }

  const cur = samples[scene]

  return (
    <div className="np-wrap">
      <div className="np-toolbar">
        <Segmented
          value={channel}
          onChange={(v) => setChannel(v as 'telegram' | 'bark' | 'email')}
          options={[
            { value: 'telegram', label: 'Telegram' },
            { value: 'bark', label: 'Bark（iOS）' },
            { value: 'email', label: 'HTML 邮件' },
          ]}
        />
        <Segmented
          value={scene}
          onChange={(v) => setScene(v as 'shift' | 'failover' | 'breaker' | 'daily')}
          options={[
            { value: 'shift', label: '换班完成' },
            { value: 'failover', label: '故障转移' },
            { value: 'breaker', label: '全局熔断' },
            { value: 'daily', label: '每日简报' },
          ]}
        />
      </div>

      {channel === 'bark' ? (
        <div className={`np-card np-bark tone-${cur.tone}`}>
          <div className="np-bark-top">
            <span className="np-brand-mark">CDT</span>
            <span className="np-bark-app">CDT Guard</span>
            <span className="np-pill">{cur.barkLevel}</span>
            <span className="np-time tnum">刚刚</span>
          </div>
          <div className="np-bark-title">{cur.title}</div>
          <div className="np-bark-body">
            <div>{cur.lead}</div>
            {cur.blocks.map((blk) => (
              <div key={blk.head} className="np-bark-blk">
                <strong>{blk.head}</strong>
                {blk.rows.slice(0, 4).map(([k, v]) => (
                  <div key={String(k)}>
                    {k}：{v}
                  </div>
                ))}
              </div>
            ))}
          </div>
        </div>
      ) : (
        <div className={`np-card np-${channel} tone-${cur.tone}`}>
          <div className="np-stripe" />
          <div className="np-head">
            <span className={`np-dot tone-${cur.tone}`} />
            <strong>CDT Guard</strong>
            <span className="np-ch-sub">
              {channel === 'telegram' ? 'Telegram Bot' : 'SMTP HTML 邮件卡片'}
            </span>
            <span className={`np-badge tone-${cur.tone}`}>{cur.badge}</span>
          </div>
          <div className="np-body">
            <div className="np-title">
              {channel === 'telegram' && <span className={`np-mark tone-${cur.tone}`}>{cur.mark}</span>}
              {cur.title}
            </div>
            <div className="np-lead">{cur.lead}</div>
            {cur.blocks.map((blk) => (
              <div key={blk.head} className="np-block">
                <div className="np-block-head">{blk.head}</div>
                {blk.rows.map(([k, v, isCode]) => (
                  <div key={String(k)} className="np-row">
                    <span className="np-key">{k}</span>
                    {isCode ? <code className="np-code">{v}</code> : <span className="tnum">{v}</span>}
                  </div>
                ))}
              </div>
            ))}
          </div>
          {channel === 'email' && (
            <div className="np-foot">由 CDT Guard 自动巡检推送 · 可在面板「系统设置 → 通知」调整规则</div>
          )}
        </div>
      )}

      <div className="hint" style={{ margin: 0 }}>
        所有渠道共享统一「墨池 · Claude」编辑排版语义：Telegram 渲染等宽结构卡片、Bark 自动精简适配 iOS 锁屏并支持紧急告警穿透专注模式、邮件内置暖宣纸 HTML 卡片模板。
      </div>
    </div>
  )
}

function SecurityPanel({
  section,
  newUsername,
  newPassword,
  onUsernameChange,
  onPasswordChange,
}: {
  section: 'account' | 'security'
  newUsername: string
  newPassword: string
  onUsernameChange: (v: string) => void
  onPasswordChange: (v: string) => void
}) {
  const [tokens, setTokens] = useState<ApiTokenItem[]>([])
  const [tokName, setTokName] = useState('')
  const [tokScope, setTokScope] = useState<'readonly' | 'admin'>('readonly')
  const [newToken, setNewToken] = useState('')
  const [copied, setCopied] = useState(false)
  const [tokBusy, setTokBusy] = useState(false)
  const [msg, setMsg] = useState('')
  const [err, setErr] = useState('')

  async function loadTokens() {
    try {
      const res = await api<{ items: ApiTokenItem[] }>('/api/v1/tokens')
      setTokens(res.items ?? [])
    } catch {
      /* ignore */
    }
  }

  useEffect(() => {
    void loadTokens()
  }, [])

  async function createToken() {
    if (!tokName.trim()) return
    setTokBusy(true)
    setErr('')
    setMsg('')
    try {
      const created = await post<ApiTokenItem>('/api/v1/tokens', {
        name: tokName.trim(),
        scope: tokScope,
      })
      setNewToken(created.token || '')
      setTokName('')
      await loadTokens()
      setMsg('API Token 已生成，明文仅显示一次，请立即保存')
    } catch (e) {
      setErr(e instanceof Error ? e.message : '创建失败')
    } finally {
      setTokBusy(false)
    }
  }

  async function revokeToken(id: number) {
    setErr('')
    setMsg('')
    try {
      await del(`/api/v1/tokens/${id}`)
      await loadTokens()
      setMsg('API Token 已吊销')
    } catch (e) {
      setErr(e instanceof Error ? e.message : '吊销失败')
    }
  }

  async function copyToken() {
    if (!newToken) return
    try {
      await navigator.clipboard.writeText(newToken)
      setCopied(true)
      window.setTimeout(() => setCopied(false), 1800)
    } catch {
      /* ignore */
    }
  }

  return (
    <div className="ops-stack">
      {section === 'account' && (
      <div>
        <div className="section-head">
          <h2>
            <UserRound size={14} /> 管理员登录凭证
          </h2>
          <span className="section-sub">修改后其它已登录设备将退出</span>
        </div>
        <div className="account-card ops-card">
          <div className="grid-2">
            <div className="field">
              <label htmlFor="newuser">管理员用户名</label>
              <input
                id="newuser"
                className="input"
                value={newUsername}
                onChange={(event) => onUsernameChange(event.target.value)}
                placeholder="至少 3 个字符"
                autoComplete="username"
              />
            </div>
            <div className="field">
              <label htmlFor="newpw">新登录密码</label>
              <input
                id="newpw"
                className="input"
                type="password"
                value={newPassword}
                onChange={(event) => onPasswordChange(event.target.value)}
                placeholder="留空表示不修改，至少 10 个字符"
                autoComplete="new-password"
              />
            </div>
          </div>
          <div className="hint">
            支持 PBKDF2-SHA256 慢哈希与会话防篡改校验；改完后点击页面底部「保存」按钮生效。
          </div>
        </div>
      </div>
      )}

      {section === 'security' && (
      <div>
        <div className="section-head">
          <h2>
            <KeyRound size={14} /> 外部 API Token
          </h2>
          <span className="section-sub">即时生效 · 数据库仅存 SHA-256 哈希</span>
        </div>

        <div className="account-card ops-card">
          <div className="grid-2">
            <div className="field">
              <label htmlFor="tokName">Token 名称</label>
              <input
                id="tokName"
                className="input"
                value={tokName}
                onChange={(e) => setTokName(e.target.value)}
                placeholder="例如 prometheus-scrape"
              />
            </div>
            <div className="field">
              <label>权限范围</label>
              <Segmented
                value={tokScope}
                options={[
                  { value: 'readonly', label: '只读（推荐）' },
                  { value: 'admin', label: '完全管理' },
                ]}
                onChange={(v) => setTokScope(v as 'readonly' | 'admin')}
              />
            </div>
          </div>

          <div className="ops-action-row">
            <button
              type="button"
              className="btn primary"
              onClick={() => void createToken()}
              disabled={tokBusy || !tokName.trim()}
            >
              {tokBusy ? <LoaderCircle size={14} className="spin" /> : <Plus size={14} />}
              生成 Token
            </button>
            <span className="hint" style={{ margin: 0 }}>
              输入名称后点击生成；Token 仅在创建瞬间展示明文。
            </span>
          </div>

          {newToken && (
            <div className="ops-token-reveal">
              <code className="mono">{newToken}</code>
              <button type="button" className="btn sm" onClick={() => void copyToken()}>
                {copied ? <Check size={13} /> : <Copy size={13} />}
                {copied ? '已复制' : '复制'}
              </button>
            </div>
          )}

          {tokens.length > 0 ? (
            <div className="ops-token-list">
              {tokens.map((t) => (
                <div key={t.id} className="ops-token-row">
                  <div className="ops-token-main">
                    <strong>{t.name}</strong>
                    <code className="mono">{t.prefix}</code>
                    <Badge tone={t.scope === 'admin' ? 'amber' : 'blue'}>
                      {t.scope === 'admin' ? '管理' : '只读'}
                    </Badge>
                  </div>
                  <button
                    type="button"
                    className="btn ghost icon sm"
                    title="吊销该 Token"
                    onClick={() => void revokeToken(t.id)}
                  >
                    <Trash2 size={13} style={{ color: 'var(--red)' }} />
                  </button>
                </div>
              ))}
            </div>
          ) : (
            <div className="hint" style={{ margin: 0 }}>
              暂未签发外部 API Token。建议为 Prometheus 抓取创建「只读」权限的独立凭证。
            </div>
          )}
        </div>
      </div>
      )}

      {msg && (
        <div
          className="auth-error"
          style={{ background: 'var(--green-soft)', color: 'var(--green)' }}
        >
          {msg}
        </div>
      )}
      {err && (
        <div className="auth-error">
          <TriangleAlert size={14} />
          {err}
        </div>
      )}
    </div>
  )
}

function BackupOpsPanel({
  section,
  onRestored,
}: {
  section: 'ops' | 'backup'
  onRestored: (message: string) => void
}) {
  const [exportPass, setExportPass] = useState('')
  const [importPass, setImportPass] = useState('')
  const [importMode, setImportMode] = useState<'merge' | 'replace'>('merge')
  const [importRaw, setImportRaw] = useState('')
  const [importFile, setImportFile] = useState('')
  const [bakBusy, setBakBusy] = useState(false)
  const [copiedKey, setCopiedKey] = useState('')
  const [msg, setMsg] = useState('')
  const [err, setErr] = useState('')

  // ECS 失联自保保险丝（折叠式生成器，默认「阻断非 SSH 出向」）
  const [fuseOpen, setFuseOpen] = useState(false)
  const [fuseServers, setFuseServers] = useState<
    { id: number; label: string; instance_id: string; threshold_gb: number }[]
  >([])
  const [fuseLoaded, setFuseLoaded] = useState(false)
  const [fuseServerId, setFuseServerId] = useState<number>(0)
  const [fuseUrl, setFuseUrl] = useState(() => window.location.origin)
  const [fuseToken, setFuseToken] = useState('')
  const [fuseAction, setFuseAction] = useState<'block_outbound' | 'rate_limit' | 'poweroff'>(
    'block_outbound',
  )
  const [fuseMode, setFuseMode] = useState<'threshold' | 'timeout'>('threshold')
  const [fuseGrace, setFuseGrace] = useState('15')
  const [fuseSshPort, setFuseSshPort] = useState('22')
  const [fuseRate, setFuseRate] = useState('1')
  const [fuseBusy, setFuseBusy] = useState(false)
  const [fuseTokBusy, setFuseTokBusy] = useState(false)
  const [fuseShowCode, setFuseShowCode] = useState(false)
  const [fuseResult, setFuseResult] = useState<{
    server_id: number
    label: string
    install_cmd: string
    uninstall_cmd: string
    script: string
  } | null>(null)

  const promSnippet = `curl -H "Authorization: Bearer cdt_你的Token" ${window.location.origin}/metrics`

  useEffect(() => {
    if (!fuseOpen || fuseLoaded) return
    setFuseLoaded(true)
    void api<{ items: { id: number; label: string; instance_id: string; threshold_gb: number }[] }>(
      '/api/v1/servers',
    )
      .then((res) => {
        const list = res.items || []
        setFuseServers(list)
        if (list.length > 0) setFuseServerId((cur) => cur || list[0].id)
      })
      .catch(() => {
        /* 忽略加载失败，保留重试空间 */
      })
  }, [fuseOpen, fuseLoaded])

  async function issueFuseToken() {
    setFuseTokBusy(true)
    setErr('')
    setMsg('')
    try {
      const target = fuseServers.find((s) => s.id === fuseServerId)
      const suffix = target ? target.label.replace(/[^\w\u4e00-\u9fa5-]/g, '').slice(0, 12) : 'ecs'
      const created = await post<ApiTokenItem>('/api/v1/tokens', {
        name: `fuse-${suffix || 'ecs'}-${new Date().toISOString().slice(5, 10).replace('-', '')}`,
        scope: 'readonly',
      })
      if (created.token) {
        setFuseToken(created.token)
        setMsg(`已签发只读 Token「${created.name}」并自动填入（可在「安全」中随时吊销）`)
      }
    } catch (e) {
      setErr(e instanceof Error ? e.message : '签发 Token 失败')
    } finally {
      setFuseTokBusy(false)
    }
  }

  async function generateFuse() {
    if (!fuseServerId) {
      setErr('请先添加至少一台 ECS 实例')
      return
    }
    setFuseBusy(true)
    setErr('')
    setMsg('')
    try {
      const res = await post<{
        server_id: number
        label: string
        install_cmd: string
        uninstall_cmd: string
        script: string
      }>('/api/v1/fuse/script', {
        server_id: fuseServerId,
        guard_url: fuseUrl.trim(),
        api_token: fuseToken.trim(),
        action: fuseAction,
        trigger_mode: fuseMode,
        grace_minutes: Number(fuseGrace || 15),
        ssh_port: Number(fuseSshPort || 22),
        rate_mbps: Number(fuseRate || 1),
      })
      setFuseResult(res)
      setFuseShowCode(false)
    } catch (e) {
      setErr(e instanceof Error ? e.message : '生成脚本失败')
    } finally {
      setFuseBusy(false)
    }
  }

  function copyText(key: string, value: string) {
    void navigator.clipboard?.writeText(value)
    setCopiedKey(key)
    window.setTimeout(() => setCopiedKey((cur) => (cur === key ? '' : cur)), 1800)
  }

  async function doExport() {
    if (exportPass.length < 8) {
      setErr('备份口令至少需要 8 个字符')
      return
    }
    setBakBusy(true)
    setErr('')
    setMsg('')
    try {
      const envelope = await post<Record<string, unknown>>('/api/v1/backup/export', {
        passphrase: exportPass,
      })
      const blob = new Blob([JSON.stringify(envelope, null, 2)], { type: 'application/json' })
      const url = URL.createObjectURL(blob)
      const a = document.createElement('a')
      const stamp = new Date().toISOString().slice(0, 10).replace(/-/g, '')
      a.href = url
      a.download = `cdt-guard-backup-${stamp}.json`
      a.click()
      URL.revokeObjectURL(url)
      setExportPass('')
      setMsg('加密配置备份已导出（PBKDF2-SHA256 + AES-256-GCM）')
    } catch (e) {
      setErr(e instanceof Error ? e.message : '导出失败')
    } finally {
      setBakBusy(false)
    }
  }

  async function doImport() {
    if (!importRaw || !importPass) {
      setErr('请选择备份文件并填写解密口令')
      return
    }
    setBakBusy(true)
    setErr('')
    setMsg('')
    try {
      const res = await post<{
        servers: number
        keepalives: number
        groups: number
        balances: number
        dns_records: number
      }>('/api/v1/backup/import', {
        backup: importRaw,
        passphrase: importPass,
        mode: importMode,
      })
      setImportPass('')
      setImportRaw('')
      setImportFile('')
      onRestored(
        `备份已恢复：实例 ${res.servers} 台、保活 ${res.keepalives}、换班组 ${res.groups}、均衡组 ${res.balances}、DNS ${res.dns_records}`,
      )
    } catch (e) {
      setErr(e instanceof Error ? e.message : '恢复失败')
    } finally {
      setBakBusy(false)
    }
  }

  return (
    <div className="ops-stack">
      {section === 'backup' && (
      <div>
        <div className="section-head">
          <h2>
            <DatabaseBackup size={14} /> 加密配置备份与恢复
          </h2>
          <span className="section-sub">PBKDF2-SHA256 + AES-256-GCM</span>
        </div>

        <div className="account-card ops-card">
          <div className="field" style={{ marginBottom: 0 }}>
            <label htmlFor="exportPass">导出加密备份（自定义备份口令，至少 8 位）</label>
            <div className="ops-inline-input">
              <input
                id="exportPass"
                className="input"
                type="password"
                value={exportPass}
                onChange={(e) => setExportPass(e.target.value)}
                placeholder="输入用于加密备份文件的口令"
                autoComplete="new-password"
              />
              <button
                type="button"
                className="btn primary"
                onClick={() => void doExport()}
                disabled={bakBusy || exportPass.length < 8}
              >
                {bakBusy ? <LoaderCircle size={14} className="spin" /> : <Download size={14} />}
                导出备份
              </button>
            </div>
            <div className="hint">
              包含所有实例（含 AK/SK）、保活、换班组、均衡组、DNS 绑定与系统设置；新机器可直接解密导入。
            </div>
          </div>

          <hr className="ops-divider" />

          <div className="grid-2">
            <div className="field">
              <label htmlFor="bakFile">选择加密备份文件（.json）</label>
              <input
                id="bakFile"
                className="input"
                type="file"
                accept=".json,application/json"
                onChange={(e) => {
                  const file = e.target.files?.[0]
                  if (!file) return
                  setImportFile(file.name)
                  const reader = new FileReader()
                  reader.onload = () => setImportRaw(String(reader.result || ''))
                  reader.readAsText(file)
                }}
              />
              {importFile && <div className="hint">已选择：{importFile}</div>}
            </div>
            <div className="field">
              <label htmlFor="importPass">备份解密口令</label>
              <input
                id="importPass"
                className="input"
                type="password"
                value={importPass}
                onChange={(e) => setImportPass(e.target.value)}
                placeholder="输入导出时设置的口令"
                autoComplete="off"
              />
            </div>
          </div>

          <div className="ops-action-row">
            <Segmented
              value={importMode}
              options={[
                { value: 'merge', label: '合并导入' },
                { value: 'replace', label: '清空并覆盖恢复' },
              ]}
              onChange={(v) => setImportMode(v as 'merge' | 'replace')}
            />
            <button
              type="button"
              className="btn primary"
              onClick={() => void doImport()}
              disabled={bakBusy || !importRaw || !importPass}
            >
              {bakBusy ? <LoaderCircle size={14} className="spin" /> : <Upload size={14} />}
              开始恢复
            </button>
          </div>
        </div>
      </div>
      )}

      {section === 'ops' && (
      <div>
        <div className="section-head">
          <h2>
            <Activity size={14} /> 监控指标与运维端点
          </h2>
        </div>

        <div className="account-card ops-card">
          <div className="ops-endpoint-grid">
            <div className="ops-endpoint-item">
              <span className="ops-endpoint-label">Prometheus 指标端点</span>
              <code className="mono">GET /metrics</code>
              <span className="hint" style={{ margin: 0 }}>
                暴露各实例当月用量、配额、阈值、运行状态、账单与余额；请在「安全」签发只读 API Token。
              </span>
            </div>
            <div className="ops-endpoint-item">
              <span className="ops-endpoint-label">服务健康探活</span>
              <code className="mono">GET /api/health</code>
              <span className="hint" style={{ margin: 0 }}>
                免鉴权轻量探活，返回当前版本与服务状态；采样历史默认保留 90 天（可通过{' '}
                <code>CDT_SAMPLE_RETAIN_DAYS</code> 调整）。
              </span>
            </div>
          </div>

          <div className="update-cmd-row">
            <span className="update-cmd-label">抓取示例</span>
            <code className="mono">{promSnippet}</code>
            <button
              type="button"
              className="btn ghost icon sm"
              title="复制示例命令"
              onClick={() => copyText('prom', promSnippet)}
            >
              {copiedKey === 'prom' ? <Check size={12} /> : <Copy size={12} />}
            </button>
          </div>
        </div>
      </div>
      )}

      {section === 'ops' && (
      <div className="probe-guide">
        <button
          type="button"
          className="probe-guide-toggle"
          aria-expanded={fuseOpen}
          onClick={() => setFuseOpen((v) => !v)}
        >
          <span>
            <strong style={{ display: 'inline-flex', alignItems: 'center', gap: 6, fontWeight: 600 }}>
              <ShieldCheck size={14} style={{ color: 'var(--accent)', flexShrink: 0 }} />
              ECS 失联自保保险丝
            </strong>
            <em>CDT Guard 宕机时自动阻断非 SSH 出向 · 恢复自愈</em>
          </span>
          {fuseOpen ? <ChevronUp size={14} /> : <ChevronDown size={14} />}
        </button>

        {fuseOpen && (
          <div className="probe-guide-body fuse-form ops-card" style={{ background: 'transparent', border: 0 }}>
            <div className="grid-2">
              <div className="field">
                <label htmlFor="fuseSrv">目标 ECS 实例</label>
                <select
                  id="fuseSrv"
                  className="select"
                  value={fuseServerId}
                  onChange={(e) => {
                    setFuseServerId(Number(e.target.value))
                    setFuseResult(null)
                  }}
                >
                  {fuseServers.length === 0 ? (
                    <option value={0}>暂无实例</option>
                  ) : (
                    fuseServers.map((s) => (
                      <option key={s.id} value={s.id}>
                        {s.label}（{s.instance_id} · 阈值 {s.threshold_gb} GB）
                      </option>
                    ))
                  )}
                </select>
              </div>
              <div className="field">
                <label htmlFor="fuseUrl">CDT Guard 访问地址（ECS 可达）</label>
                <input
                  id="fuseUrl"
                  className="input mono"
                  value={fuseUrl}
                  onChange={(e) => {
                    setFuseUrl(e.target.value)
                    setFuseResult(null)
                  }}
                  placeholder="https://guard.example.com"
                />
              </div>
            </div>

            <div className="grid-2">
              <div className="field">
                <label>触发模式</label>
                <Segmented
                  value={fuseMode}
                  options={[
                    { value: 'threshold', label: '达线熔断（推荐）' },
                    { value: 'timeout', label: '超时即熔断' },
                  ]}
                  onChange={(v) => {
                    setFuseMode(v as 'threshold' | 'timeout')
                    setFuseResult(null)
                  }}
                />
                <div className="hint">
                  {fuseMode === 'threshold'
                    ? '连续失联满宽限且估算总流量撞上停机阈值才熔断，未达线照常跑。'
                    : '只要连续失联满宽限时长，无论当前流量多少直接执行保护。'}
                </div>
              </div>
              <div className="field">
                <label>保护动作</label>
                <Segmented
                  value={fuseAction}
                  options={[
                    { value: 'block_outbound', label: '阻断非 SSH 出向' },
                    { value: 'rate_limit', label: '限速' },
                    { value: 'poweroff', label: '软停机' },
                  ]}
                  onChange={(v) => {
                    setFuseAction(v as 'block_outbound' | 'rate_limit' | 'poweroff')
                    setFuseResult(null)
                  }}
                />
                <div className="hint">
                  {fuseAction === 'block_outbound'
                    ? '放行 SSH、DNS、内网与心跳目标；CDT Guard 上线后自动解封。'
                    : fuseAction === 'rate_limit'
                      ? '用 tc 限制公网出向速率（1 Mbps ≈ 0.45 GB/h），恢复自动解限。'
                      : '直接执行系统关机停流量（注：内部关机在阿里云侧为普通停机）。'}
                </div>
              </div>
            </div>

            <div className="grid-2">
              <div className="field">
                <label htmlFor="fuseGrace">失联宽限（分钟，6–1440）</label>
                <input
                  id="fuseGrace"
                  className="input"
                  type="number"
                  min={6}
                  max={1440}
                  value={fuseGrace}
                  onChange={(e) => {
                    setFuseGrace(e.target.value)
                    setFuseResult(null)
                  }}
                />
              </div>
              {fuseAction === 'rate_limit' ? (
                <div className="field">
                  <label htmlFor="fuseRate">出向限速（Mbps）</label>
                  <input
                    id="fuseRate"
                    className="input"
                    type="number"
                    min={0.5}
                    max={100}
                    step={0.5}
                    value={fuseRate}
                    onChange={(e) => {
                      setFuseRate(e.target.value)
                      setFuseResult(null)
                    }}
                  />
                </div>
              ) : (
                <div className="field">
                  <label htmlFor="fuseSsh">SSH 端口（永久放行防锁死）</label>
                  <input
                    id="fuseSsh"
                    className="input"
                    type="number"
                    min={1}
                    max={65535}
                    value={fuseSshPort}
                    onChange={(e) => {
                      setFuseSshPort(e.target.value)
                      setFuseResult(null)
                    }}
                  />
                </div>
              )}
            </div>

            <div className="field">
              <label htmlFor="fuseTok">只读 API Token（零 AK/SK 落盘）</label>
              <div className="ops-inline-input">
                <input
                  id="fuseTok"
                  className="input mono"
                  type="password"
                  autoComplete="off"
                  value={fuseToken}
                  onChange={(e) => {
                    setFuseToken(e.target.value)
                    setFuseResult(null)
                  }}
                  placeholder="粘贴已有只读 Token，或点右侧一键签发"
                />
                <button
                  type="button"
                  className="btn ghost"
                  disabled={fuseTokBusy}
                  onClick={() => void issueFuseToken()}
                >
                  {fuseTokBusy ? <LoaderCircle size={13} className="spin" /> : <KeyRound size={13} />}
                  一键签发只读 Token
                </button>
              </div>
            </div>

            <div className="ops-action-row">
              <button
                type="button"
                className="btn primary"
                disabled={fuseBusy || !fuseServerId}
                onClick={() => void generateFuse()}
              >
                {fuseBusy ? <LoaderCircle size={14} className="spin" /> : <ShieldCheck size={14} />}
                生成安装命令
              </button>
              <span className="hint" style={{ margin: 0 }}>
                纯 POSIX sh + cron（每 3 分钟），兼容 Alpine Linux 与 Debian / Ubuntu
              </span>
            </div>

            {fuseResult && (
              <div className="update-cmd-group" style={{ gap: 10, paddingTop: 10 }}>
                <div className="update-cmd-row">
                  <span className="update-cmd-label">一键安装（root）</span>
                  <code className="mono">{fuseResult.install_cmd}</code>
                  <button
                    type="button"
                    className="btn ghost icon sm"
                    title="复制安装命令"
                    onClick={() => copyText('fuse-install', fuseResult.install_cmd)}
                  >
                    {copiedKey === 'fuse-install' ? <Check size={12} /> : <Copy size={12} />}
                  </button>
                </div>
                <div className="update-cmd-row">
                  <span className="update-cmd-label">一键卸载清理</span>
                  <code className="mono">{fuseResult.uninstall_cmd}</code>
                  <button
                    type="button"
                    className="btn ghost icon sm"
                    title="复制卸载命令"
                    onClick={() => copyText('fuse-uninstall', fuseResult.uninstall_cmd)}
                  >
                    {copiedKey === 'fuse-uninstall' ? <Check size={12} /> : <Copy size={12} />}
                  </button>
                </div>
                <div className="probe-guide-foot">
                  <span>
                    首次握手成功才布防；随时可 SSH 执行{' '}
                    <code>/usr/local/bin/cdt-guard-fuse.sh --status</code> 或 <code>--reset</code>
                  </span>
                  <button
                    type="button"
                    className="btn ghost sm"
                    onClick={() => setFuseShowCode((v) => !v)}
                  >
                    {fuseShowCode ? '收起脚本源码' : '查看脚本源码'}
                  </button>
                </div>
                {fuseShowCode && (
                  <div className="probe-guide-code">
                    <button
                      type="button"
                      className="btn ghost sm probe-guide-copy"
                      onClick={() => copyText('fuse-script', fuseResult.script)}
                    >
                      {copiedKey === 'fuse-script' ? <Check size={12} /> : <Copy size={12} />}
                      {copiedKey === 'fuse-script' ? '已复制' : '复制'}
                    </button>
                    <pre style={{ maxHeight: 280, overflowY: 'auto' }}>{fuseResult.script}</pre>
                  </div>
                )}
              </div>
            )}
          </div>
        )}
      </div>
      )}

      {msg && (
        <div
          className="auth-error"
          style={{ background: 'var(--green-soft)', color: 'var(--green)' }}
        >
          {msg}
        </div>
      )}
      {err && (
        <div className="auth-error">
          <TriangleAlert size={14} />
          {err}
        </div>
      )}
    </div>
  )
}

function formatBytes(bytes: number): string {
  if (!bytes || bytes <= 0) return ''
  if (bytes < 1024) return `${bytes} B`
  if (bytes < 1024 * 1024) return `${(bytes / 1024).toFixed(0)} KB`
  return `${(bytes / (1024 * 1024)).toFixed(2)} MB`
}

function AboutPanel({
  repo,
  version,
  initialProxy,
}: {
  repo: string
  version: string
  initialProxy: string
}) {
  const [info, setInfo] = useState<UpdateCheck | null>(null)
  const [status, setStatus] = useState<UpdateStatus | null>(null)
  const [proxy, setProxy] = useState(initialProxy)
  const [checking, setChecking] = useState(false)
  const [error, setError] = useState('')
  const [reconnecting, setReconnecting] = useState(false)
  const [upgradedTo, setUpgradedTo] = useState('')
  const [confirmRollback, setConfirmRollback] = useState(false)
  const [showNotes, setShowNotes] = useState(false)
  const [copiedCmd, setCopiedCmd] = useState('')
  const pollTimer = useRef<number | null>(null)

  useEffect(() => {
    setProxy(initialProxy)
  }, [initialProxy])

  useEffect(() => {
    return () => {
      if (pollTimer.current) window.clearInterval(pollTimer.current)
    }
  }, [])

  function stopPolling() {
    if (pollTimer.current) {
      window.clearInterval(pollTimer.current)
      pollTimer.current = null
    }
  }

  function startHealthWait(targetVer: string) {
    stopPolling()
    setReconnecting(true)
    const started = Date.now()
    let sawDown = false
    pollTimer.current = window.setInterval(() => {
      if (Date.now() - started > 90_000) {
        stopPolling()
        setReconnecting(false)
        setError('等待服务重启超时，请手动刷新页面确认容器状态')
        return
      }
      void fetch('/api/health', { cache: 'no-store' })
        .then((res) => (res.ok ? res.json() : Promise.reject(new Error('not ready'))))
        .then((data: { status?: string; version?: string }) => {
          const liveVer = String(data?.version || '').replace(/^v/i, '')
          const wanted = targetVer.replace(/^v/i, '')
          const elapsed = Date.now() - started
          if (data?.status === 'ok' && (liveVer === wanted || (sawDown && elapsed > 1800) || elapsed > 5000)) {
            stopPolling()
            setReconnecting(false)
            setUpgradedTo(liveVer || wanted)
            window.setTimeout(() => window.location.reload(), 1200)
          }
        })
        .catch(() => {
          sawDown = true
        })
    }, 1100)
  }

  function startStatusPoll() {
    stopPolling()
    pollTimer.current = window.setInterval(() => {
      void api<UpdateStatus>('/api/v1/system/update/status')
        .then((next) => {
          setStatus(next)
          if (next.state === 'restarting') {
            startHealthWait(next.target_version)
          } else if (next.state === 'error') {
            stopPolling()
            setError(next.error || '在线升级失败')
          } else if (next.state === 'idle') {
            stopPolling()
          }
        })
        .catch(() => {
          // 后端可能已经进入优雅重启瞬间断开，直接转为探活等待
          const target = status?.target_version || info?.latest_version || ''
          startHealthWait(target)
        })
    }, 700)
  }

  async function check(force = false) {
    if (!repo) {
      setError('未配置仓库地址')
      return
    }
    setChecking(true)
    setError('')
    try {
      const params = new URLSearchParams()
      if (force) params.set('force', '1')
      if (proxy.trim()) params.set('proxy', proxy.trim())
      const qs = params.toString() ? `?${params.toString()}` : ''
      const data = await api<UpdateCheck>(`/api/v1/system/update${qs}`)
      setInfo(data)
      setStatus(data.upgrade_status)
      if (data.has_update && data.notes) setShowNotes(true)
      if (
        data.upgrade_status &&
        ['checking', 'downloading', 'verifying', 'extracting', 'activating'].includes(
          data.upgrade_status.state,
        )
      ) {
        startStatusPoll()
      } else if (data.upgrade_status?.state === 'restarting') {
        startHealthWait(data.upgrade_status.target_version)
      }
    } catch (err) {
      setError(err instanceof Error ? err.message : '检查更新失败')
    } finally {
      setChecking(false)
    }
  }

  async function applyUpgrade() {
    setError('')
    setConfirmRollback(false)
    try {
      const res = await post<{ ok: boolean; status: UpdateStatus }>('/api/v1/system/update/apply', {
        proxy: proxy.trim(),
      })
      setStatus(res.status)
      startStatusPoll()
    } catch (err) {
      setError(err instanceof Error ? err.message : '启动在线升级失败')
    }
  }

  async function doRollback() {
    setError('')
    setConfirmRollback(false)
    try {
      const res = await post<{ ok: boolean; status: UpdateStatus }>('/api/v1/system/update/rollback')
      setStatus(res.status)
      startHealthWait(res.status.target_version)
    } catch (err) {
      setError(err instanceof Error ? err.message : '版本回滚失败')
    }
  }

  function copyCmd(key: string, cmd: string) {
    void navigator.clipboard?.writeText(cmd)
    setCopiedCmd(key)
    window.setTimeout(() => setCopiedCmd((cur) => (cur === key ? '' : cur)), 1800)
  }

  // 打开「关于」时自动查一次最新版本
  useEffect(() => {
    if (repo) void check(false)
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [repo])

  const upgrading = Boolean(
    reconnecting ||
      (status &&
        ['checking', 'downloading', 'verifying', 'extracting', 'activating', 'restarting'].includes(
          status.state,
        )),
  )
  const curVer = info?.current_version || version || '未知'
  const repoUrl = repo ? `https://github.com/${repo}` : ''
  const dockerCmd =
    info?.docker_upgrade_cmd ||
    `curl -fsSL https://raw.githubusercontent.com/${repo || 'Tumara411/CDT-Guard'}/main/install.sh | sudo bash`
  const composeCmd = info?.compose_upgrade_cmd || 'docker compose pull && docker compose up -d'

  return (
    <div style={{ display: 'flex', flexDirection: 'column', gap: 16 }}>
      <div>
        <h3 className="about-title">关于与在线升级</h3>
      </div>

      {repoUrl && (
        <a
          className="about-repo"
          href={repoUrl}
          target="_blank"
          rel="noopener noreferrer"
          title="打开 GitHub 仓库"
        >
          <Github size={16} />
          <span>{repo}</span>
        </a>
      )}

      <div className="about-versions">
        <div className="about-version-row">
          <span className="about-key">当前版本</span>
          <div style={{ display: 'flex', alignItems: 'center', gap: 8, flexWrap: 'wrap' }}>
            <b className="tnum">v{curVer}</b>
            {info?.running_overlay ? (
              <Badge tone="green">在线热更 · 镜像基线 v{info.builtin_version}</Badge>
            ) : (
              <Badge tone="gray">镜像内置</Badge>
            )}
          </div>
        </div>
        <div className="about-version-row">
          <span className="about-key">最新版本</span>
          {checking ? (
            <span className="about-latest checking">
              <LoaderCircle size={12} className="spin" /> 检查中…
            </span>
          ) : info ? (
            <span className={`about-latest ${info.has_update ? 'newer' : 'latest'}`}>
              <span className="about-latest-meta">
                <span className="about-dot" />
                <span className="tnum">v{info.latest_version}</span>
                <span>{info.has_update ? '（有新版本）' : '（已是最新）'}</span>
              </span>
              {info.bundle_size > 0 && (
                <span className="about-latest-meta" style={{ opacity: 0.75, fontSize: 11 }}>
                  · 升级包 {formatBytes(info.bundle_size)}
                </span>
              )}
              {info.release_url && (
                <a
                  href={info.release_url}
                  target="_blank"
                  rel="noopener noreferrer"
                  style={{ display: 'inline-flex', alignItems: 'center', gap: 3 }}
                  title="查看 GitHub Release"
                >
                  <ExternalLink size={11} />
                </a>
              )}
            </span>
          ) : error ? (
            <span className="about-latest error" title={error}>
              获取失败
            </span>
          ) : (
            <span className="about-latest dim">未检查</span>
          )}
        </div>
      </div>

      {/* 在线升级操作栏 */}
      <div style={{ display: 'flex', alignItems: 'center', gap: 10, flexWrap: 'wrap' }}>
        {info?.has_update && info.can_hot_update && (
          <button
            type="button"
            className="btn primary"
            onClick={() => void applyUpgrade()}
            disabled={upgrading || checking}
          >
            {upgrading ? <LoaderCircle size={14} className="spin" /> : <ArrowUpCircle size={14} />}
            立即在线升级到 v{info.latest_version}
          </button>
        )}
        <button
          type="button"
          className="btn"
          onClick={() => void check(true)}
          disabled={checking || upgrading || !repo}
        >
          {checking ? <LoaderCircle size={14} className="spin" /> : <RefreshCw size={14} />}
          检查更新
        </button>
        {info?.can_rollback && (
          confirmRollback ? (
            <div style={{ display: 'inline-flex', alignItems: 'center', gap: 6 }}>
              <button
                type="button"
                className="btn danger sm"
                onClick={() => void doRollback()}
                disabled={upgrading}
              >
                <RotateCcw size={12} /> 确认回滚到 v{info.previous_version}
              </button>
              <button
                type="button"
                className="btn ghost sm"
                onClick={() => setConfirmRollback(false)}
                disabled={upgrading}
              >
                取消
              </button>
            </div>
          ) : (
            <button
              type="button"
              className="btn ghost"
              onClick={() => setConfirmRollback(true)}
              disabled={upgrading}
            >
              <RotateCcw size={13} /> 回滚到 v{info.previous_version}
            </button>
          )
        )}
      </div>

      {/* 实时升级进度条 */}
      {(upgrading || upgradedTo) && (
        <div className="account-card update-progress-card">
          <div style={{ display: 'flex', alignItems: 'center', justifyContent: 'space-between', gap: 8 }}>
            <strong style={{ fontSize: 13, display: 'inline-flex', alignItems: 'center', gap: 6 }}>
              {upgradedTo ? (
                <>
                  <Check size={14} style={{ color: 'var(--green)' }} /> 已成功切换至 v{upgradedTo}，正在刷新界面…
                </>
              ) : (
                <>
                  <LoaderCircle size={14} className="spin" />
                  {reconnecting
                    ? '服务正在优雅重启，等待新版本响应…'
                    : status?.message || '正在执行在线升级…'}
                </>
              )}
            </strong>
            <span className="tnum" style={{ fontSize: 12, color: 'var(--muted)' }}>
              {upgradedTo ? '100%' : `${status?.progress_pct ?? 0}%`}
            </span>
          </div>
          <div className="update-bar-track">
            <div
              className="update-bar-fill"
              style={{ width: `${upgradedTo ? 100 : Math.max(4, status?.progress_pct ?? 4)}%` }}
            />
          </div>
          {status && status.downloaded_bytes > 0 && status.state === 'downloading' && (
            <div className="hint tnum">
              已下载 {formatBytes(status.downloaded_bytes)}
              {status.total_bytes > 0 ? ` / ${formatBytes(status.total_bytes)}` : ''} · 完成后将自动校验 SHA-256 并原地平滑重启
            </div>
          )}
        </div>
      )}

      {/* 版本存在但无法热更的清晰提示（例如未带 bundle 或禁用了热更） */}
      {info?.has_update && !info.can_hot_update && (
        <div className="hint">
          {info.disabled
            ? '当前容器设置了 CDT_DISABLE_SELF_UPDATE=1，已禁用容器内热升级，请使用下方 Docker 命令更新。'
            : !info.bundle_available
              ? `v${info.latest_version} 未附带在线热更包，请使用下方宿主机 Docker 命令升级。`
              : '当前数据目录不可写，无法落盘热更包，请使用下方 Docker 命令升级。'}
        </div>
      )}

      {error && (
        <div className="auth-error">
          <TriangleAlert size={14} />
          <span>{error}</span>
        </div>
      )}

      {/* 更新日志预览 */}
      {info?.notes && (
        <div className="account-card" style={{ display: 'flex', flexDirection: 'column', gap: 8 }}>
          <div style={{ display: 'flex', alignItems: 'center', justifyContent: 'space-between' }}>
            <strong style={{ fontSize: 13 }}>v{info.latest_version} 更新说明</strong>
            <button
              type="button"
              className="btn ghost sm"
              onClick={() => setShowNotes((v) => !v)}
            >
              {showNotes ? '收起' : '展开'}
            </button>
          </div>
          {showNotes && <pre className="update-notes-pre">{info.notes}</pre>}
        </div>
      )}

      {/* 在线升级设置与 Docker 兜底命令 */}
      <div className="account-card" style={{ display: 'flex', flexDirection: 'column', gap: 10 }}>
        <div className="about-card-head">
          <strong style={{ fontSize: 13 }}>在线升级机制与加速设置</strong>
          <span className="hint" style={{ margin: 0 }}>SHA-256 校验 · 崩溃自动回滚</span>
        </div>
        <div className="field" style={{ margin: 0 }}>
          <label htmlFor="updproxy">GitHub 下载加速前缀（可选，直连不通时填写）</label>
          <input
            id="updproxy"
            className="input"
            value={proxy}
            onChange={(event) => setProxy(event.target.value)}
            placeholder="留空直连；国内 VPS 可填例如 https://gh-proxy.com/"
            disabled={upgrading}
          />
          <div className="hint">
            在线升级仅替换应用与前端代码（约 300 KB，无需挂载 docker.sock），原地重启保持容器不断线；若后续通过 Docker 拉取了更新的镜像，会自动切换回镜像内置版本。
          </div>
        </div>
        <div className="update-cmd-group">
          <div className="update-cmd-row">
            <span className="update-cmd-label">一键脚本整镜像升级</span>
            <code>{dockerCmd}</code>
            <button
              type="button"
              className="btn ghost icon sm"
              title="复制命令"
              onClick={() => copyCmd('sh', dockerCmd)}
            >
              {copiedCmd === 'sh' ? <Check size={12} /> : <Copy size={12} />}
            </button>
          </div>
          <div className="update-cmd-row">
            <span className="update-cmd-label">Docker Compose 升级</span>
            <code>{composeCmd}</code>
            <button
              type="button"
              className="btn ghost icon sm"
              title="复制命令"
              onClick={() => copyCmd('dc', composeCmd)}
            >
              {copiedCmd === 'dc' ? <Check size={12} /> : <Copy size={12} />}
            </button>
          </div>
        </div>
      </div>

      <div className="account-card" style={{ display: 'flex', flexDirection: 'column', gap: 8 }}>
        <strong style={{ fontSize: 13 }}>开源致谢与来源</strong>
        <div className="hint" style={{ display: 'flex', flexDirection: 'column', gap: 5 }}>
          <span>
            · 核心原项目：
            <a href="https://github.com/BeacherZ/cdt-management" target="_blank" rel="noopener noreferrer">
              BeacherZ/cdt-management
            </a>
            （MIT）及安装脚本参考{' '}
            <a href="https://github.com/BeacherZ/dailycheckin-plus" target="_blank" rel="noopener noreferrer">
              BeacherZ/dailycheckin-plus
            </a>
          </span>
          <span>
            · 界面风格源自：
            <a href="https://github.com/monitor-probe/monitor" target="_blank" rel="noopener noreferrer">
              monitor-probe/monitor
            </a>
            、
            <a
              href="https://github.com/monitor-probe/monitor-theme-default"
              target="_blank"
              rel="noopener noreferrer"
            >
              monitor-theme-default
            </a>
            与{' '}
            <a
              href="https://github.com/Ethan2258/monitor-theme-Glyphscape"
              target="_blank"
              rel="noopener noreferrer"
            >
              Glyphscape
            </a>
            （MIT，含 Natural Earth 公有领域海岸线）
          </span>
          <span>
            · 互动背景引擎：锦鲤来自{' '}
            <a href="https://github.com/stqfdyr/ascii-pond" target="_blank" rel="noopener noreferrer">
              stqfdyr/ascii-pond
            </a>
            （MIT），幽灵来自{' '}
            <a href="https://github.com/Ethan2258/ascii-ghost" target="_blank" rel="noopener noreferrer">
              Ethan2258/ascii-ghost
            </a>
            （MIT）
          </span>
          <span>
            · iOS 推送协议：
            <a href="https://github.com/Finb/Bark" target="_blank" rel="noopener noreferrer">
              Finb/Bark
            </a>
            （MIT）
          </span>
        </div>
      </div>
    </div>
  )
}
