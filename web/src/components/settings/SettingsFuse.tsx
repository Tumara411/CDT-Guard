import { useEffect, useState } from 'react'
import {
  Check,
  ChevronDown,
  ChevronUp,
  Copy,
  KeyRound,
  LoaderCircle,
  RefreshCw,
  ShieldCheck,
  SlidersHorizontal,
  TriangleAlert,
} from 'lucide-react'
import { api, post } from '../../api'
import { Badge, Segmented } from '../ui'

type FuseServer = { id: number; label: string; instance_id: string; threshold_gb: number }
type FuseResult = {
  short_install_cmd?: string
  install_cmd: string
  uninstall_cmd: string
  script: string
  action: string
  trigger_mode: string
}

export default function SettingsFuse() {
  const [servers, setServers] = useState<FuseServer[]>([])
  const [serverId, setServerId] = useState(0)
  const [guardUrl, setGuardUrl] = useState(() =>
    typeof window !== 'undefined' ? window.location.origin : '',
  )
  const [action, setAction] = useState<'block_outbound' | 'rate_limit' | 'poweroff'>(
    'block_outbound',
  )
  const [triggerMode, setTriggerMode] = useState<'threshold' | 'timeout'>('threshold')
  const [grace, setGrace] = useState('15')
  const [sshPort, setSshPort] = useState('22')
  const [rateMbps, setRateMbps] = useState('1')
  const [advOpen, setAdvOpen] = useState(false)

  const [tokenPrefix, setTokenPrefix] = useState('')
  const [rotating, setRotating] = useState(false)
  const [confirmRotate, setConfirmRotate] = useState(false)

  const [busy, setBusy] = useState(false)
  const [result, setResult] = useState<FuseResult | null>(null)
  const [showCode, setShowCode] = useState(false)
  const [copiedKey, setCopiedKey] = useState('')
  const [msg, setMsg] = useState('')
  const [err, setErr] = useState('')

  useEffect(() => {
    let alive = true
    void Promise.allSettled([
      api<{ items: FuseServer[] }>('/api/v1/servers'),
      api<{ prefix: string }>('/api/v1/fuse/token'),
    ]).then(([srvRes, tokRes]) => {
      if (!alive) return
      if (srvRes.status === 'fulfilled') {
        const items = srvRes.value.items ?? []
        setServers(items)
        if (items.length > 0) setServerId((cur) => cur || items[0].id)
      }
      if (tokRes.status === 'fulfilled') {
        setTokenPrefix(tokRes.value.prefix || '')
      }
    })
    return () => {
      alive = false
    }
  }, [])

  async function rotateToken() {
    setRotating(true)
    setErr('')
    setMsg('')
    try {
      const res = await post<{ prefix: string }>('/api/v1/fuse/token/rotate')
      setTokenPrefix(res.prefix || '')
      setConfirmRotate(false)
      setResult(null)
      setMsg('只读保险丝 Token 已轮换，已安装旧脚本的 ECS 请重新复制安装命令更新')
    } catch (e) {
      setErr(e instanceof Error ? e.message : '轮换失败')
    } finally {
      setRotating(false)
    }
  }

  async function generate() {
    if (!serverId) {
      setErr('请先在「实例管理」添加至少一台 ECS 实例')
      return
    }
    if (!guardUrl.trim()) {
      setErr('请填写 ECS 可访问的 CDT Guard 地址')
      return
    }
    setBusy(true)
    setErr('')
    setMsg('')
    try {
      const res = await post<FuseResult>('/api/v1/fuse/script', {
        server_id: serverId,
        guard_url: guardUrl.trim(),
        action,
        trigger_mode: triggerMode,
        grace_minutes: Number(grace) || 15,
        ssh_port: Number(sshPort) || 22,
        rate_mbps: Number(rateMbps) || 1,
      })
      setResult(res)
      setShowCode(false)
    } catch (e) {
      setErr(e instanceof Error ? e.message : '生成安装命令失败')
    } finally {
      setBusy(false)
    }
  }

  function copyText(key: string, text: string) {
    void navigator.clipboard?.writeText(text)
    setCopiedKey(key)
    window.setTimeout(() => setCopiedKey((cur) => (cur === key ? '' : cur)), 1800)
  }

  return (
    <div className="ops-stack">
      <div className="account-card ops-card">
        <div className="section-head" style={{ marginBottom: 4 }}>
          <h2>
            <ShieldCheck size={14} /> ECS 失联自保保险丝
          </h2>
          <Badge tone="green">零 AK/SK · 自动解封</Badge>
        </div>
        <div className="hint" style={{ marginTop: 0 }}>
          在被控 ECS 上部署 1 分钟轻量 cron（纯 POSIX sh，兼容 Alpine / Debian / Ubuntu）。当 CDT Guard
          宿主机掉线且本地估算撞上停机线时，失联 3 分钟内立刻阻断非 SSH 出向止损；若管理端恢复时阿里云账单仍滞后，绝不误解封，重启或规则丢失 1 分钟内自愈补回。
        </div>

        <div className="grid-2">
          <div className="field">
            <label htmlFor="fuseSrv">目标 ECS 实例</label>
            <select
              id="fuseSrv"
              className="select"
              value={serverId}
              onChange={(e) => {
                setServerId(Number(e.target.value))
                setResult(null)
              }}
            >
              {servers.length === 0 ? (
                <option value={0}>暂无实例</option>
              ) : (
                servers.map((s) => (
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
              value={guardUrl}
              onChange={(e) => {
                setGuardUrl(e.target.value)
                setResult(null)
              }}
              placeholder="https://guard.example.com"
            />
          </div>
        </div>

        <div className="field">
          <label>失联熔断动作</label>
          <Segmented
            value={action}
            options={[
              { value: 'block_outbound', label: '阻断非 SSH 出向（推荐）' },
              { value: 'rate_limit', label: '出向限速' },
              { value: 'poweroff', label: '系统软停机' },
            ]}
            onChange={(v) => {
              setAction(v as 'block_outbound' | 'rate_limit' | 'poweroff')
              setResult(null)
            }}
          />
          <div className="hint">
            {action === 'block_outbound'
              ? '放行 SSH、DNS、内网与心跳目标，彻底截断超额风险；CDT Guard 恢复上线后自动解封。'
              : action === 'rate_limit'
                ? '使用 tc 限制公网出向带宽（1 Mbps ≈ 0.45 GB/h），管理端恢复后自动解除限速。'
                : '直接执行系统关机止损（注意：系统内关机在阿里云侧为普通停机）。'}
          </div>
        </div>

        <div className="fuse-token-row">
          <span className="fuse-token-info">
            <KeyRound size={13} />
            <span>专用只读 Token：</span>
            <code className="mono">{tokenPrefix || '自动签发'}</code>
            <span className="hint" style={{ margin: 0 }}>
              （生成命令时自动内嵌，仅限 GET 心跳）
            </span>
          </span>
          {confirmRotate ? (
            <span style={{ display: 'inline-flex', alignItems: 'center', gap: 6 }}>
              <button
                type="button"
                className="btn danger sm"
                disabled={rotating}
                onClick={() => void rotateToken()}
              >
                {rotating ? <LoaderCircle size={12} className="spin" /> : <RefreshCw size={12} />}
                确认轮换
              </button>
              <button
                type="button"
                className="btn ghost sm"
                disabled={rotating}
                onClick={() => setConfirmRotate(false)}
              >
                取消
              </button>
            </span>
          ) : (
            <button
              type="button"
              className="btn ghost sm"
              onClick={() => setConfirmRotate(true)}
            >
              <RefreshCw size={12} /> 轮换 Token
            </button>
          )}
        </div>

        <div className="probe-guide" style={{ marginTop: 2 }}>
          <button
            type="button"
            className="probe-guide-toggle"
            aria-expanded={advOpen}
            onClick={() => setAdvOpen((v) => !v)}
          >
            <span>
              <strong style={{ display: 'inline-flex', alignItems: 'center', gap: 6, fontWeight: 600 }}>
                <SlidersHorizontal size={13} />
                高级选项
              </strong>
              <em>
                {triggerMode === 'threshold' ? '达线熔断' : '超时即熔断'} · 宽限 {grace} 分钟 ·{' '}
                {action === 'rate_limit' ? `限速 ${rateMbps} Mbps` : `放行 SSH ${sshPort}`}
              </em>
            </span>
            {advOpen ? <ChevronUp size={14} /> : <ChevronDown size={14} />}
          </button>

          {advOpen && (
            <div className="probe-guide-body ops-card" style={{ background: 'transparent', border: 0 }}>
              <div className="field">
                <label>触发模式</label>
                <Segmented
                  value={triggerMode}
                  options={[
                    { value: 'threshold', label: '达线熔断（推荐）' },
                    { value: 'timeout', label: '超时即熔断' },
                  ]}
                  onChange={(v) => {
                    setTriggerMode(v as 'threshold' | 'timeout')
                    setResult(null)
                  }}
                />
                <div className="hint">
                  {triggerMode === 'threshold'
                    ? '未达线照常运行；一旦失联满 3 分钟且本地推算峰值撞上停机线，立即快熔断并防恢复误解封。'
                    : '连续失联满设定宽限分钟数后，无论当前流量多少均直接执行保护动作（未超线时恢复自动解封）。'}
                </div>
              </div>

              <div className="grid-2">
                <div className="field">
                  <label htmlFor="fuseGrace">超时宽限（分钟，3–1440）</label>
                  <input
                    id="fuseGrace"
                    className="input tnum"
                    type="number"
                    min={3}
                    max={1440}
                    value={grace}
                    onChange={(e) => {
                      setGrace(e.target.value)
                      setResult(null)
                    }}
                  />
                </div>
                {action === 'rate_limit' ? (
                  <div className="field">
                    <label htmlFor="fuseRate">出向限速（Mbps）</label>
                    <input
                      id="fuseRate"
                      className="input tnum"
                      type="number"
                      min={0.5}
                      max={100}
                      step={0.5}
                      value={rateMbps}
                      onChange={(e) => {
                        setRateMbps(e.target.value)
                        setResult(null)
                      }}
                    />
                  </div>
                ) : (
                  <div className="field">
                    <label htmlFor="fuseSsh">SSH 端口（永久放行防锁死）</label>
                    <input
                      id="fuseSsh"
                      className="input tnum"
                      type="number"
                      min={1}
                      max={65535}
                      value={sshPort}
                      onChange={(e) => {
                        setSshPort(e.target.value)
                        setResult(null)
                      }}
                    />
                  </div>
                )}
              </div>
            </div>
          )}
        </div>

        <div className="ops-action-row">
          <button
            type="button"
            className="btn primary"
            disabled={busy || !serverId}
            onClick={() => void generate()}
          >
            {busy ? <LoaderCircle size={14} className="spin" /> : <ShieldCheck size={14} />}
            生成一键安装命令
          </button>
          <span className="hint" style={{ margin: 0 }}>
            首次握手成功才布防，随时可 SSH 执行 <code>cdt-guard-fuse.sh --reset</code>
          </span>
        </div>

        {msg && <div className="hint" style={{ color: 'var(--green)', margin: 0 }}>{msg}</div>}
        {err && (
          <div className="auth-error">
            <TriangleAlert size={14} />
            {err}
          </div>
        )}

        {result && (
          <div className="update-cmd-group" style={{ gap: 10, paddingTop: 10 }}>
            <div className="update-cmd-row">
              <span className="update-cmd-label">一键安装（root）</span>
              <code className="mono">{result.short_install_cmd || result.install_cmd}</code>
              <button
                type="button"
                className="btn ghost icon sm"
                title="复制短安装命令（支持 VNC 粘贴）"
                onClick={() => copyText('install', result.short_install_cmd || result.install_cmd)}
              >
                {copiedKey === 'install' ? <Check size={12} /> : <Copy size={12} />}
              </button>
            </div>
            <div className="update-cmd-row">
              <span className="update-cmd-label">一键卸载清理</span>
              <code className="mono">{result.uninstall_cmd}</code>
              <button
                type="button"
                className="btn ghost icon sm"
                title="复制卸载命令"
                onClick={() => copyText('uninstall', result.uninstall_cmd)}
              >
                {copiedKey === 'uninstall' ? <Check size={12} /> : <Copy size={12} />}
              </button>
            </div>
            <div className="probe-guide-foot">
              <span>
                状态排查：<code>/usr/local/bin/cdt-guard-fuse.sh --status</code>
              </span>
              <div style={{ display: 'flex', gap: 6 }}>
                <button
                  type="button"
                  className="btn ghost sm"
                  onClick={() => copyText('full', result.install_cmd)}
                >
                  {copiedKey === 'full' ? '已复制离线命令' : '复制离线完整命令'}
                </button>
                <button
                  type="button"
                  className="btn ghost sm"
                  onClick={() => setShowCode((v) => !v)}
                >
                  {showCode ? '收起脚本源码' : '查看脚本源码'}
                </button>
              </div>
            </div>
            {showCode && (
              <div className="probe-guide-code">
                <button
                  type="button"
                  className="btn ghost sm probe-guide-copy"
                  onClick={() => copyText('script', result.script)}
                >
                  {copiedKey === 'script' ? <Check size={12} /> : <Copy size={12} />}
                  {copiedKey === 'script' ? '已复制' : '复制'}
                </button>
                <pre>{result.script}</pre>
              </div>
            )}
          </div>
        )}
      </div>
    </div>
  )
}
