import { useState } from 'react'
import {
  Activity,
  BellRing,
  Check,
  ChevronDown,
  ChevronUp,
  Cloud,
  Copy,
  ExternalLink,
  LoaderCircle,
  RefreshCw,
  Send,
} from 'lucide-react'
import type { ProbeSettings, ProbeTestResult, Settings } from '../../types'
import { Badge, Segmented, Switch } from '../ui'
import { DEFAULT_PROBE } from './SettingsGuard'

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

const MATCH_MODE_TAG: Record<string, { label: string; tone: 'green' | 'blue' | 'amber' | 'gray' }> = {
  manual: { label: '手动绑定', tone: 'blue' },
  ip: { label: 'IP 匹配', tone: 'green' },
  name: { label: '名称匹配', tone: 'green' },
  disabled: { label: '已禁用', tone: 'gray' },
  manual_missing: { label: '节点缺失', tone: 'amber' },
  none: { label: '未匹配', tone: 'gray' },
}

type Props = {
  form: Settings
  patch: (updater: (draft: Settings) => void) => void
  testing: string
  testResult: string
  probePreview: ProbeTestResult | null
  onTestChannel: (channel: 'ddns' | 'telegram' | 'webhook' | 'bark') => void
  onTestProbe: () => void
  initialFocus?: 'probe' | 'ddns' | 'notify'
}

