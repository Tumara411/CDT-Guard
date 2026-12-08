import { useCallback, useEffect, useMemo, useState } from 'react'
import { createPortal } from 'react-dom'
import {
  Activity,
  AlertTriangle,
  BarChart3,
  Clock,
  Gauge,
  LoaderCircle,
  MapPin,
  RefreshCw,
  ShieldAlert,
  ShieldCheck,
  TrendingUp,
  X,
} from 'lucide-react'
import { api } from '../api'
import type {
  ProbeHistoryResponse,
  Server,
  ServerProbe,
  ServerSamplesResponse,
  ServerTrafficSummary,
} from '../types'
import { formatGb } from '../lib/format'
import { regionLabel } from '../regions'
import { clockText, dateText, monthDayTimeText } from '../time'
import { Badge, Segmented, statusLabel, statusTone } from './ui'
import ProbeLatencyPanel from './ProbeLatencyPanel'

type RangeKey = '24h' | '7d' | 'month' | '30d' | '90d'
export type DrawerTab = 'cdt' | 'probe'

const RANGE_OPTIONS: { value: RangeKey; label: string }[] = [
  { value: '24h', label: '24 小时' },
  { value: '7d', label: '7 天' },
  { value: 'month', label: '本月账期' },
  { value: '30d', label: '30 天' },
  { value: '90d', label: '90 天' },
]

const RANGE_TITLES: Record<RangeKey, string> = {
  '24h': '近 24 小时累计流量走势',
  '7d': '近 7 天累计流量走势',
  month: '本月 CDT 账期累计走势与月底预测',
  '30d': '近 30 天累计流量走势（覆盖月轮班周期）',
  '90d': '近 90 天跨月账期流量走势',
}

function smoothPath(points: { x: number; y: number }[]): string {
  if (points.length === 0) return ''
  if (points.length === 1) return `M ${points[0].x.toFixed(1)} ${points[0].y.toFixed(1)}`
  let d = `M ${points[0].x.toFixed(1)} ${points[0].y.toFixed(1)}`
  for (let i = 0; i < points.length - 1; i++) {
    const p0 = points[Math.max(0, i - 1)]
    const p1 = points[i]
    const p2 = points[i + 1]
    const p3 = points[Math.min(points.length - 1, i + 2)]
    const cp1x = p1.x + (p2.x - p0.x) / 6
    const cp1y = p1.y + (p2.y - p0.y) / 6
    const cp2x = p2.x - (p3.x - p1.x) / 6
    const cp2y = p2.y - (p3.y - p1.y) / 6
    d += ` C ${cp1x.toFixed(1)} ${cp1y.toFixed(1)}, ${cp2x.toFixed(1)} ${cp2y.toFixed(1)}, ${p2.x.toFixed(1)} ${p2.y.toFixed(1)}`
  }
  return d
}

function formatEtaDuration(hours: number): string {
  if (hours <= 0) return '已触达'
  if (hours < 1) return `约 ${Math.max(1, Math.round(hours * 60))} 分钟后`
  if (hours < 24) return `约 ${hours.toFixed(1)} 小时后`
  const days = Math.floor(hours / 24)
  const remH = Math.round(hours % 24)
  if (days >= 90) return `约 ${days} 天后`
  return remH > 0 ? `约 ${days} 天 ${remH} 小时后` : `约 ${days} 天后`
}

