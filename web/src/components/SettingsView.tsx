import { useEffect, useRef, useState } from 'react'
import {
  LoaderCircle,
  Plug,
  Save,
  ShieldAlert,
  ShieldCheck,
  TriangleAlert,
  UserRound,
} from 'lucide-react'
import { SLOW_TIMEOUT_MS, post } from '../api'
import type { ProbeTestResult, SceneMode, Settings } from '../types'
import SettingsGuard, { DEFAULT_PROBE } from './settings/SettingsGuard'
import SettingsIntegrations from './settings/SettingsIntegrations'
import SettingsFuse from './settings/SettingsFuse'
import SettingsAccount from './settings/SettingsAccount'

export type SettingsTab = 'guard' | 'integrations' | 'fuse' | 'account'

type Props = {
  settings: Settings
  scene: SceneMode
  initialTab?: SettingsTab
  onSelectScene: (next: SceneMode) => void
  onSaved: (message: string) => void
  /** 有没有未保存的改动：父层据此在切页 / 退出登录前拦一下，别让草稿静默丢掉 */
  onDirtyChange?: (dirty: boolean) => void
}

const TABS: { key: SettingsTab; label: string; icon: typeof ShieldCheck }[] = [
  { key: 'guard', label: '护盾策略', icon: ShieldCheck },
  { key: 'integrations', label: '外部接入', icon: Plug },
  { key: 'fuse', label: '失联自保', icon: ShieldAlert },
  { key: 'account', label: '账号外观', icon: UserRound },
]

