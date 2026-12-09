import { useCallback, useEffect, useMemo, useRef, useState } from 'react'
import { createPortal } from 'react-dom'
import {
  Activity,
  AlertTriangle,
  BarChart3,
  Clock,
  Gauge,
  Maximize2,
  Minimize2,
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
import { regionLabel } from '../regions'
import { clockText, dateText, monthDayTimeText } from '../time'
import { Badge, Segmented, statusLabel, statusTone } from './ui'
import ProbeLatencyPanel from './ProbeLatencyPanel'

type RangeKey = '24h' | '7d' | 'month' | '30d' | '90d'
export type DrawerTab = 'cdt' | 'probe'

/**
 * 通用「流量分析」入口默认选中的实例：
 * 1. 优先当前列表里「运行中且当班」的实例
 * 2. 其次当前列表里第一台「运行中」实例（多台在线时优先探针在线）
 * 3. 若当前筛选列表无运行中实例，再从全量列表按同规则回退
 * 4. 全部停机时回退至列表首台
 */
export function pickDefaultAnalysisServer(
  primary: Server[],
  fallback: Server[] = primary,
  isDuty?: (server: Server) => boolean,
): Server | null {
  const findRunning = (list: Server[]): Server | undefined => {
    const running = list.filter((s) => s.instance_status === 'Running')
    if (running.length === 0) return undefined
    if (isDuty) {
      const duty = running.find(isDuty)
      if (duty) return duty
    }
    const managedDuty = running.find((s) => Boolean(s.managed?.duty))
    if (managedDuty) return managedDuty
    const probeOnline = running.find((s) => Boolean(s.probe?.online))
    return probeOnline ?? running[0]
  }
  return findRunning(primary) ?? findRunning(fallback) ?? primary[0] ?? fallback[0] ?? null
}

const RANGE_OPTIONS: { value: RangeKey; label: string }[] = [
  { value: '24h', label: '24h' },
  { value: '7d', label: '7天' },
  { value: 'month', label: '本月' },
  { value: '30d', label: '30天' },
  { value: '90d', label: '90天' },
]

const PING_WINDOWS: { value: string; label: string }[] = [
  { value: '1', label: '1h' },
  { value: '6', label: '6h' },
  { value: '24', label: '24h' },
  { value: '168', label: '7天' },
]

const RANGE_TITLES: Record<RangeKey, string> = {
  '24h': '近 24 小时累计走势',
  '7d': '近 7 天累计走势',
  month: '本月累计走势与预测',
  '30d': '近 30 天累计走势',
  '90d': '近 90 天跨月走势',
}

/** 历史缓存 TTL（毫秒），与后端 45 秒 TTL 对齐 */
const CACHE_TTL_MS = 40_000
const PROBE_BG_REFRESH_MS = 45_000
const DRAWER_WIDE_KEY = 'cdt_drawer_wide'
const PROBE_HOURS_KEY = 'cdt_probe_hours'

function readStoredProbeHours(fallback: number): number {
  try {
    const raw = Number(localStorage.getItem(PROBE_HOURS_KEY))
    if ([1, 6, 24, 168].includes(raw)) return raw
  } catch {
    /* ignore */
  }
  return [1, 6, 24, 168].includes(fallback) ? fallback : 6
}

function readDrawerWide(): boolean {
  try {
    return localStorage.getItem(DRAWER_WIDE_KEY) === '1'
  } catch {
    return false
  }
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
  if (hours < 1) return `约 ${Math.max(1, Math.round(hours * 60))} 分钟`
  if (hours < 24) return `约 ${hours.toFixed(1)} 小时`
  const days = Math.floor(hours / 24)
  const remH = Math.round(hours % 24)
  if (days >= 90) return `约 ${days} 天`
  return remH > 0 ? `约 ${days} 天 ${remH}h` : `约 ${days} 天`
}

function calibrationKindLabel(kind?: string): string {
  switch (kind) {
    case 'settled_auto':
      return '落定归零'
    case 'official_catchup':
      return '官方追平'
    case 'window_cap':
      return '24h 纠偏'
    case 'manual':
      return '手动对齐'
    case 'month_reset':
      return '跨月重置'
    case 'init_month_tx':
      return '月累计锚定'
    default:
      return '自动校准'
  }
}

export default function TrafficHistoryModal({
  server,
  servers,
  initialTab = 'cdt',
  defaultPingHours = 6,
  probeEnabled = false,
  onOpenProbeSettings,
  onSelectServer,
  onClose,
}: {
  server: Server
  servers?: Server[]
  initialTab?: DrawerTab
  defaultPingHours?: number
  probeEnabled?: boolean
  onOpenProbeSettings?: () => void
  onSelectServer?: (srv: Server) => void
  onClose: () => void
}) {
  // 用原始值而不是 server.probe 对象引用作为 effect 依赖，彻底消除每 5 秒轮询导致的清空闪白
  const serverId = server.id
  const hasProbe = Boolean(server.probe)
  const probeNodeId = server.probe?.node_id ?? 0

  const [activeTab, setActiveTab] = useState<DrawerTab>(() =>
    initialTab === 'probe' && hasProbe ? 'probe' : 'cdt',
  )
  const [wide, setWide] = useState<boolean>(() => readDrawerWide())
  const toggleWide = () => {
    setWide((prev) => {
      const next = !prev
      try {
        localStorage.setItem(DRAWER_WIDE_KEY, next ? '1' : '0')
      } catch {
        /* ignore */
      }
      return next
    })
  }
  const [range, setRange] = useState<RangeKey>('month')
  const [loading, setLoading] = useState(true)
  const [refreshing, setRefreshing] = useState(false)
  const [error, setError] = useState('')
  const [summary, setSummary] = useState<ServerTrafficSummary | null>(null)
  const [liveProbe, setLiveProbe] = useState<ServerProbe | null>(server.probe ?? null)
  const [hoverIdx, setHoverIdx] = useState<number | null>(null)
  const [hoverBarIdx, setHoverBarIdx] = useState<number | null>(null)

  // Monitor 探针历史与延迟曲线状态（窗口偏好存在本地浏览器，无需占用后端设置）
  const [pingHours, setPingHoursState] = useState<number>(() =>
    readStoredProbeHours(defaultPingHours),
  )
  const setPingHours = (hours: number) => {
    setPingHoursState(hours)
    try {
      localStorage.setItem(PROBE_HOURS_KEY, String(hours))
    } catch {
      /* ignore */
    }
  }
  const [trimPeaks, setTrimPeaks] = useState(false)
  const [probeLoading, setProbeLoading] = useState(false)
  const [probeRefreshing, setProbeRefreshing] = useState(false)
  const [probeError, setProbeError] = useState('')
  const [probeHistory, setProbeHistory] = useState<ProbeHistoryResponse | null>(null)
  const [calibrating, setCalibrating] = useState(false)
  const [calDone, setCalDone] = useState(false)

  const handleAlignCalibration = useCallback(async () => {
    if (calibrating) return
    setCalibrating(true)
    setCalDone(false)
    try {
      const res = await api<{ ok: boolean; probe?: ServerProbe | null }>(
        `/api/v1/servers/${serverId}/probe-calibrate`,
        { method: 'POST' },
      )
      if (res.probe) setLiveProbe(res.probe)
      setCalDone(true)
      window.setTimeout(() => setCalDone(false), 2200)
    } catch (err) {
      setError(err instanceof Error ? err.message : '对齐校准失败')
    } finally {
      setCalibrating(false)
    }
  }, [calibrating, serverId])

  // 会话内内存缓存 + 请求序号防竞态：切窗口/切 Tab 零闪白，后台静默更新
  const cdtCacheRef = useRef<Map<string, { data: ServerTrafficSummary; ts: number }>>(new Map())
  const probeCacheRef = useRef<Map<string, { data: ProbeHistoryResponse; ts: number }>>(new Map())
  const cdtReqRef = useRef(0)
  const probeReqRef = useRef(0)
  const prevCdtServerRef = useRef(serverId)
  const prevProbeServerRef = useRef(serverId)

  // 仅平滑更新实时 CPU / 内存 / 硬盘 / 网速快照，不触发任何历史重拉
  useEffect(() => {
    if (server.probe) setLiveProbe(server.probe)
    else setLiveProbe(null)
  }, [server.probe])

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
    async (r: RangeKey, opts?: { force?: boolean; silent?: boolean }) => {
      const key = `${serverId}:${r}`
      const cached = cdtCacheRef.current.get(key)
      const now = Date.now()
      const switchedServer = prevCdtServerRef.current !== serverId
      prevCdtServerRef.current = serverId

      if (cached) {
        setSummary(cached.data)
        if (!opts?.force && now - cached.ts < CACHE_TTL_MS) {
          setLoading(false)
          setError('')
          return
        }
      } else if (switchedServer) {
        setSummary(null)
      }

      const seq = ++cdtReqRef.current
      if (opts?.silent) {
        setRefreshing(true)
      } else {
        setLoading(true)
        setRefreshing(true)
      }
      setError('')
      if (!opts?.silent) {
        setHoverIdx(null)
        setHoverBarIdx(null)
      }
      try {
        const res = await api<ServerSamplesResponse>(
          `/api/v1/servers/${serverId}/samples?range=${r}`,
        )
        if (seq !== cdtReqRef.current) return
        if (res.summary) {
          cdtCacheRef.current.set(key, { data: res.summary, ts: Date.now() })
        }
        setSummary(res.summary)
        if (res.probe !== undefined && res.probe) setLiveProbe(res.probe)
      } catch (err) {
        if (seq !== cdtReqRef.current) return
        setError(err instanceof Error ? err.message : '加载历史流量失败')
      } finally {
        if (seq === cdtReqRef.current) {
          setLoading(false)
          setRefreshing(false)
        }
      }
    },
    [serverId],
  )

  const fetchProbeHistory = useCallback(
    async (hrs: number, opts?: { force?: boolean; silent?: boolean }) => {
      if (!hasProbe) {
        setProbeHistory(null)
        setProbeLoading(false)
        return
      }
      const key = `${serverId}:${probeNodeId}:${hrs}`
      const cached = probeCacheRef.current.get(key)
      const now = Date.now()
      const switchedServer = prevProbeServerRef.current !== serverId
      prevProbeServerRef.current = serverId

      if (cached) {
        setProbeHistory(cached.data)
        if (!opts?.force && now - cached.ts < CACHE_TTL_MS) {
          setProbeLoading(false)
          setProbeError('')
          return
        }
      } else if (switchedServer) {
        setProbeHistory(null)
      }

      const seq = ++probeReqRef.current
      if (opts?.silent) {
        setProbeRefreshing(true)
      } else {
        setProbeLoading(true)
        setProbeRefreshing(true)
      }
      setProbeError('')
      try {
        const res = await api<ProbeHistoryResponse>(
          `/api/v1/servers/${serverId}/probe-history?hours=${hrs}`,
        )
        if (seq !== probeReqRef.current) return
        probeCacheRef.current.set(key, { data: res, ts: Date.now() })
        setProbeHistory(res)
        if (res.probe) setLiveProbe(res.probe)
      } catch (err) {
        if (seq !== probeReqRef.current) return
        setProbeError(err instanceof Error ? err.message : '拉取探针历史失败')
      } finally {
        if (seq === probeReqRef.current) {
          setProbeLoading(false)
          setProbeRefreshing(false)
        }
      }
    },
    [serverId, hasProbe, probeNodeId],
  )

  useEffect(() => {
    void fetchHistory(range)
  }, [fetchHistory, range])

  useEffect(() => {
    if (activeTab === 'probe' && hasProbe) {
      void fetchProbeHistory(pingHours)
    }
  }, [activeTab, hasProbe, pingHours, fetchProbeHistory])

  // 停留在探针 Tab 时按 45s 静默更新延迟/资源曲线（stale-while-revalidate，零闪白）
  useEffect(() => {
    if (activeTab !== 'probe' || !hasProbe) return
    const timer = window.setInterval(() => {
      if (!document.hidden) {
        void fetchProbeHistory(pingHours, { force: true, silent: true })
      }
    }, PROBE_BG_REFRESH_MS)
    return () => window.clearInterval(timer)
  }, [activeTab, hasProbe, pingHours, fetchProbeHistory])

  const chart = useMemo(() => {
    if (!summary || summary.points.length < 2) return null
    const W = 820
    const H = 222
    const padL = 46
    const padR = 14
    const padT = 18
    const padB = 26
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
    const barW = Math.max(2.5, Math.min(10, actualW / pts.length - 2))

    const bars = coords.map((c) => {
      const h = c.pt.delta_gb > 0 ? Math.max(2, (c.pt.delta_gb / maxDelta) * (innerH * 0.25)) : 0
      return { x: c.x - barW / 2, y: baseY - h, w: barW, h }
    })

    let projection: {
      x1: number
      y1: number
      x2: number
      y2: number
      label: string
      hitsThreshold: boolean
    } | null = null
    if (showProjection && summary.projected_month_end_gb !== undefined) {
      const last = coords[coords.length - 1]
      const endX = padL + innerW
      const endGb = summary.projected_month_end_gb
      const hitsThreshold = endGb >= summary.threshold_gb && summary.threshold_gb > last.pt.used_gb
      if (hitsThreshold) {
        const ratio =
          (summary.threshold_gb - last.pt.used_gb) / Math.max(0.01, endGb - last.pt.used_gb)
        const hitX = last.x + (endX - last.x) * Math.max(0.08, Math.min(1, ratio))
        projection = {
          x1: last.x,
          y1: last.y,
          x2: hitX,
          y2: thrY,
          label: summary.eta_ts ? `${monthDayTimeText(summary.eta_ts).slice(0, 5)} 触达` : '预计触达',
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
          title: '已触达停机阈值',
          meta: `距次月清零 ${daysLeft} 天`,
        }
      case 'will_exceed':
        return {
          tone: 'warn',
          icon: AlertTriangle,
          title: `预计提前触达阈值（${summary.eta_hours !== null ? formatEtaDuration(summary.eta_hours) : '即将'}）`,
          meta: `距清零 ${daysLeft} 天`,
        }
      case 'tight':
        return {
          tone: 'warn',
          icon: Gauge,
          title: `本月余量偏紧 · 月底预计 ${proj.toFixed(1)} GB`,
          meta: `余量 ${buffer.toFixed(1)} GB`,
        }
      case 'safe':
        return {
          tone: 'ok',
          icon: ShieldCheck,
          title: `预计安全过月 · 月底约 ${proj.toFixed(1)} GB`,
          meta: `余量 ${buffer.toFixed(1)} GB`,
        }
      default:
        return {
          tone: 'info',
          icon: Activity,
          title: '正在积累历史采样',
          meta: `保留 ${summary.retain_days ?? 90} 天`,
        }
    }
  }, [summary])

  const breakdownTitle =
    breakdown?.mode === 'hourly'
      ? '每 2 小时增量'
      : breakdown?.mode === 'monthly'
        ? '近 3 月账期对比'
        : range === 'month'
          ? '本月每日新增'
          : range === '30d'
            ? '近 30 日新增'
            : '近 7 日新增'

  const isSpinning = activeTab === 'probe' ? probeRefreshing : refreshing
  const unbilledGb = liveProbe?.unbilled_tx_gb ?? 0

  const drawer = (
    <div
      className="drawer-backdrop"
      role="dialog"
      aria-modal="true"
      aria-label={`${server.label} 流量分析`}
      onMouseDown={(event) => {
        if (event.target === event.currentTarget) onClose()
      }}
    >
      <div className={`drawer-panel${wide ? ' is-wide' : ''}`}>
        {/* 精简两行粘性顶栏：行① 实例 + 状态/地域 + 刷新/关闭；行② Tab + 窗口切换 */}
        <div className="drawer-head">
          <div className="drawer-title-row">
            <div className="drawer-title-left">
              <BarChart3 size={15} style={{ color: 'var(--accent)', flexShrink: 0 }} />
              {servers && servers.length > 1 && onSelectServer ? (
                <select
                  className="select drawer-server-select"
                  aria-label="切换分析实例"
                  title={server.instance_id}
                  value={server.id}
                  onChange={(event) => {
                    const next = servers.find((s) => s.id === Number(event.target.value))
                    if (next) onSelectServer(next)
                  }}
                >
                  {servers.map((item) => (
                    <option key={item.id} value={item.id}>
                      {item.label}
                    </option>
                  ))}
                </select>
              ) : (
                <h2 title={server.instance_id}>{server.label}</h2>
              )}
              <Badge
                tone={statusTone(server.instance_status)}
                pulse={server.instance_status === 'Running'}
              >
                {statusLabel(server.instance_status, server.stopped_mode)}
              </Badge>
              <span className="drawer-region" title={`${server.region_id} · ${server.instance_id}`}>
                {regionLabel(server.region_id)}
              </span>
            </div>
            <div className="drawer-head-actions">
              <button
                type="button"
                className="btn ghost icon sm"
                title="立即刷新"
                onClick={() =>
                  activeTab === 'probe'
                    ? void fetchProbeHistory(pingHours, { force: true, silent: Boolean(probeHistory) })
                    : void fetchHistory(range, { force: true, silent: Boolean(summary) })
                }
              >
                <RefreshCw size={13} className={isSpinning ? 'spin' : ''} />
              </button>
              <button
                type="button"
                className="btn ghost icon sm drawer-expand-btn"
                title={wide ? '恢复默认宽度（61.8%）' : '宽屏视图（75%）'}
                aria-label={wide ? '恢复默认宽度' : '切换宽屏视图'}
                aria-pressed={wide}
                onClick={toggleWide}
              >
                {wide ? <Minimize2 size={13} /> : <Maximize2 size={13} />}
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

          <div className="drawer-nav-row">
            <div className="drawer-tabs" role="tablist" aria-label="分析维度">
              <button
                type="button"
                role="tab"
                aria-selected={activeTab === 'cdt'}
                className={`drawer-tab${activeTab === 'cdt' ? ' is-active' : ''}`}
                onClick={() => setActiveTab('cdt')}
              >
                CDT 账期
              </button>
              <button
                type="button"
                role="tab"
                aria-selected={activeTab === 'probe'}
                className={`drawer-tab${activeTab === 'probe' ? ' is-active' : ''}`}
                title={liveProbe?.node_name ? `关联节点：${liveProbe.node_name}` : undefined}
                onClick={() => setActiveTab('probe')}
              >
                实时探针
              </button>
            </div>

            <div className="drawer-nav-controls">
              {activeTab === 'cdt' ? (
                <Segmented
                  value={range}
                  onChange={(val) => setRange(val as RangeKey)}
                  options={RANGE_OPTIONS}
                />
              ) : hasProbe ? (
                <>
                  <button
                    type="button"
                    className={`pr-trim-btn${trimPeaks ? ' on' : ''}`}
                    onClick={() => setTrimPeaks((v) => !v)}
                    title="平方根纵轴缩放，压低偶发毛刺"
                  >
                    <i />
                    削峰
                  </button>
                  <Segmented
                    value={String(pingHours)}
                    onChange={(v) => setPingHours(Number(v))}
                    options={PING_WINDOWS}
                  />
                </>
              ) : null}
            </div>
          </div>
        </div>

        {/* 主体可滚动区：scrollbar-gutter: stable 锁定横向宽度零漂移 */}
        <div className="drawer-body">
          {activeTab === 'probe' ? (
            <ProbeLatencyPanel
              probe={liveProbe}
              history={probeHistory}
              hours={pingHours}
              trimPeaks={trimPeaks}
              loading={probeLoading}
              error={probeError}
              probeEnabled={probeEnabled || hasProbe}
              onOpenProbeSettings={
                onOpenProbeSettings
                  ? () => {
                      onClose()
                      onOpenProbeSettings()
                    }
                  : undefined
              }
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
                <div className="pr-skeleton-stack" aria-busy="true" aria-label="正在加载历史流量">
                  <div className="pr-skeleton" style={{ height: 42 }} />
                  <div className="pr-skeleton" style={{ height: 74 }} />
                  <div className="pr-skeleton" style={{ height: 240 }} />
                </div>
              ) : summary ? (
                <div className={`pr-history-stack${loading ? ' is-fetching' : ''}`}>
                  {/* 1) 单行过月结论 */}
                  {verdictInfo && (
                    <div className={`th-verdict is-compact tone-${verdictInfo.tone}`}>
                      <verdictInfo.icon size={14} className="th-verdict-icon" />
                      <strong>{verdictInfo.title}</strong>
                      <span className="th-verdict-meta tnum">{verdictInfo.meta}</span>
                    </div>
                  )}

                  {/* 2) 账期进度 vs 阈值进度 */}
                  <div className="th-pacing-card">
                    <div className="th-pacing-row">
                      <span className="th-pacing-label">时间进度</span>
                      <div className="th-pacing-track">
                        <div
                          className="th-pacing-fill is-time"
                          style={{ width: `${Math.min(100, summary.month_elapsed_pct ?? 0)}%` }}
                        />
                      </div>
                      <span className="th-pacing-num tnum">
                        {(summary.month_elapsed_pct ?? 0).toFixed(0)}% · 剩{' '}
                        {summary.days_left_in_month ?? 0} 天
                      </span>
                    </div>
                    <div className="th-pacing-row">
                      <span className="th-pacing-label">阈值已用</span>
                      <div className="th-pacing-track">
                        <div
                          className={`th-pacing-fill ${
                            (summary.threshold_used_pct ?? 0) >= 100
                              ? 'is-danger'
                              : (summary.threshold_used_pct ?? 0) >
                                  (summary.month_elapsed_pct ?? 0) + 15
                                ? 'is-warn'
                                : 'is-ok'
                          }`}
                          style={{ width: `${Math.min(100, summary.threshold_used_pct ?? 0)}%` }}
                        />
                      </div>
                      <span className="th-pacing-num tnum">
                        {summary.current_gb.toFixed(1)}
                        {unbilledGb >= 0.05 ? (
                          <em className="meter-est" title="探针估算未入账出向增量">
                            {' '}
                            +{unbilledGb.toFixed(1)}
                          </em>
                        ) : null}{' '}
                        / {summary.threshold_gb.toFixed(0)} GB（
                        {(summary.threshold_used_pct ?? 0).toFixed(0)}%）
                      </span>
                    </div>
                    {liveProbe && (
                      <div className="th-cal-row tnum">
                        <div className="th-cal-metrics">
                          <span>
                            探针本月 <strong>{liveProbe.month_tx_gb.toFixed(2)} GB</strong>
                          </span>
                          <span className="th-cal-sep">·</span>
                          <span>
                            偏置{' '}
                            <strong>
                              {(() => {
                                const b = liveProbe.bias_gb ?? 0
                                const sign = b > 0.005 ? '+' : ''
                                const pct =
                                  liveProbe.drift_pct !== null &&
                                  liveProbe.drift_pct !== undefined
                                    ? ` (${liveProbe.drift_pct > 0 ? '+' : ''}${liveProbe.drift_pct.toFixed(1)}%)`
                                    : ''
                                return `${sign}${b.toFixed(2)} GB${pct}`
                              })()}
                            </strong>
                          </span>
                          <span className="th-cal-sep">·</span>
                          <span className="th-cal-tag">
                            {liveProbe.lag_window_hours ?? 24}h 窗 ·{' '}
                            {calibrationKindLabel(liveProbe.calibration_kind)}
                            {liveProbe.calibrated_at
                              ? ` ${clockText(liveProbe.calibrated_at)}`
                              : ''}
                          </span>
                        </div>
                        <button
                          type="button"
                          className={`th-cal-btn${calDone ? ' is-done' : ''}`}
                          disabled={calibrating}
                          title="将探针校准偏置立即对齐到当前阿里云官方读数（例如刚跑完大流量内网拷贝时）"
                          onClick={() => void handleAlignCalibration()}
                        >
                          {calibrating ? '对齐中…' : calDone ? '已对齐官方' : '按官方对齐'}
                        </button>
                      </div>
                    )}
                  </div>

                  {/* 3) 4 格精炼指标 */}
                  <div className="th-kpis">
                    <div className="th-kpi">
                      <span className="th-kpi-label">窗口新增</span>
                      <strong className="th-kpi-val tnum">+{summary.delta_gb.toFixed(2)} GB</strong>
                      <span className="th-kpi-sub tnum">
                        {breakdown?.peak
                          ? `峰值 ${breakdown.peak.label} +${breakdown.peak.delta_gb.toFixed(1)}G`
                          : `余量 ${summary.remaining_gb.toFixed(1)} GB`}
                      </span>
                    </div>

                    <div className="th-kpi">
                      <span className="th-kpi-label">自然日均</span>
                      <strong className="th-kpi-val tnum">
                        {summary.burn_rate_day.toFixed(1)}
                        <small> GB/天</small>
                      </strong>
                      <span className="th-kpi-sub tnum">
                        {summary.burn_rate_gbh.toFixed(2)} GB/h · 含停机
                      </span>
                    </div>

                    <div className="th-kpi">
                      <span className="th-kpi-label">在线实速</span>
                      <strong className="th-kpi-val tnum">
                        {(summary.active_rate_gbh ?? summary.burn_rate_gbh).toFixed(2)}
                        <small> GB/h</small>
                      </strong>
                      <span className="th-kpi-sub tnum">
                        在线占比 {(summary.duty_ratio_pct ?? 0).toFixed(0)}%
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
                        <Clock size={11} /> 预计触达
                      </span>
                      <strong className="th-kpi-val tnum">
                        {summary.eta_state === 'reached'
                          ? '已达阈值'
                          : summary.eta_hours !== null
                            ? formatEtaDuration(summary.eta_hours)
                            : summary.eta_state === 'insufficient'
                              ? '待积累'
                              : '消耗极低'}
                      </strong>
                      <span className="th-kpi-sub tnum">
                        {summary.eta_ts && summary.eta_state !== 'reached'
                          ? monthDayTimeText(summary.eta_ts)
                          : `在线 ${(summary.active_hours ?? 0).toFixed(1)}h`}
                      </span>
                    </div>
                  </div>

                  {/* 4) 主走势图 */}
                  <div className="th-chart-card">
                    <div className="th-chart-head">
                      <span className="th-chart-title">
                        <TrendingUp size={12} />
                        {activePoint ? (
                          <span className="tnum">
                            {monthDayTimeText(activePoint.pt.ts)} ·{' '}
                            <b>{activePoint.pt.used_gb.toFixed(2)} GB</b>
                            {activePoint.pt.delta_gb > 0 &&
                              ` (+${activePoint.pt.delta_gb.toFixed(2)})`}
                          </span>
                        ) : (
                          <span>{RANGE_TITLES[range]}</span>
                        )}
                      </span>
                      <span className="ink-spark-legend">
                        <span className="ink-legend-item">
                          <i className="th-band-swatch" /> 在线
                        </span>
                        <span className="ink-legend-item">
                          <i className="ink-legend-line" /> 累计
                        </span>
                        <span className="ink-legend-item">
                          <i className="ink-legend-line dashed" /> 阈值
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
                            <stop offset="0%" stopColor="var(--blue)" stopOpacity="0.24" />
                            <stop offset="100%" stopColor="var(--blue)" stopOpacity="0.02" />
                          </linearGradient>
                        </defs>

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
                            <text
                              x={chart.padL - 7}
                              y={t.y + 3.5}
                              textAnchor="end"
                              className="th-axis-text"
                            >
                              {t.label}
                            </text>
                          </g>
                        ))}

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
                              opacity={hoverIdx === idx ? 0.62 : 0.22}
                            />
                          ) : null,
                        )}

                        <path d={chart.areaPath} fill="url(#thAreaGrad)" />
                        <path
                          d={chart.linePath}
                          fill="none"
                          stroke="var(--blue)"
                          strokeWidth="1.9"
                          strokeLinecap="round"
                        />

                        {chart.projection && (
                          <g>
                            <line
                              x1={chart.projection.x1}
                              y1={chart.projection.y1}
                              x2={chart.projection.x2}
                              y2={chart.projection.y2}
                              stroke={
                                chart.projection.hitsThreshold ? 'var(--accent)' : 'var(--blue)'
                              }
                              strokeWidth="1.5"
                              strokeDasharray="4 4"
                              opacity="0.85"
                            />
                            <circle
                              cx={chart.projection.x2}
                              cy={chart.projection.y2}
                              r="3.2"
                              fill={
                                chart.projection.hitsThreshold ? 'var(--accent)' : 'var(--blue)'
                              }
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

                        <line
                          x1={chart.padL}
                          y1={chart.thrY}
                          x2={chart.W - chart.padR}
                          y2={chart.thrY}
                          stroke="var(--accent)"
                          strokeWidth="1.25"
                          strokeDasharray="4 4"
                          opacity="0.84"
                        />
                        <text
                          x={chart.padL + 5}
                          y={Math.max(chart.padT + 10, chart.thrY - 5)}
                          textAnchor="start"
                          className="th-thr-label"
                        >
                          阈值 {summary.threshold_gb.toFixed(0)} GB
                        </text>

                        {chart.ticksX.map((t, idx) => (
                          <text
                            key={`${t.label}-${idx}`}
                            x={t.x}
                            y={chart.H - 6}
                            textAnchor={
                              idx === 0
                                ? 'start'
                                : idx === chart.ticksX.length - 1
                                  ? 'end'
                                  : 'middle'
                            }
                            className="th-axis-text"
                          >
                            {t.label}
                          </text>
                        ))}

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
                              r="3.8"
                              fill="var(--blue)"
                              stroke="var(--panel-solid)"
                              strokeWidth="2"
                            />
                          </g>
                        )}
                      </svg>
                    ) : (
                      <div className="th-empty">
                        <Activity size={17} />
                        <span>
                          当前窗口样本不足（{summary.sample_count} 条），巡检积累后自动生成走势。
                        </span>
                      </div>
                    )}
                  </div>

                  {/* 5) 分段 / 按日 / 跨月柱状图 */}
                  {breakdown && breakdown.items.length > 0 && (
                    <div className="th-daily-card">
                      <div className="th-chart-head">
                        <span className="th-chart-title">
                          {hoveredBar ? (
                            <span className="tnum">
                              <b>{hoveredBar.label}</b> · +{hoveredBar.delta_gb.toFixed(2)} GB
                            </span>
                          ) : (
                            breakdownTitle
                          )}
                        </span>
                        <span className="hint tnum" style={{ margin: 0 }}>
                          {breakdown.avg_gb > 0 ? `均值 ${breakdown.avg_gb.toFixed(1)} GB` : 'GB'}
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
                              title={`${item.label}：+${item.delta_gb.toFixed(2)} GB`}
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
                              <span className="th-daily-day tnum">
                                {showLabel ? item.label : ''}
                              </span>
                            </div>
                          )
                        })}
                      </div>
                    </div>
                  )}
                </div>
              ) : null}
            </>
          )}
        </div>
      </div>
    </div>
  )

  return createPortal(drawer, document.body)
}
