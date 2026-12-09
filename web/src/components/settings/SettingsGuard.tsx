import { useState } from 'react'
import {
  Activity,
  BellRing,
  ChevronDown,
  ChevronUp,
  Flame,
  ShieldCheck,
  SlidersHorizontal,
} from 'lucide-react'
import type { ProbeSettings, Settings } from '../../types'
import { Badge, Segmented, Switch } from '../ui'
import Time24Input from '../Time24Input'

const TIMEZONES = [
  'Asia/Shanghai',
  'Asia/Hong_Kong',
  'Asia/Taipei',
  'Asia/Singapore',
  'Asia/Tokyo',
  'UTC',
]

export const DEFAULT_PROBE: ProbeSettings = {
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

type NotifyTier = 'alerts' | 'switches' | 'all'

function deriveNotifyTier(form: Settings): NotifyTier {
  if (form.daily_report_enabled) return 'all'
  if (
    form.notify_on_shift ||
    form.notify_on_balance ||
    form.notify_on_recovery ||
    form.notify_on_keepalive
  ) {
    return 'switches'
  }
  return 'alerts'
}

type Props = {
  form: Settings
  patch: (updater: (draft: Settings) => void) => void
  onJumpIntegrations: () => void
}

export default function SettingsGuard({ form, patch, onJumpIntegrations }: Props) {
  const [advOpen, setAdvOpen] = useState(false)
  const preset: 'balanced' | 'max' =
    form.guard_preset === 'max' ||
    (form.guard_preset !== 'balanced' && Boolean(form.probe?.assist_stop))
      ? 'max'
      : 'balanced'
  const probeEnabled = Boolean(form.probe?.enabled)
  const notifyTier = deriveNotifyTier(form)

  const warnPct = String(form.traffic_warn_pct ?? '85')
  const warnValue = ['0', '80', '85', '90'].includes(warnPct) ? warnPct : '85'

  function applyPreset(next: 'balanced' | 'max') {
    patch((draft) => {
      draft.guard_preset = next
      draft.force_stop_on_limit = true
      if (!draft.probe) draft.probe = { ...DEFAULT_PROBE }
      if (next === 'max') {
        draft.traffic_threshold_pct = '96'
        draft.probe.assist_stop = true
        draft.probe.adaptive_poll = true
      } else {
        draft.traffic_threshold_pct = '90'
        draft.probe.assist_stop = false
        draft.probe.adaptive_poll = false
      }
    })
  }

  function applyNotifyTier(tier: NotifyTier) {
    patch((draft) => {
      // 核心止损告警三档全部常开，防止漏掉超限/熔断/故障转移
      draft.notify_on_limit_stop = true
      draft.notify_on_breaker = true
      draft.notify_on_failover = true
      draft.notify_on_error = true
      draft.notify_on_balance_error = true
      draft.notify_on_warn = (draft.traffic_warn_pct ?? '0') !== '0'
      const withSwitches = tier === 'switches' || tier === 'all'
      draft.notify_on_shift = withSwitches
      draft.notify_on_balance = withSwitches
      draft.notify_on_recovery = withSwitches
      draft.notify_on_keepalive = withSwitches
      draft.daily_report_enabled = tier === 'all'
    })
  }

  return (
    <div className="ops-stack">
      <div className="account-card ops-card">
        <div className="section-head" style={{ marginBottom: 4 }}>
          <h2>
            <ShieldCheck size={14} /> 护盾工作模式
          </h2>
          <span className="section-sub">一键收口停机线、双轨预停机与动态变频</span>
        </div>

        <div className="preset-grid" role="radiogroup" aria-label="护盾工作模式">
          <button
            type="button"
            role="radio"
            aria-checked={preset === 'balanced'}
            className={`preset-card${preset === 'balanced' ? ' is-selected' : ''}`}
            onClick={() => applyPreset('balanced')}
          >
            <div className="preset-card-head">
              <span className="preset-card-title">
                <ShieldCheck size={15} />
                <strong>省心防超限</strong>
              </span>
              {preset === 'balanced' && <Badge tone="green">当前</Badge>}
            </div>
            <p className="preset-card-desc">
              以阿里云官方 CDT 账单为唯一停机口径，零误停。适合不接探针或追求绝对稳妥的场景。
            </p>
            <div className="preset-card-specs tnum">
              <span>默认阈值 90%（180 GB）</span>
              <span>仅官方停机</span>
              <span>超限强停</span>
            </div>
          </button>

          <button
            type="button"
            role="radio"
            aria-checked={preset === 'max'}
            className={`preset-card${preset === 'max' ? ' is-selected' : ''}`}
            onClick={() => applyPreset('max')}
          >
            <div className="preset-card-head">
              <span className="preset-card-title">
                <Flame size={15} />
                <strong>极限榨干模式</strong>
              </span>
              {preset === 'max' && <Badge tone="amber">当前</Badge>}
            </div>
            <p className="preset-card-desc">
              叠加 Monitor 24h 长滞后自校准 + 防误拉起锁与动态变频（300s 巡航 / 30s 冲刺），抗住数小时出账延迟。
            </p>
            <div className="preset-card-specs tnum">
              <span>默认阈值 96%（192 GB）</span>
              <span>双轨预停机</span>
              <span>动态 30s 冲刺</span>
            </div>
          </button>
        </div>

        {preset === 'max' && !probeEnabled && (
          <div className="preset-tip">
            <Activity size={14} />
            <span>
              尚未连接 Monitor 探针，当前将自动退回纯官方 CDT 口径；接入探针后双轨预停机与 30s 动态冲刺即刻生效。
            </span>
            <button type="button" className="btn ghost sm" onClick={onJumpIntegrations}>
              去接入探针
            </button>
          </div>
        )}
      </div>

      <div className="account-card ops-card">
        <div className="section-head" style={{ marginBottom: 4 }}>
          <h2>
            <BellRing size={14} /> 预警与推送策略
          </h2>
          <span className="section-sub">推送渠道在「外部接入」配置</span>
        </div>

        <div className="grid-2">
          <div className="field">
            <label>流量预警线（占配额）</label>
            <Segmented
              value={warnValue}
              options={[
                { value: '0', label: '关闭' },
                { value: '80', label: '80%' },
                { value: '85', label: '85%' },
                { value: '90', label: '90%' },
              ]}
              onChange={(value) =>
                patch((draft) => {
                  draft.traffic_warn_pct = value
                  draft.notify_on_warn = value !== '0'
                })
              }
            />
            <div className="hint">月内每台实例首次触达该比例时发一次提醒，次月自动重置。</div>
          </div>

          <div className="field">
            <label>通知触发范围</label>
            <Segmented
              value={notifyTier}
              options={[
                { value: 'alerts', label: '仅告警止损' },
                { value: 'switches', label: '含换班切流' },
                { value: 'all', label: '全量 + 日报' },
              ]}
              onChange={(value) => applyNotifyTier(value as NotifyTier)}
            />
            <div className="hint">
              {notifyTier === 'alerts'
                ? '仅推送超限停机、全局熔断、故障转移、流程异常与阈值预警，日常零打扰。'
                : notifyTier === 'switches'
                  ? '在告警止损基础上，额外推送联合换班、流量均衡完成与抢占恢复。'
                  : '包含上述全部事件，并在每日指定时间发送全实例用量与费用汇总。'}
            </div>
          </div>
        </div>

        {notifyTier === 'all' && (
          <div className="field" style={{ maxWidth: 220 }}>
            <label htmlFor="dailyTime">每日汇总推送时间（24 小时制）</label>
            <Time24Input
              id="dailyTime"
              value={form.daily_report_time || '09:00'}
              onChange={(value) => patch((draft) => (draft.daily_report_time = value))}
            />
          </div>
        )}
      </div>

      <div className="probe-guide">
        <button
          type="button"
          className="probe-guide-toggle"
          aria-expanded={advOpen}
          onClick={() => setAdvOpen((v) => !v)}
        >
          <span>
            <strong style={{ display: 'inline-flex', alignItems: 'center', gap: 6, fontWeight: 600 }}>
              <SlidersHorizontal size={13} />
              高级参数
            </strong>
            <em>巡检间隔、时区、费用预算预警与新建阈值微调</em>
          </span>
          {advOpen ? <ChevronUp size={14} /> : <ChevronDown size={14} />}
        </button>

        {advOpen && (
          <div className="probe-guide-body ops-card" style={{ background: 'transparent', border: 0 }}>
            <div className="grid-3">
              <div className="field">
                <label htmlFor="advThreshold">新实例默认阈值（%）</label>
                <input
                  id="advThreshold"
                  className="input tnum"
                  type="number"
                  min={50}
                  max={100}
                  value={form.traffic_threshold_pct}
                  onChange={(e) => patch((draft) => (draft.traffic_threshold_pct = e.target.value))}
                />
              </div>
              <div className="field">
                <label htmlFor="advInterval">基础巡检间隔（秒）</label>
                <input
                  id="advInterval"
                  className="input tnum"
                  type="number"
                  min={30}
                  max={3600}
                  value={form.reconcile_interval}
                  onChange={(e) => patch((draft) => (draft.reconcile_interval = e.target.value))}
                />
              </div>
              <div className="field">
                <label htmlFor="advTz">运行与排班时区</label>
                <select
                  id="advTz"
                  className="select"
                  value={form.timezone}
                  onChange={(e) => patch((draft) => (draft.timezone = e.target.value))}
                >
                  {TIMEZONES.map((tz) => (
                    <option key={tz} value={tz}>
                      {tz}
                    </option>
                  ))}
                  {!TIMEZONES.includes(form.timezone) && (
                    <option value={form.timezone}>{form.timezone}</option>
                  )}
                </select>
              </div>
            </div>

            <Switch
              label="查询阿里云账户余额与本月账单（BSS）"
              hint="需 RAM 子账号具备 AliyunBSSReadOnlyAccess；仅用于展示和低余额预警，不影响 CDT 流量护盾。"
              checked={form.billing_enabled}
              onChange={(value) => patch((draft) => (draft.billing_enabled = value))}
            />

            {form.billing_enabled && (
              <div className="grid-2">
                <div className="field">
                  <label htmlFor="balCny">低余额预警 · 人民币（0 关闭）</label>
                  <input
                    id="balCny"
                    className="input tnum"
                    type="number"
                    min={0}
                    step="any"
                    value={form.balance_warn_cny ?? '0'}
                    onChange={(e) => patch((draft) => (draft.balance_warn_cny = e.target.value))}
                  />
                </div>
                <div className="field">
                  <label htmlFor="balUsd">低余额预警 · 美元（0 关闭）</label>
                  <input
                    id="balUsd"
                    className="input tnum"
                    type="number"
                    min={0}
                    step="any"
                    value={form.balance_warn_usd ?? '0'}
                    onChange={(e) => patch((draft) => (draft.balance_warn_usd = e.target.value))}
                  />
                </div>
                <div className="field">
                  <label htmlFor="costCny">账单预算预警 · 人民币（0 关闭）</label>
                  <input
                    id="costCny"
                    className="input tnum"
                    type="number"
                    min={0}
                    step="any"
                    value={form.cost_warn_cny ?? '0'}
                    onChange={(e) => patch((draft) => (draft.cost_warn_cny = e.target.value))}
                  />
                </div>
                <div className="field">
                  <label htmlFor="costUsd">账单预算预警 · 美元（0 关闭）</label>
                  <input
                    id="costUsd"
                    className="input tnum"
                    type="number"
                    min={0}
                    step="any"
                    value={form.cost_warn_usd ?? '0'}
                    onChange={(e) => patch((draft) => (draft.cost_warn_usd = e.target.value))}
                  />
                </div>
              </div>
            )}

            <div className="hint" style={{ margin: 0 }}>
              内置最优默认：超限自动强制停机（ForceStop）、探针 5s 采样自动匹配与 24h 滞后自校准（停机 8h 落定自动归零）、DDNS 自动补建缺失记录。
            </div>
          </div>
        )}
      </div>
    </div>
  )
}