/** 把接口拿到的设置整理成可编辑草稿：兼容老版本字段与空值 */
function makeDraft(settings: Settings): Settings {
  const draft = structuredClone(settings)
  if (!Array.isArray(draft.ddns.records)) draft.ddns.records = []
  if (draft.ddns.records.length === 0 && draft.ddns.record) {
    draft.ddns.records = [draft.ddns.record]
  }
  if (!draft.reconcile_offset) draft.reconcile_offset = '0'
  if (draft.theme !== 'dark' && draft.theme !== 'light') draft.theme = 'system'
  if (draft.guard_preset !== 'max' && draft.guard_preset !== 'balanced') {
    draft.guard_preset = draft.probe?.assist_stop ? 'max' : 'balanced'
  }
  if (draft.traffic_warn_pct === undefined) draft.traffic_warn_pct = '85'
  if (draft.force_stop_on_limit === undefined) draft.force_stop_on_limit = true
  if (draft.balance_warn_cny === undefined) draft.balance_warn_cny = '0'
  if (draft.balance_warn_usd === undefined) draft.balance_warn_usd = '0'
  if (draft.cost_warn_cny === undefined) draft.cost_warn_cny = '0'
  if (draft.cost_warn_usd === undefined) draft.cost_warn_usd = '0'
  if (draft.notify_on_warn === undefined) draft.notify_on_warn = true
  if (draft.ddns.ali_ak === undefined) draft.ddns.ali_ak = ''
  if (draft.ddns.auto_create === undefined) draft.ddns.auto_create = true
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
  const [tab, setTab] = useState<SettingsTab>(initialTab ?? 'guard')
  const [intFocus, setIntFocus] = useState<'probe' | 'ddns' | 'notify'>('probe')
  const [form, setForm] = useState(() => makeDraft(settings))
  const [error, setError] = useState('')
  const [busy, setBusy] = useState(false)
  const [testing, setTesting] = useState('')
  const [testResult, setTestResult] = useState('')
  const [probePreview, setProbePreview] = useState<ProbeTestResult | null>(null)
  const [newUsername, setNewUsername] = useState(settings.admin_username ?? '')
  const [newPassword, setNewPassword] = useState('')

  useEffect(() => {
    if (initialTab) setTab(initialTab)
  }, [initialTab])

  const baseline = useRef<string | null>(null)
  const baselineUser = useRef(settings.admin_username ?? '')
  const dirtyNotify = useRef(onDirtyChange)
  dirtyNotify.current = onDirtyChange

  useEffect(() => {
    const draft = makeDraft(settings)
    baseline.current = fingerprint(draft)
    baselineUser.current = settings.admin_username ?? ''
    setForm(draft)
    setNewUsername(settings.admin_username ?? '')
    dirtyNotify.current?.(false)
  }, [settings])

  const dirty =
    baseline.current !== null &&
    (fingerprint(form) !== baseline.current ||
      newUsername !== baselineUser.current ||
      newPassword !== '')

  useEffect(() => {
    if (baseline.current === null) return
    dirtyNotify.current?.(dirty)
  }, [dirty])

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
    try {
      const payload: Record<string, unknown> = { ...form }
      if (newUsername.trim() && newUsername.trim() !== (settings.admin_username ?? '')) {
        payload.new_username = newUsername.trim()
      }
      if (newPassword) payload.new_password = newPassword
      await post('/api/v1/settings', payload)
      setNewPassword('')
      onSaved('设置已保存')
    } catch (err) {
      setError(err instanceof Error ? err.message : '保存失败')
    } finally {
      setBusy(false)
    }
  }

  async function testChannel(channel: 'ddns' | 'telegram' | 'webhook' | 'bark') {
    setTesting(channel)
    setTestResult('')
    try {
      const result = await post<{ ok: boolean; detail?: string; status?: string }>(
        `/api/v1/settings/test/${channel}`,
        form,
        SLOW_TIMEOUT_MS,
      )
      setTestResult(
        result.ok
          ? `✅ ${result.status ?? result.detail ?? '测试通过'}`
          : `❌ ${result.detail ?? result.status ?? '失败'}`,
      )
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
      setTestResult(
        result.ok
          ? `${result.status}${result.detail ? ` · ${result.detail}` : ''}`
          : `❌ ${result.detail || result.status || '连接失败'}`,
      )
    } catch (err) {
      setTestResult(`❌ ${err instanceof Error ? err.message : '测试失败'}`)
    } finally {
      setTesting('')
    }
  }

  const showSaveBar = tab !== 'fuse'

  return (
    <div className="settings-page">
      <div className="page-head">
        <div>
          <h1>系统设置</h1>
          <p>护盾工作模式、外部接入凭据、ECS 失联自保与外观偏好</p>
        </div>
      </div>

      <nav className="settings-nav settings-nav-4" role="tablist" aria-label="设置分类">
        {TABS.map((item) => {
          const Icon = item.icon
          const active = tab === item.key
          return (
            <button
              key={item.key}
              type="button"
              role="tab"
              aria-selected={active}
              className={`settings-nav-btn${active ? ' on' : ''}`}
              onClick={() => {
                setTab(item.key)
                setTestResult('')
                setError('')
              }}
            >
              <Icon size={14} />
              <span>{item.label}</span>
            </button>
          )
        })}
      </nav>

      <div className="settings-body">
        {tab === 'guard' && (
          <SettingsGuard
            form={form}
            patch={patch}
            onJumpIntegrations={() => {
              setIntFocus('probe')
              setTab('integrations')
            }}
          />
        )}

        {tab === 'integrations' && (
          <SettingsIntegrations
            form={form}
            patch={patch}
            testing={testing}
            testResult={testResult}
            probePreview={probePreview}
            onTestChannel={(ch) => void testChannel(ch)}
            onTestProbe={() => void testProbe()}
            initialFocus={intFocus}
          />
        )}

        {tab === 'fuse' && <SettingsFuse />}

        {tab === 'account' && (
          <SettingsAccount
            form={form}
            scene={scene}
            newUsername={newUsername}
            newPassword={newPassword}
            onUsernameChange={setNewUsername}
            onPasswordChange={setNewPassword}
            onThemeChange={(next) => patch((draft) => (draft.theme = next))}
            onSelectScene={onSelectScene}
          />
        )}

        {error && (
          <div className="auth-error" style={{ marginTop: 12 }}>
            <TriangleAlert size={14} />
            {error}
          </div>
        )}

        {showSaveBar && (
          <div className="settings-save-bar">
            <span className="hint" style={{ margin: 0 }}>
              {dirty ? '存在未保存的修改，点击右侧保存生效' : '所有设置均为最新已保存状态'}
            </span>
            <button
              type="button"
              className="btn primary"
              onClick={() => void save()}
              disabled={busy}
            >
              {busy ? <LoaderCircle size={14} className="spin" /> : <Save size={14} />}
              保存设置
            </button>
          </div>
        )}
      </div>
    </div>
  )
}