export default function SettingsIntegrations({
  form,
  patch,
  testing,
  testResult,
  probePreview,
  onTestChannel,
  onTestProbe,
  initialFocus,
}: Props) {
  const [openCard, setOpenCard] = useState<'probe' | 'ddns' | 'notify' | ''>(
    initialFocus ?? 'probe',
  )
  const [guideOpen, setGuideOpen] = useState(false)
  const [guideCopied, setGuideCopied] = useState(false)
  const [probeAdvOpen, setProbeAdvOpen] = useState(false)
  const [ddnsAdvOpen, setDdnsAdvOpen] = useState(false)
  const [notifyChannel, setNotifyChannel] = useState<'bark' | 'telegram' | 'webhook'>(() => {
    if (form.bark?.enabled) return 'bark'
    if (form.telegram.enabled) return 'telegram'
    if (form.webhook.enabled) return 'webhook'
    return 'bark'
  })

  const probeCfg = form.probe ?? DEFAULT_PROBE
  const probePassword = (probeCfg as unknown as { password?: string }).password ?? ''
  const probeCookie = (probeCfg as unknown as { cookie?: string }).cookie ?? ''
  const probeHeaders = (probeCfg as unknown as { headers?: string }).headers ?? ''
  const probeClearHeaders = Boolean(
    (probeCfg as unknown as { clear_headers?: boolean }).clear_headers,
  )

  const cfToken = (form.ddns as unknown as { cf_token?: string }).cf_token ?? ''
  const cfKey = (form.ddns as unknown as { cf_key?: string }).cf_key ?? ''
  const aliSk = (form.ddns as unknown as { ali_sk?: string }).ali_sk ?? ''
  const tgToken = (form.telegram as unknown as { token?: string }).token ?? ''
  const bark = form.bark ?? {
    enabled: false,
    server: 'https://api.day.app',
    key_configured: false,
    group: 'CDT Guard',
    sound: '',
    level: 'auto',
    icon: '',
  }
  const barkKey = (bark as unknown as { key?: string }).key ?? ''

  const enabledNotifyNames = [
    bark.enabled ? 'Bark' : '',
    form.telegram.enabled ? 'Telegram' : '',
    form.webhook.enabled ? 'Webhook' : '',
  ].filter(Boolean)

  const toggle = (key: 'probe' | 'ddns' | 'notify') =>
    setOpenCard((cur) => (cur === key ? '' : key))

  return (
    <div className="ops-stack">
      {/* 1. Monitor 探针 */}
      <div className="probe-guide">
        <button
          type="button"
          className="probe-guide-toggle"
          aria-expanded={openCard === 'probe'}
          onClick={() => toggle('probe')}
        >
          <span>
            <strong style={{ display: 'inline-flex', alignItems: 'center', gap: 6, fontWeight: 600 }}>
              <Activity size={14} style={{ color: 'var(--accent)', flexShrink: 0 }} />
              Monitor 探针遥测
              <Badge tone={probeCfg.enabled ? 'green' : 'gray'}>
                {probeCfg.enabled ? '已启用' : '未启用'}
              </Badge>
            </strong>
            <em>实时速率、三网延迟与滞后窗双轨预停机数据源</em>
          </span>
          {openCard === 'probe' ? <ChevronUp size={14} /> : <ChevronDown size={14} />}
        </button>

        {openCard === 'probe' && (
          <div className="probe-guide-body ops-card" style={{ background: 'transparent', border: 0 }}>
            <Switch
              label="启用 Monitor 探针遥测"
              hint="开启后自动按公网 IP / 别名匹配节点（每 5s 静默轮询）；不启用也不影响官方 CDT 护盾。"
              checked={probeCfg.enabled}
              onChange={(value) =>
                patch((draft) => {
                  if (!draft.probe) draft.probe = { ...DEFAULT_PROBE }
                  draft.probe.enabled = value
                  draft.probe.auto_match = true
                  draft.probe.poll_interval = '5'
                })
              }
            />

            <div className="grid-2">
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
                  placeholder="https://monitor.example.com"
                />
              </div>

              <div className="field">
                <label>认证方式</label>
                <Segmented
                  value={probeCfg.auth_mode}
                  options={[
                    { value: 'none', label: '公开免密' },
                    { value: 'password', label: '应急密码' },
                    { value: 'cookie', label: 'Cookie' },
                  ]}
                  onChange={(value) =>
                    patch((draft) => {
                      if (!draft.probe) draft.probe = { ...DEFAULT_PROBE }
                      draft.probe.auth_mode = value as ProbeSettings['auth_mode']
                    })
                  }
                />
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
                      ;(draft.probe as unknown as { password?: string }).password = e.target.value
                    })
                  }
                  placeholder={probeCfg.password_configured ? '已加密保存，留空不修改' : '输入 Hub 密码'}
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
                  placeholder={probeCfg.cookie_configured ? '已加密保存，留空不修改' : '粘贴 monitor_session 值'}
                />
              </div>
            )}

            <div className="grid-2">
              <div className="field">
                <label htmlFor="probeBurst">突发带宽告警（MB/s，0 关闭）</label>
                <input
                  id="probeBurst"
                  className="input tnum"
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
                <div className="hint">公网出向持续 60 秒超过该速率时推送提醒（防刷流/攻击）。</div>
              </div>

              <div className="field" style={{ justifyContent: 'flex-end' }}>
                <div className="test-row" style={{ marginTop: 18 }}>
                  <button
                    type="button"
                    className="btn"
                    onClick={onTestProbe}
                    disabled={testing !== '' || !probeCfg.url.trim()}
                  >
                    {testing === 'probe' ? (
                      <LoaderCircle size={14} className="spin" />
                    ) : (
                      <RefreshCw size={14} />
                    )}
                    测试连接并预览匹配
                  </button>
                  <button
                    type="button"
                    className="btn ghost sm"
                    onClick={() => setProbeAdvOpen((v) => !v)}
                  >
                    {probeAdvOpen ? '收起请求头' : '自定义请求头'}
                  </button>
                </div>
              </div>
            </div>

            {probeAdvOpen && (
              <div className="field">
                <div style={{ display: 'flex', alignItems: 'center', justifyContent: 'space-between' }}>
                  <label htmlFor="probeHdrs" style={{ margin: 0 }}>
                    自定义请求头 JSON（如 Cloudflare Access）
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
                      {probeClearHeaders ? '取消清空' : '清空已存'}
                    </button>
                  )}
                </div>
                <textarea
                  id="probeHdrs"
                  className="textarea mono"
                  style={{ minHeight: 58 }}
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
                      ? '保存后清空'
                      : probeCfg.headers_configured
                        ? '已加密保存，留空不修改'
                        : '{"CF-Access-Client-Id":"...","CF-Access-Client-Secret":"..."}'
                  }
                />
              </div>
            )}

            {probePreview?.ok && probePreview.matches && probePreview.matches.length > 0 && (
              <table className="probe-match-table tnum">
                <thead>
                  <tr>
                    <th>ECS 实例</th>
                    <th>匹配探针节点</th>
                    <th>方式</th>
                  </tr>
                </thead>
                <tbody>
                  {probePreview.matches.map((m) => {
                    const tag = MATCH_MODE_TAG[m.match_mode] ?? MATCH_MODE_TAG.none
                    return (
                      <tr key={m.server_id}>
                        <td>{m.server_label}</td>
                        <td>
                          {m.node_id > 0 ? (
                            <span>
                              #{m.node_id} {m.node_name} {m.node_online ? '· 在线' : '· 离线'}
                            </span>
                          ) : (
                            <span style={{ color: 'var(--muted)' }}>未匹配</span>
                          )}
                        </td>
                        <td>
                          <Badge tone={tag.tone}>{tag.label}</Badge>
                        </td>
                      </tr>
                    )
                  })}
                </tbody>
              </table>
            )}

            <div className="probe-guide-foot" style={{ paddingTop: 4 }}>
              <button
                type="button"
                className="btn ghost sm"
                onClick={() => setGuideOpen((v) => !v)}
              >
                {guideOpen ? '收起 3 分钟部署指南' : '首次接入？查看 Monitor 3 分钟部署指南'}
              </button>
              <a
                href="https://github.com/monitor-probe/monitor"
                target="_blank"
                rel="noopener noreferrer"
              >
                monitor-probe/monitor <ExternalLink size={11} />
              </a>
            </div>

            {guideOpen && (
              <div className="probe-guide-body" style={{ borderTop: '1px solid var(--line)', paddingTop: 10 }}>
                <ol className="probe-guide-steps">
                  <li>
                    <strong>部署 Monitor Hub</strong>：保存 <code>docker-compose.yml</code> 后执行{' '}
                    <code>docker compose up -d</code>：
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
                    <strong>ECS 安装 Agent</strong>：在 Monitor Hub「节点」页添加节点并复制安装命令到各 ECS 执行。
                  </li>
                  <li>
                    <strong>回填 Hub 地址</strong>：同机 Docker 部署请填反代域名、宿主机局域网 IP 或{' '}
                    <code>http://host.docker.internal:28080</code>。
                  </li>
                </ol>
              </div>
            )}
          </div>
        )}
      </div>

      {/* 2. DDNS 凭据 */}
      <div className="probe-guide">
        <button
          type="button"
          className="probe-guide-toggle"
          aria-expanded={openCard === 'ddns'}
          onClick={() => toggle('ddns')}
        >
          <span>
            <strong style={{ display: 'inline-flex', alignItems: 'center', gap: 6, fontWeight: 600 }}>
              <Cloud size={14} style={{ color: 'var(--accent)', flexShrink: 0 }} />
              DDNS 动态解析凭据
              <Badge tone={form.ddns.enabled ? 'green' : 'gray'}>
                {form.ddns.enabled
                  ? form.ddns.provider === 'aliyun' || form.ddns.provider === 'alidns'
                    ? '阿里云 DNS'
                    : 'Cloudflare'
                  : '未启用'}
              </Badge>
            </strong>
            <em>当班实例 IPv4 / IPv6 变更时自动更新解析，记录缺失自动补建</em>
          </span>
          {openCard === 'ddns' ? <ChevronUp size={14} /> : <ChevronDown size={14} />}
        </button>

        {openCard === 'ddns' && (
          <div className="probe-guide-body ops-card" style={{ background: 'transparent', border: 0 }}>
            <Switch
              label="启用动态解析（DDNS）"
              hint="域名记录与绑定目标在左侧「DNS 解析」页管理；云端缺失记录将自动创建。"
              checked={form.ddns.enabled}
              onChange={(value) =>
                patch((draft) => {
                  draft.ddns.enabled = value
                  draft.ddns.auto_create = true
                })
              }
            />

            <div className="field">
              <label>DNS 服务商</label>
              <Segmented
                value={
                  form.ddns.provider === 'aliyun' || form.ddns.provider === 'alidns'
                    ? 'aliyun'
                    : 'cloudflare'
                }
                options={[
                  { value: 'cloudflare', label: 'Cloudflare' },
                  { value: 'aliyun', label: '阿里云 DNS (Alidns)' },
                ]}
                onChange={(value) => patch((draft) => (draft.ddns.provider = value))}
              />
            </div>

            {form.ddns.provider === 'aliyun' || form.ddns.provider === 'alidns' ? (
              <div className="grid-2">
                <div className="field">
                  <label htmlFor="aliak">阿里云 AccessKey ID</label>
                  <input
                    id="aliak"
                    className="input mono"
                    value={form.ddns.ali_ak ?? ''}
                    onChange={(e) => patch((draft) => (draft.ddns.ali_ak = e.target.value))}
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
                    onChange={(e) =>
                      patch(
                        (draft) =>
                          ((draft.ddns as unknown as { ali_sk: string }).ali_sk = e.target.value),
                      )
                    }
                    placeholder={form.ddns.ali_sk_configured ? '已配置，留空不修改' : '粘贴 Secret'}
                    autoComplete="new-password"
                  />
                </div>
              </div>
            ) : (
              <>
                <div className="field">
                  <label>Cloudflare 认证方式</label>
                  <Segmented
                    value={form.ddns.cf_auth_mode}
                    options={[
                      { value: 'token', label: 'API Token（推荐）' },
                      { value: 'global_key', label: 'Global Key' },
                    ]}
                    onChange={(value) => patch((draft) => (draft.ddns.cf_auth_mode = value))}
                  />
                </div>
                {form.ddns.cf_auth_mode === 'token' ? (
                  <div className="field">
                    <label htmlFor="cftoken">API Token（需 Zone.DNS:Edit）</label>
                    <input
                      id="cftoken"
                      className="input mono"
                      type="password"
                      value={cfToken}
                      onChange={(e) =>
                        patch(
                          (draft) =>
                            ((draft.ddns as unknown as { cf_token: string }).cf_token =
                              e.target.value),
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
                        onChange={(e) => patch((draft) => (draft.ddns.cf_email = e.target.value))}
                      />
                    </div>
                    <div className="field">
                      <label htmlFor="cfkey">Global API Key</label>
                      <input
                        id="cfkey"
                        className="input mono"
                        type="password"
                        value={cfKey}
                        onChange={(e) =>
                          patch(
                            (draft) =>
                              ((draft.ddns as unknown as { cf_key: string }).cf_key =
                                e.target.value),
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

            <div className="test-row">
              <button
                type="button"
                className="btn"
                onClick={() => onTestChannel('ddns')}
                disabled={testing !== ''}
              >
                {testing === 'ddns' ? <LoaderCircle size={14} className="spin" /> : <Send size={14} />}
                测试连接
              </button>
              <button
                type="button"
                className="btn ghost sm"
                onClick={() => setDdnsAdvOpen((v) => !v)}
              >
                {ddnsAdvOpen ? '收起高级选项' : '高级选项（TTL / Zone）'}
              </button>
              {form.ddns.last_status && (
                <span className="hint" style={{ margin: 0 }}>
                  上次：{form.ddns.last_status} · {form.ddns.last_ip || '—'}
                </span>
              )}
            </div>

            {ddnsAdvOpen && (
              <div style={{ display: 'flex', flexDirection: 'column', gap: 12 }}>
                <div className="grid-2">
                  <div className="field">
                    <label htmlFor="ttl">TTL（秒）</label>
                    <input
                      id="ttl"
                      className="input tnum"
                      type="number"
                      min={1}
                      value={form.ddns.ttl}
                      onChange={(e) => patch((draft) => (draft.ddns.ttl = e.target.value))}
                    />
                  </div>
                  {form.ddns.provider !== 'aliyun' && form.ddns.provider !== 'alidns' && (
                    <div className="field">
                      <label htmlFor="zone">Zone ID（可留空自动识别）</label>
                      <input
                        id="zone"
                        className="input mono"
                        value={form.ddns.zone_id}
                        onChange={(e) => patch((draft) => (draft.ddns.zone_id = e.target.value))}
                        placeholder="留空按域名自动反查"
                      />
                    </div>
                  )}
                </div>
                {form.ddns.provider !== 'aliyun' && form.ddns.provider !== 'alidns' && (
                  <Switch
                    label="开启 Cloudflare 小云朵代理（Proxied）"
                    hint="换班与非标端口场景通常保持关闭。"
                    checked={form.ddns.proxied}
                    onChange={(value) => patch((draft) => (draft.ddns.proxied = value))}
                  />
                )}
              </div>
            )}
          </div>
        )}
      </div>

      {/* 3. 通知渠道（Bark / Telegram / Webhook） */}
      <div className="probe-guide">
        <button
          type="button"
          className="probe-guide-toggle"
          aria-expanded={openCard === 'notify'}
          onClick={() => toggle('notify')}
        >
          <span>
            <strong style={{ display: 'inline-flex', alignItems: 'center', gap: 6, fontWeight: 600 }}>
              <BellRing size={14} style={{ color: 'var(--accent)', flexShrink: 0 }} />
              通知渠道
              <Badge tone={enabledNotifyNames.length > 0 ? 'green' : 'gray'}>
                {enabledNotifyNames.length > 0 ? enabledNotifyNames.join(' · ') : '未配置'}
              </Badge>
            </strong>
            <em>支持 Bark（iOS 专注穿透）、Telegram Bot 与通用 Webhook</em>
          </span>
          {openCard === 'notify' ? <ChevronUp size={14} /> : <ChevronDown size={14} />}
        </button>

        {openCard === 'notify' && (
          <div className="probe-guide-body ops-card" style={{ background: 'transparent', border: 0 }}>
            <Segmented
              value={notifyChannel}
              options={[
                { value: 'bark', label: `Bark${bark.enabled ? ' ✓' : ''}` },
                { value: 'telegram', label: `Telegram${form.telegram.enabled ? ' ✓' : ''}` },
                { value: 'webhook', label: `Webhook${form.webhook.enabled ? ' ✓' : ''}` },
              ]}
              onChange={(v) => setNotifyChannel(v as 'bark' | 'telegram' | 'webhook')}
            />

            {notifyChannel === 'bark' && (
              <>
                <Switch
                  label="启用 Bark 推送（iOS）"
                  hint="支持官方 api.day.app 与自建 Bark Server；直接粘贴 App 复制的完整地址会自动拆分 Key。"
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
                    <label htmlFor="barkkey">Device Key（或完整推送 URL）</label>
                    <input
                      id="barkkey"
                      className="input mono"
                      type="password"
                      value={barkKey}
                      onChange={(e) =>
                        patch((draft) => {
                          if (!draft.bark) draft.bark = { ...bark }
                          ;(draft.bark as unknown as { key: string }).key = e.target.value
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
                  <div className="field">
                    <label htmlFor="barkserver">服务端地址</label>
                    <input
                      id="barkserver"
                      className="input mono"
                      value={bark.server}
                      onChange={(e) =>
                        patch((draft) => {
                          if (!draft.bark) draft.bark = { ...bark }
                          draft.bark.server = e.target.value
                        })
                      }
                      placeholder="https://api.day.app"
                    />
                  </div>
                </div>
                <div className="grid-3">
                  <div className="field">
                    <label htmlFor="barklevel">专注模式分级</label>
                    <select
                      id="barklevel"
                      className="select"
                      value={bark.level}
                      onChange={(e) =>
                        patch((draft) => {
                          if (!draft.bark) draft.bark = { ...bark }
                          draft.bark.level = e.target.value
                        })
                      }
                    >
                      <option value="auto">智能分级（紧急穿透）</option>
                      <option value="active">默认（active）</option>
                      <option value="timeSensitive">时效性（穿透专注）</option>
                      <option value="passive">静默（passive）</option>
                      <option value="critical">重要警告（忽略静音）</option>
                    </select>
                  </div>
                  <div className="field">
                    <label htmlFor="barkgroup">通知分组</label>
                    <input
                      id="barkgroup"
                      className="input"
                      value={bark.group}
                      onChange={(e) =>
                        patch((draft) => {
                          if (!draft.bark) draft.bark = { ...bark }
                          draft.bark.group = e.target.value
                        })
                      }
                      placeholder="CDT Guard"
                    />
                  </div>
                  <div className="field">
                    <label htmlFor="barksound">提示铃声</label>
                    <select
                      id="barksound"
                      className="select"
                      value={bark.sound}
                      onChange={(e) =>
                        patch((draft) => {
                          if (!draft.bark) draft.bark = { ...bark }
                          draft.bark.sound = e.target.value
                        })
                      }
                    >
                      <option value="">系统默认</option>
                      <option value="minuet">minuet</option>
                      <option value="bell">bell</option>
                      <option value="alarm">alarm</option>
                      <option value="calypso">calypso</option>
                      <option value="glass">glass</option>
                      <option value="silence">silence（静音）</option>
                    </select>
                  </div>
                </div>
                <div className="test-row">
                  <button
                    type="button"
                    className="btn"
                    onClick={() => onTestChannel('bark')}
                    disabled={testing !== ''}
                  >
                    {testing === 'bark' ? <LoaderCircle size={14} className="spin" /> : <Send size={14} />}
                    发送 Bark 测试
                  </button>
                </div>
              </>
            )}

            {notifyChannel === 'telegram' && (
              <>
                <Switch
                  label="启用 Telegram Bot"
                  checked={form.telegram.enabled}
                  onChange={(value) => patch((draft) => (draft.telegram.enabled = value))}
                />
                <div className="grid-2">
                  <div className="field">
                    <label htmlFor="tgtoken">Bot Token</label>
                    <input
                      id="tgtoken"
                      className="input mono"
                      type="password"
                      value={tgToken}
                      onChange={(e) =>
                        patch(
                          (draft) =>
                            ((draft.telegram as unknown as { token: string }).token =
                              e.target.value),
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
                      className="input mono"
                      value={form.telegram.chat_id}
                      onChange={(e) => patch((draft) => (draft.telegram.chat_id = e.target.value))}
                      placeholder="123456789"
                    />
                  </div>
                </div>
                <div className="grid-2">
                  <div className="field">
                    <label htmlFor="tgproxy">代理（可选）</label>
                    <input
                      id="tgproxy"
                      className="input mono"
                      value={form.telegram.proxy}
                      onChange={(e) => patch((draft) => (draft.telegram.proxy = e.target.value))}
                      placeholder="socks5h://127.0.0.1:1080"
                    />
                  </div>
                  <div className="field">
                    <label htmlFor="tgapibase">自定义反代 API（可选）</label>
                    <input
                      id="tgapibase"
                      className="input mono"
                      value={form.telegram.api_base ?? ''}
                      onChange={(e) =>
                        patch((draft) => (draft.telegram.api_base = e.target.value))
                      }
                      placeholder="留空默认 https://api.telegram.org"
                    />
                  </div>
                </div>
                <div className="test-row">
                  <button
                    type="button"
                    className="btn"
                    onClick={() => onTestChannel('telegram')}
                    disabled={testing !== ''}
                  >
                    {testing === 'telegram' ? (
                      <LoaderCircle size={14} className="spin" />
                    ) : (
                      <Send size={14} />
                    )}
                    发送 Telegram 测试
                  </button>
                </div>
              </>
            )}

            {notifyChannel === 'webhook' && (
              <>
                <Switch
                  label="启用通用 Webhook（兼容飞书 / 钉钉 / 企业微信 / Gotify / ntfy）"
                  checked={form.webhook.enabled}
                  onChange={(value) => patch((draft) => (draft.webhook.enabled = value))}
                />
                <div className="grid-2">
                  <div className="field">
                    <label htmlFor="whurl">Webhook 地址</label>
                    <input
                      id="whurl"
                      className="input mono"
                      value={form.webhook.url}
                      onChange={(e) => patch((draft) => (draft.webhook.url = e.target.value))}
                      placeholder="https://example.com/hook"
                    />
                  </div>
                  <div className="field">
                    <label htmlFor="whmethod">请求方法</label>
                    <select
                      id="whmethod"
                      className="select"
                      value={form.webhook.method}
                      onChange={(e) => patch((draft) => (draft.webhook.method = e.target.value))}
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
                    className="textarea mono"
                    style={{ minHeight: 72 }}
                    value={form.webhook.body}
                    onChange={(e) => patch((draft) => (draft.webhook.body = e.target.value))}
                    placeholder={'{"text":"{title}\\n{text}"}'}
                  />
                  <div className="hint">占位符：{'{title}'} {'{text}'} {'{kind}'}</div>
                </div>
                <div className="test-row">
                  <button
                    type="button"
                    className="btn"
                    onClick={() => onTestChannel('webhook')}
                    disabled={testing !== ''}
                  >
                    {testing === 'webhook' ? (
                      <LoaderCircle size={14} className="spin" />
                    ) : (
                      <Send size={14} />
                    )}
                    发送 Webhook 测试
                  </button>
                </div>
              </>
            )}
          </div>
        )}
      </div>

      {testResult && (
        <div
          className={testResult.startsWith('❌') ? 'auth-error' : 'hint'}
          style={{ margin: 0, fontSize: 13 }}
        >
          {testResult}
        </div>
      )}
    </div>
  )
}