export default function TrafficHistoryModal({
  server,
  servers,
  initialTab = 'cdt',
  defaultPingHours = 6,
  onSelectServer,
  onClose,
}: {
  server: Server
  servers?: Server[]
  initialTab?: DrawerTab
  defaultPingHours?: number
  onSelectServer?: (srv: Server) => void
  onClose: () => void
}) {
  const hasProbe = Boolean(server.probe)
  const [activeTab, setActiveTab] = useState<DrawerTab>(() =>
    initialTab === 'probe' && server.probe ? 'probe' : 'cdt',
  )
  // 默认聚焦「本月账期」，直接对齐阿里云 CDT 自然月 1 日清零周期
  const [range, setRange] = useState<RangeKey>('month')
  const [loading, setLoading] = useState(true)
  const [error, setError] = useState('')
  const [summary, setSummary] = useState<ServerTrafficSummary | null>(null)
  const [liveProbe, setLiveProbe] = useState<ServerProbe | null>(server.probe ?? null)
  const [hoverIdx, setHoverIdx] = useState<number | null>(null)
  const [hoverBarIdx, setHoverBarIdx] = useState<number | null>(null)

  // Monitor 探针历史与延迟曲线状态
  const [pingHours, setPingHours] = useState<number>(() =>
    [1, 6, 24].includes(defaultPingHours) ? defaultPingHours : 6,
  )
  const [probeLoading, setProbeLoading] = useState(false)
  const [probeError, setProbeError] = useState('')
  const [probeHistory, setProbeHistory] = useState<ProbeHistoryResponse | null>(null)

  useEffect(() => {
    setLiveProbe(server.probe ?? null)
    if (!server.probe && activeTab === 'probe') {
      setActiveTab('cdt')
    }
  }, [server.id, server.probe, activeTab])

  useEffect(() => {
    const onKey = (event: KeyboardEvent) => {
      if (event.key === 'Escape') onClose()
    }
    document.addEventListener('keydown', onKey)
    const prevOverflow = document.body.style.overflow
    document.body.style.overflow = 'hidden'
    return () => {
      document.removeEventListener('keydown', onKey)
      document.body.style.overflow = prevOverflow
    }
  }, [onClose])

  const fetchHistory = useCallback(
    async (r: RangeKey) => {
      setLoading(true)
      setError('')
      setHoverIdx(null)
      setHoverBarIdx(null)
      try {
        const res = await api<ServerSamplesResponse>(
          `/api/v1/servers/${server.id}/samples?range=${r}`,
        )
        setSummary(res.summary)
        if (res.probe !== undefined) setLiveProbe(res.probe ?? null)
      } catch (err) {
        setError(err instanceof Error ? err.message : '加载历史流量失败')
      } finally {
        setLoading(false)
      }
    },
    [server.id],
  )

  const fetchProbeHistory = useCallback(
    async (hrs: number) => {
      if (!server.probe) return
      setProbeLoading(true)
      setProbeError('')
      try {
        const res = await api<ProbeHistoryResponse>(
          `/api/v1/servers/${server.id}/probe-history?hours=${hrs}`,
        )
        setProbeHistory(res)
        if (res.probe) setLiveProbe(res.probe)
      } catch (err) {
        setProbeError(err instanceof Error ? err.message : '拉取探针历史失败')
      } finally {
        setProbeLoading(false)
      }
    },
    [server.id, server.probe],
  )

  useEffect(() => {
    void fetchHistory(range)
  }, [fetchHistory, range])

  useEffect(() => {
    setProbeHistory(null)
    if (activeTab === 'probe' && server.probe) {
      void fetchProbeHistory(pingHours)
    }
  }, [activeTab, server.id, pingHours, fetchProbeHistory, server.probe])

  const chart = useMemo(() => {
    if (!summary || summary.points.length < 2) return null
    const W = 640
    const H = 204
    const padL = 44
    const padR = 14
    const padT = 18
    const padB = 28
    const innerW = W - padL - padR
    const innerH = H - padT - padB
    const baseY = padT + innerH

    const pts = summary.points
    const maxPointUsed = Math.max(...pts.map((p) => p.used_gb), 0)
    const projGb =
      range === 'month' && summary.projected_month_end_gb
        ? Math.min(summary.quota_gb * 1.12, summary.projected_month_end_gb)
        : 0
    const maxY = Math.max(summary.quota_gb, summary.threshold_gb, maxPointUsed * 1.08, projGb, 1)
    const maxDelta = Math.max(...pts.map((p) => p.delta_gb), 0.01)

    const yFor = (gb: number) => padT + innerH * (1 - Math.min(maxY, Math.max(0, gb)) / maxY)

    // 在「本月账期」且还有剩余天数时，留出右侧一小段区域绘制虚线月底外推趋势
    const showProjection =
      range === 'month' &&
      (summary.days_left_in_month ?? 0) > 0.3 &&
      summary.burn_rate_day > 0.05 &&
      summary.verdict !== 'reached' &&
      summary.month_start_ts &&
      summary.next_reset_ts &&
      summary.next_reset_ts > summary.month_start_ts

    const elapsedFrac = showProjection
      ? Math.max(0.28, Math.min(0.86, (summary.month_elapsed_pct ?? 50) / 100))
      : 1.0
    const actualW = innerW * elapsedFrac

    const coords = pts.map((pt, idx) => ({
      x: padL + (idx / (pts.length - 1)) * actualW,
      y: yFor(pt.used_gb),
      pt,
    }))

    // 识别「运行中」连续时段背景色带（清晰可视化 24h / 48h / 按月轮班节奏）
    const activeBands: { x: number; w: number }[] = []
    let bandStart: number | null = null
    const stepX = actualW / Math.max(1, pts.length - 1)
    for (let i = 0; i < coords.length; i++) {
      const isAct = Boolean(coords[i].pt.active ?? coords[i].pt.status === 'Running')
      if (isAct && bandStart === null) {
        bandStart = Math.max(padL, coords[i].x - stepX * 0.5)
      } else if (!isAct && bandStart !== null) {
        const endX = Math.min(padL + actualW, coords[i].x - stepX * 0.5)
        if (endX > bandStart) activeBands.push({ x: bandStart, w: endX - bandStart })
        bandStart = null
      }
    }
    if (bandStart !== null) {
      const endX = padL + actualW
      if (endX > bandStart) activeBands.push({ x: bandStart, w: endX - bandStart })
    }

    const linePath = smoothPath(coords)
    const areaPath = `${linePath} L ${coords[coords.length - 1].x.toFixed(1)} ${baseY.toFixed(1)} L ${coords[0].x.toFixed(1)} ${baseY.toFixed(1)} Z`
    const thrY = yFor(summary.threshold_gb)
    const barW = Math.max(2.5, Math.min(9, actualW / pts.length - 2))

    const bars = coords.map((c) => {
      const h = c.pt.delta_gb > 0 ? Math.max(2, (c.pt.delta_gb / maxDelta) * (innerH * 0.25)) : 0
      return { x: c.x - barW / 2, y: baseY - h, w: barW, h }
    })

    // 月底外推虚线段（从当前末点指向月底或停机阈值交点）
    let projection: { x1: number; y1: number; x2: number; y2: number; label: string; hitsThreshold: boolean } | null = null
    if (showProjection && summary.projected_month_end_gb !== undefined) {
      const last = coords[coords.length - 1]
      const endX = padL + innerW
      const endGb = summary.projected_month_end_gb
      const hitsThreshold = endGb >= summary.threshold_gb && summary.threshold_gb > last.pt.used_gb
      if (hitsThreshold) {
        const ratio = (summary.threshold_gb - last.pt.used_gb) / Math.max(0.01, endGb - last.pt.used_gb)
        const hitX = last.x + (endX - last.x) * Math.max(0.08, Math.min(1, ratio))
        projection = {
          x1: last.x,
          y1: last.y,
          x2: hitX,
          y2: thrY,
          label: summary.eta_ts ? `预计 ${monthDayTimeText(summary.eta_ts).slice(0, 5)} 触达` : '预计本月触达',
          hitsThreshold: true,
        }
      } else {
        projection = {
          x1: last.x,
          y1: last.y,
          x2: endX,
          y2: yFor(endGb),
          label: `月底约 ${endGb.toFixed(0)}G`,
          hitsThreshold: false,
        }
      }
    }

    const ticksY = [0, maxY * 0.5, maxY].map((val) => ({
      val,
      y: yFor(val),
      label: `${Math.round(val)}G`,
    }))

    const tickIndices = [0, Math.floor((pts.length - 1) / 2), pts.length - 1]
    const ticksX = tickIndices.map((idx) => ({
      x: coords[idx].x,
      label: range === '24h' ? clockText(pts[idx].ts) : monthDayTimeText(pts[idx].ts).slice(0, 5),
    }))
    if (showProjection && summary.next_reset_ts) {
      ticksX.push({
        x: padL + innerW,
        label: `${dateText(summary.next_reset_ts).slice(5)} 清零`,
      })
    }

    return {
      W,
      H,
      padL,
      padR,
      padT,
      baseY,
      innerW,
      actualW,
      coords,
      activeBands,
      linePath,
      areaPath,
      thrY,
      bars,
      projection,
      ticksY,
      ticksX,
    }
  }, [summary, range])

  const activePoint =
    chart && hoverIdx !== null && chart.coords[hoverIdx] ? chart.coords[hoverIdx] : null

  const breakdown = summary?.breakdown
  const bdMax = useMemo(() => {
    if (!breakdown || !breakdown.items.length) return 1
    return Math.max(...breakdown.items.map((d) => d.delta_gb), 0.1)
  }, [breakdown])

  const hoveredBar =
    breakdown && hoverBarIdx !== null && breakdown.items[hoverBarIdx]
      ? breakdown.items[hoverBarIdx]
      : null

  const verdictInfo = useMemo(() => {
    if (!summary) return null
    const daysLeft = summary.days_left_in_month ?? 0
    const proj = summary.projected_month_end_gb ?? summary.current_gb
    const buffer = Math.max(0, summary.threshold_gb - proj)
    switch (summary.verdict) {
      case 'reached':
        return {
          tone: 'danger',
          icon: ShieldAlert,
          title: `已触达停机阈值（${summary.current_gb.toFixed(1)} / ${summary.threshold_gb.toFixed(0)} GB）`,
          detail: `当前已受超限保护，距次月 1 日 CDT 流量池清零还有 ${daysLeft} 天。`,
        }
      case 'will_exceed':
        return {
          tone: 'warn',
          icon: AlertTriangle,
          title: `预计本月将提前触达阈值（${summary.eta_hours !== null ? formatEtaDuration(summary.eta_hours) : '即将触达'}）`,
          detail: `${summary.eta_ts ? `按当前排班节奏预计 ${monthDayTimeText(summary.eta_ts)} 触达 ${summary.threshold_gb.toFixed(0)} GB，` : ''}早于次月 1 日清零（剩余 ${daysLeft} 天），建议关注突发跑量或缩短单班时长。`,
        }
      case 'tight':
        return {
          tone: 'warn',
          icon: Gauge,
          title: `本月余量偏紧（月底预计 ${proj.toFixed(1)} / ${summary.threshold_gb.toFixed(0)} GB）`,
          detail: `预计月底将使用停机阈值的 ${((proj / Math.max(1, summary.threshold_gb)) * 100).toFixed(0)}%，剩余安全缓冲约 ${buffer.toFixed(1)} GB，距清零还有 ${daysLeft} 天。`,
        }
      case 'safe':
        return {
          tone: 'ok',
          icon: ShieldCheck,
          title: `预计可安全过月（月底预计约 ${proj.toFixed(1)} GB）`,
          detail: `按当前节奏月底仍有约 ${buffer.toFixed(1)} GB 阈值余量，距次月 1 日 CDT 清零还有 ${daysLeft} 天。`,
        }
      default:
        return {
          tone: 'info',
          icon: Activity,
          title: '正在积累历史采样数据',
          detail: `后台巡检自动记录流量与在线状态，最多保留 ${summary.retain_days ?? 90} 天（近 3 个账期），累计 2 条以上采样后自动生成速率与过月预测。`,
        }
    }
  }, [summary])

  const breakdownTitle =
    breakdown?.mode === 'hourly'
      ? '近 24 小时分段消耗分布（每 2 小时）'
      : breakdown?.mode === 'monthly'
        ? '近 3 个自然月账期消耗对比'
        : range === 'month'
          ? '本月每日新增流量节奏'
          : range === '30d'
            ? '近 30 日每日新增流量节奏'
            : '近 7 日每日新增流量'

  const drawer = (
    <div
      className="drawer-backdrop"
      role="dialog"
      aria-modal="true"
      aria-label={`${server.label} 流量分析抽屉`}
      onMouseDown={(event) => {
        if (event.target === event.currentTarget) onClose()
      }}
    >
      <div className="drawer-panel">
        {/* 粘性顶栏：实例切换器 + 5 档时间窗口 */}
        <div className="drawer-head">
          <div className="drawer-title-row">
            <div className="drawer-title-left">
              <BarChart3 size={16} style={{ color: 'var(--accent)' }} />
              <h2>流量分析与账期预测</h2>
              {servers && servers.length > 1 && onSelectServer ? (
                <select
                  className="select drawer-server-select"
                  aria-label="切换分析实例"
                  value={server.id}
                  onChange={(event) => {
                    const next = servers.find((s) => s.id === Number(event.target.value))
                    if (next) onSelectServer(next)
                  }}
                >
                  {servers.map((item) => (
                    <option key={item.id} value={item.id}>
                      {item.label}（{(item.traffic_used ?? 0).toFixed(1)} / {item.quota_gb} GB）
                    </option>
                  ))}
                </select>
              ) : (
                <span className="drawer-server-name">{server.label}</span>
              )}
            </div>
            <div style={{ display: 'flex', alignItems: 'center', gap: 6 }}>
              <button
                type="button"
                className="btn ghost icon sm"
                title="重新拉取分析数据"
                disabled={activeTab === 'probe' ? probeLoading : loading}
                onClick={() =>
                  activeTab === 'probe'
                    ? void fetchProbeHistory(pingHours)
                    : void fetchHistory(range)
                }
              >
                <RefreshCw
                  size={13}
                  className={(activeTab === 'probe' ? probeLoading : loading) ? 'spin' : ''}
                />
              </button>
              <button
                type="button"
                className="btn ghost icon sm"
                title="关闭（Esc）"
                onClick={onClose}
              >
                <X size={15} />
              </button>
            </div>
          </div>

          {hasProbe && (
            <div className="drawer-tabs" role="tablist" aria-label="分析维度切换">
              <button
                type="button"
                role="tab"
                aria-selected={activeTab === 'cdt'}
                className={`drawer-tab${activeTab === 'cdt' ? ' is-active' : ''}`}
                onClick={() => setActiveTab('cdt')}
              >
                CDT 账期与预测
              </button>
              <button
                type="button"
                role="tab"
                aria-selected={activeTab === 'probe'}
                className={`drawer-tab${activeTab === 'probe' ? ' is-active' : ''}`}
                onClick={() => setActiveTab('probe')}
              >
                实时探针与延迟
              </button>
            </div>
          )}

          <div className="th-head-bar">
            <div className="th-meta-pills">
              <Badge
                tone={statusTone(server.instance_status)}
                pulse={server.instance_status === 'Running'}
              >
                {statusLabel(server.instance_status, server.stopped_mode)}
              </Badge>
              <span className="th-meta-chip">
                <MapPin size={11} /> {regionLabel(server.region_id)}
              </span>
              <code className="th-meta-chip">{server.instance_id}</code>
            </div>
            {activeTab === 'cdt' && (
              <Segmented
                value={range}
                onChange={(val) => setRange(val as RangeKey)}
                options={RANGE_OPTIONS}
              />
            )}
          </div>
        </div>

        {/* 主体可滚动分析区 */}
        <div className="drawer-body">
          {activeTab === 'probe' && hasProbe ? (
            <ProbeLatencyPanel
              probe={liveProbe}
              history={probeHistory}
              hours={pingHours}
              loading={probeLoading}
              error={probeError}
              onChangeHours={setPingHours}
            />
          ) : (
            <>
              {error && (
                <div className="auth-error">
                  <AlertTriangle size={14} />
                  <span>{error}</span>
                </div>
              )}

              {loading && !summary ? (
                <div className="th-loading">
                  <LoaderCircle size={18} className="spin" />
                  <span>正在聚合历史采样与计算账期预测…</span>
                </div>
              ) : summary ? (
                <>
                  {/* 1) 月底过月健康结论横幅 */}
                  {verdictInfo && (
                    <div className={`th-verdict tone-${verdictInfo.tone}`}>
                      <verdictInfo.icon size={15} className="th-verdict-icon" />
                      <div className="th-verdict-text">
                        <strong>{verdictInfo.title}</strong>
                        <span>{verdictInfo.detail}</span>
                      </div>
                    </div>
                  )}

                  {/* 1b) 双轨口径对照条（仅在关联 Monitor 探针时显示） */}
                  {liveProbe && (
                    <div className="th-reconcile-bar tnum">
                      <span>
                        <strong>官方 CDT</strong> {summary.current_gb.toFixed(2)} GB
                      </span>
                      <span className="th-rec-sep">·</span>
                      <span>
                        <strong>未入账估算</strong>{' '}
                        {liveProbe.unbilled_tx_gb >= 0.01
                          ? `+${liveProbe.unbilled_tx_gb.toFixed(2)} GB`
                          : '0.00 GB'}
                      </span>
                      <span className="th-rec-sep">·</span>
                      <span>
                        <strong>探针本月</strong> ↑{formatGb(liveProbe.month_tx_gb)} ↓
                        {formatGb(liveProbe.month_rx_gb)}
                      </span>
                      <button
                        type="button"
                        className="th-rec-link"
                        onClick={() => setActiveTab('probe')}
                      >
                        查看三网延迟 →
                      </button>
                    </div>
                  )}

              {/* 2) 账期时间进度 vs 额度消耗进度对照条 */}
              <div className="th-pacing-card">
                <div className="th-pacing-row">
                  <span className="th-pacing-label">本月时间进度</span>
                  <div className="th-pacing-track">
                    <div
                      className="th-pacing-fill is-time"
                      style={{ width: `${Math.min(100, summary.month_elapsed_pct ?? 0)}%` }}
                    />
                  </div>
                  <span className="th-pacing-num tnum">
                    {(summary.month_elapsed_pct ?? 0).toFixed(0)}% · 剩 {summary.days_left_in_month ?? 0} 天
                  </span>
                </div>
                <div className="th-pacing-row">
                  <span className="th-pacing-label">停机阈值已用</span>
                  <div className="th-pacing-track">
                    <div
                      className={`th-pacing-fill ${
                        (summary.threshold_used_pct ?? 0) >= 100
                          ? 'is-danger'
                          : (summary.threshold_used_pct ?? 0) > (summary.month_elapsed_pct ?? 0) + 15
                            ? 'is-warn'
                            : 'is-ok'
                      }`}
                      style={{ width: `${Math.min(100, summary.threshold_used_pct ?? 0)}%` }}
                    />
                  </div>
                  <span className="th-pacing-num tnum">
                    {summary.current_gb.toFixed(1)} / {summary.threshold_gb.toFixed(0)} GB（
                    {(summary.threshold_used_pct ?? 0).toFixed(0)}%）
                  </span>
                </div>
              </div>

              {/* 3) 4 格科学分析指标（双口径速率 + 峰值 + 在线率 / ETA） */}
              <div className="th-kpis">
                <div className="th-kpi">
                  <span className="th-kpi-label">窗口新增流量</span>
                  <strong className="th-kpi-val tnum">+{summary.delta_gb.toFixed(2)} GB</strong>
                  <span className="th-kpi-sub tnum">
                    {breakdown?.peak
                      ? `峰值 ${breakdown.peak.label}（+${breakdown.peak.delta_gb.toFixed(1)} GB）`
                      : `剩余阈值缓冲 ${summary.remaining_gb.toFixed(1)} GB`}
                  </span>
                </div>

                <div className="th-kpi">
                  <span className="th-kpi-label">自然日均（排班口径）</span>
                  <strong className="th-kpi-val tnum">
                    {summary.burn_rate_day.toFixed(1)}
                    <small> GB/天</small>
                  </strong>
                  <span className="th-kpi-sub tnum">
                    折合 {summary.burn_rate_gbh.toFixed(2)} GB/h · 含轮班停机期
                  </span>
                </div>

                <div className="th-kpi">
                  <span className="th-kpi-label">在线实速（负载口径）</span>
                  <strong className="th-kpi-val tnum">
                    {(summary.active_rate_gbh ?? summary.burn_rate_gbh).toFixed(2)}
                    <small> GB/在线h</small>
                  </strong>
                  <span className="th-kpi-sub tnum">
                    满载日耗约 {(summary.active_rate_day ?? summary.burn_rate_day).toFixed(1)} GB · 在线占比{' '}
                    {(summary.duty_ratio_pct ?? 0).toFixed(0)}%
                  </span>
                </div>

                <div
                  className={`th-kpi ${
                    summary.eta_state === 'reached' || summary.eta_state === 'critical'
                      ? 'is-danger'
                      : summary.eta_state === 'warn'
                        ? 'is-warn'
                        : summary.eta_state === 'ok'
                          ? 'is-ok'
                          : ''
                  }`}
                >
                  <span className="th-kpi-label">
                    <Clock size={11} /> 预计触达阈值（ETA）
                  </span>
                  <strong className="th-kpi-val tnum">
                    {summary.eta_state === 'reached'
                      ? '已达停机阈值'
                      : summary.eta_hours !== null
                        ? formatEtaDuration(summary.eta_hours)
                        : summary.eta_state === 'insufficient'
                          ? '待积累采样'
                          : '消耗极低'}
                  </strong>
                  <span className="th-kpi-sub tnum">
                    {summary.eta_ts && summary.eta_state !== 'reached'
                      ? `预计 ${monthDayTimeText(summary.eta_ts)} · 在线 ${(summary.active_hours ?? 0).toFixed(1)}h`
                      : `在窗累计在线 ${(summary.active_hours ?? 0).toFixed(1)} 小时`}
                  </span>
                </div>
              </div>

              {/* 4) 多图层交互式主走势图（累计线 + 在线班次背景带 + 增量柱 + 月底虚线预测 + 阈值线） */}
              <div className="th-chart-card">
                <div className="th-chart-head">
                  <span className="th-chart-title">
                    <TrendingUp size={12} />
                    {activePoint ? (
                      <span className="tnum">
                        {monthDayTimeText(activePoint.pt.ts)} · 累计{' '}
                        <b>{activePoint.pt.used_gb.toFixed(2)} GB</b>
                        {activePoint.pt.delta_gb > 0 && ` · 本段 +${activePoint.pt.delta_gb.toFixed(2)} GB`}
                        {activePoint.pt.status && ` · ${statusLabel(activePoint.pt.status)}`}
                      </span>
                    ) : (
                      <span>{RANGE_TITLES[range]}</span>
                    )}
                  </span>
                  <span className="ink-spark-legend">
                    <span className="ink-legend-item">
                      <i className="th-band-swatch" /> 当班在线
                    </span>
                    <span className="ink-legend-item">
                      <i className="ink-legend-line" /> 累计已用
                    </span>
                    <span className="ink-legend-item">
                      <i className="ink-legend-line dashed" /> 停机阈值
                    </span>
                  </span>
                </div>

                {chart ? (
                  <svg
                    className="th-svg"
                    viewBox={`0 0 ${chart.W} ${chart.H}`}
                    onMouseLeave={() => setHoverIdx(null)}
                    onMouseMove={(event) => {
                      const rect = event.currentTarget.getBoundingClientRect()
                      const relX = ((event.clientX - rect.left) / rect.width) * chart.W
                      const ratio = Math.max(0, Math.min(1, (relX - chart.padL) / chart.actualW))
                      const idx = Math.round(ratio * (chart.coords.length - 1))
                      setHoverIdx(idx)
                    }}
                  >
                    <defs>
                      <linearGradient id="thAreaGrad" x1="0" y1="0" x2="0" y2="1">
                        <stop offset="0%" stopColor="var(--blue)" stopOpacity="0.26" />
                        <stop offset="100%" stopColor="var(--blue)" stopOpacity="0.02" />
                      </linearGradient>
                    </defs>

                    {/* 在线运行班次背景带（直观呈现 24h / 48h / 按月轮班节奏） */}
                    {chart.activeBands.map((band, idx) => (
                      <rect
                        key={idx}
                        x={band.x}
                        y={chart.padT}
                        width={band.w}
                        height={chart.baseY - chart.padT}
                        fill="var(--green)"
                        opacity="0.07"
                      />
                    ))}

                    {/* 水平参考网格 */}
                    {chart.ticksY.map((t) => (
                      <g key={t.label}>
                        <line
                          x1={chart.padL}
                          y1={t.y}
                          x2={chart.W - chart.padR}
                          y2={t.y}
                          stroke="var(--line)"
                          strokeWidth="1"
                        />
                        <text x={chart.padL - 6} y={t.y + 3.5} textAnchor="end" className="th-axis-text">
                          {t.label}
                        </text>
                      </g>
                    ))}

                    {/* 底部时段增量柱 */}
                    {chart.bars.map((bar, idx) =>
                      bar.h > 0 ? (
                        <rect
                          key={idx}
                          x={bar.x}
                          y={bar.y}
                          width={bar.w}
                          height={bar.h}
                          rx="1.5"
                          fill="var(--accent)"
                          opacity={hoverIdx === idx ? 0.62 : 0.24}
                        />
                      ) : null,
                    )}

                    {/* 累计面积 + 主线 */}
                    <path d={chart.areaPath} fill="url(#thAreaGrad)" />
                    <path
                      d={chart.linePath}
                      fill="none"
                      stroke="var(--blue)"
                      strokeWidth="2"
                      strokeLinecap="round"
                    />

                    {/* 本月月底外推趋势虚线 */}
                    {chart.projection && (
                      <g>
                        <line
                          x1={chart.projection.x1}
                          y1={chart.projection.y1}
                          x2={chart.projection.x2}
                          y2={chart.projection.y2}
                          stroke={chart.projection.hitsThreshold ? 'var(--accent)' : 'var(--blue)'}
                          strokeWidth="1.6"
                          strokeDasharray="4 4"
                          opacity="0.85"
                        />
                        <circle
                          cx={chart.projection.x2}
                          cy={chart.projection.y2}
                          r="3.2"
                          fill={chart.projection.hitsThreshold ? 'var(--accent)' : 'var(--blue)'}
                        />
                        <text
                          x={Math.min(chart.W - chart.padR - 2, chart.projection.x2)}
                          y={Math.max(chart.padT + 12, chart.projection.y2 - 7)}
                          textAnchor="end"
                          className="th-proj-label"
                        >
                          {chart.projection.label}
                        </text>
                      </g>
                    )}

                    {/* 停机阈值虚线 */}
                    <line
                      x1={chart.padL}
                      y1={chart.thrY}
                      x2={chart.W - chart.padR}
                      y2={chart.thrY}
                      stroke="var(--accent)"
                      strokeWidth="1.35"
                      strokeDasharray="4 4"
                      opacity="0.86"
                    />
                    <text
                      x={chart.padL + 4}
                      y={Math.max(chart.padT + 10, chart.thrY - 5)}
                      textAnchor="start"
                      className="th-thr-label"
                    >
                      停机阈值 {summary.threshold_gb.toFixed(0)} GB
                    </text>

                    {/* X 轴刻度 */}
                    {chart.ticksX.map((t, idx) => (
                      <text
                        key={`${t.label}-${idx}`}
                        x={t.x}
                        y={chart.H - 6}
                        textAnchor={
                          idx === 0 ? 'start' : idx === chart.ticksX.length - 1 ? 'end' : 'middle'
                        }
                        className="th-axis-text"
                      >
                        {t.label}
                      </text>
                    ))}

                    {/* 交互准星 */}
                    {activePoint && (
                      <g>
                        <line
                          x1={activePoint.x}
                          y1={chart.padT}
                          x2={activePoint.x}
                          y2={chart.baseY}
                          stroke="var(--muted)"
                          strokeWidth="1"
                          strokeDasharray="2 2"
                          opacity="0.7"
                        />
                        <circle
                          cx={activePoint.x}
                          cy={activePoint.y}
                          r="4"
                          fill="var(--blue)"
                          stroke="var(--panel-solid)"
                          strokeWidth="2"
                        />
                      </g>
                    )}
                  </svg>
                ) : (
                  <div className="th-empty">
                    <Activity size={18} />
                    <span>
                      该实例在所选窗口内样本不足（当前 {summary.sample_count}{' '}
                      条）。后台巡检会自动记录流量与在线状态并保留 {summary.retain_days ?? 90}{' '}
                      天，积累后自动展示完整走势与预测。
                    </span>
                  </div>
                )}
              </div>

              {/* 5) 自适应时段 / 按日 / 跨月消耗分布柱状图 */}
              {breakdown && breakdown.items.length > 0 && (
                <div className="th-daily-card">
                  <div className="th-chart-head">
                    <span className="th-chart-title">
                      {hoveredBar ? (
                        <span className="tnum">
                          <b>{hoveredBar.label}</b> · 新增 <b>+{hoveredBar.delta_gb.toFixed(2)} GB</b>
                          {hoveredBar.is_peak && '（窗口峰值）'}
                        </span>
                      ) : (
                        breakdownTitle
                      )}
                    </span>
                    <span className="hint tnum" style={{ margin: 0 }}>
                      {breakdown.avg_gb > 0
                        ? `有量均值 ${breakdown.avg_gb.toFixed(1)} GB · 橙柱标示峰值`
                        : '单位：GB'}
                    </span>
                  </div>

                  <div
                    className={`th-bd-grid mode-${breakdown.mode}`}
                    style={{
                      gridTemplateColumns: `repeat(${breakdown.items.length}, minmax(0, 1fr))`,
                    }}
                    onMouseLeave={() => setHoverBarIdx(null)}
                  >
                    {breakdown.items.map((item, idx) => {
                      const pct = Math.min(100, Math.round((item.delta_gb / bdMax) * 100))
                      const dense = breakdown.items.length > 14
                      const showLabel =
                        !dense ||
                        idx === 0 ||
                        idx === breakdown.items.length - 1 ||
                        idx % Math.ceil(breakdown.items.length / 7) === 0 ||
                        item.is_peak
                      return (
                        <div
                          className={`th-daily-col${item.is_peak ? ' is-peak' : ''}${hoverBarIdx === idx ? ' is-hover' : ''}`}
                          key={item.key}
                          onMouseEnter={() => setHoverBarIdx(idx)}
                          title={`${item.label}：新增 +${item.delta_gb.toFixed(2)} GB`}
                        >
                          {!dense && (
                            <span className="th-daily-val tnum">
                              {item.delta_gb > 0 ? `+${item.delta_gb.toFixed(1)}` : '0'}
                            </span>
                          )}
                          <div className="th-daily-bar-track">
                            <div
                              className="th-daily-bar-fill"
                              style={{ height: `${item.delta_gb > 0 ? Math.max(8, pct) : 2}%` }}
                            />
                          </div>
                          <span className="th-daily-day tnum">{showLabel ? item.label : ''}</span>
                        </div>
                      )
                    })}
                  </div>
                </div>
              )}
                </>
              ) : null}
            </>
          )}
        </div>

        {/* 底部摘要栏 */}
        <div className="drawer-foot">
          <span className="foot-note tnum">
            {activeTab === 'probe'
              ? '实时数据来自 Monitor Hub（网卡口径含内网与重传）· 自动停机默认以阿里云 CDT 官方 API 为准'
              : `历史采样库默认保留 ${summary?.retain_days ?? 90} 天（覆盖近 3 个 CDT 自然月）· 零额外阿里云 API 消耗`}
          </span>
          <button type="button" className="btn primary sm" onClick={onClose}>
            完成
          </button>
        </div>
      </div>
    </div>
  )

  return createPortal(drawer, document.body)
}
