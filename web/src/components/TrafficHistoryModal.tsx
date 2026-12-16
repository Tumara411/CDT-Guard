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
import { pickDefaultAnalysisServer, type DrawerTab } from '../lib/analysis'
import { Badge, Segmented, statusLabel, statusTone } from './ui'
import ProbeLatencyPanel from './ProbeLatencyPanel'

export { pickDefaultAnalysisServer, type DrawerTab }
type RangeKey = '24h' | '7d' | 'month' | '30d' | '90d'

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

function formatBreakdownLabel(
  label: string,
  range: RangeKey,
  mode: string,
  count: number,
): string {
  if (range === 'month' && mode === 'daily' && count >= 8 && label.includes('-')) {
    return `${Number(label.split('-')[1])}日`
  }
  return label
}

function selectBreakdownLabelIndices(
  items: { label: string }[],
  range: RangeKey,
  mode: string,
): Set<number> {
  const n = items.length
  const visible = new Set<number>()
  if (n === 0) return visible
  if (n <= 12) {
    for (let i = 0; i < n; i++) visible.add(i)
    return visible
  }

  visible.add(0)
  visible.add(n - 1)

  if (range === 'month' && mode === 'daily') {
    for (let i = 1; i < n - 1; i++) {
      const lbl = items[i].label
      const dayNum = lbl.includes('-') ? Number(lbl.split('-')[1]) : i + 1
      if (dayNum % 5 === 0 && i >= 3 && n - 1 - i >= 3) {
        visible.add(i)
      }
    }
    return visible
  }

  const targetTicks = 6
  const step = Math.max(2, Math.ceil((n - 1) / (targetTicks - 1)))
  const minGap = Math.max(3, Math.floor(step * 0.65))
  for (let i = step; i < n - 1; i += step) {
    if (n - 1 - i >= minGap) {
      visible.add(i)
    }
  }
  return visible
}

type Pt2 = { x: number; y: number }

/** Fritsch-Carlson 单调三次样条控制点：平台期零过冲、双线差值带像素级严丝合缝 */
function monotoneBeziers(
  points: Pt2[],
): { p1: Pt2; cp1: Pt2; cp2: Pt2; p2: Pt2 }[] {
  const n = points.length
  if (n < 2) return []
  const dx: number[] = []
  const slopes: number[] = []
  for (let i = 0; i < n - 1; i++) {
    const d = points[i + 1].x - points[i].x
    dx.push(d)
    slopes.push(d > 1e-6 ? (points[i + 1].y - points[i].y) / d : 0)
  }
  const m = new Array<number>(n).fill(0)
  m[0] = slopes[0]
  m[n - 1] = slopes[n - 2]
  for (let i = 1; i < n - 1; i++) {
    if (slopes[i - 1] * slopes[i] <= 0) {
      m[i] = 0
    } else {
      m[i] = (slopes[i - 1] + slopes[i]) * 0.5
    }
  }
  for (let i = 0; i < n - 1; i++) {
    const s = slopes[i]
    if (Math.abs(s) < 1e-9) {
      m[i] = 0
      m[i + 1] = 0
    } else {
      const a = m[i] / s
      const b = m[i + 1] / s
      const sq = a * a + b * b
      if (sq > 9) {
        const tau = 3 / Math.sqrt(sq)
        m[i] = tau * a * s
        m[i + 1] = tau * b * s
      }
    }
  }
  const segs: { p1: Pt2; cp1: Pt2; cp2: Pt2; p2: Pt2 }[] = []
  for (let i = 0; i < n - 1; i++) {
    const p1 = points[i]
    const p2 = points[i + 1]
    const step = dx[i] / 3
    segs.push({
      p1,
      cp1: { x: p1.x + step, y: p1.y + m[i] * step },
      cp2: { x: p2.x - step, y: p2.y - m[i + 1] * step },
      p2,
    })
  }
  return segs
}

function smoothPath(points: Pt2[]): string {
  if (points.length === 0) return ''
  if (points.length === 1) return `M ${points[0].x.toFixed(1)} ${points[0].y.toFixed(1)}`
  const segs = monotoneBeziers(points)
  let d = `M ${points[0].x.toFixed(1)} ${points[0].y.toFixed(1)}`
  for (const s of segs) {
    d += ` C ${s.cp1.x.toFixed(1)} ${s.cp1.y.toFixed(1)}, ${s.cp2.x.toFixed(1)} ${s.cp2.y.toFixed(1)}, ${s.p2.x.toFixed(1)} ${s.p2.y.toFixed(1)}`
  }
  return d
}

/** 构造上边界（探针估算）与下边界（官方 CDT）之间的严密滞后差值带 Path */
function ribbonPath(topPoints: Pt2[], bottomPoints: Pt2[]): string {
  if (topPoints.length < 2 || topPoints.length !== bottomPoints.length) return ''
  const topSegs = monotoneBeziers(topPoints)
  const botSegs = monotoneBeziers(bottomPoints)
  let d = `M ${topPoints[0].x.toFixed(1)} ${topPoints[0].y.toFixed(1)}`
  for (const s of topSegs) {
    d += ` C ${s.cp1.x.toFixed(1)} ${s.cp1.y.toFixed(1)}, ${s.cp2.x.toFixed(1)} ${s.cp2.y.toFixed(1)}, ${s.p2.x.toFixed(1)} ${s.p2.y.toFixed(1)}`
  }
  const lastBot = bottomPoints[bottomPoints.length - 1]
  d += ` L ${lastBot.x.toFixed(1)} ${lastBot.y.toFixed(1)}`
  for (let i = botSegs.length - 1; i >= 0; i--) {
    const s = botSegs[i]
    d += ` C ${s.cp2.x.toFixed(1)} ${s.cp2.y.toFixed(1)}, ${s.cp1.x.toFixed(1)} ${s.cp1.y.toFixed(1)}, ${s.p1.x.toFixed(1)} ${s.p1.y.toFixed(1)}`
  }
  return `${d} Z`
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

  const prevTabServerRef = useRef(serverId)
  useEffect(() => {
    if (prevTabServerRef.current !== serverId) {
      prevTabServerRef.current = serverId
      // 仅在切换实例且新实例无探针时回退到 CDT 账期，允许用户在未绑定探针的机器上点击「实时探针」查看引导
      if (!hasProbe && activeTab === 'probe') {
        setActiveTab('cdt')
      }
      setProbeHistory(null)
      setProbeError('')
    }
  }, [serverId, hasProbe, activeTab])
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

  // 会话内内存缓存 + 请求序号防竞态：切窗口/切 Tab 零闪白，后台静默更新
  const cdtCacheRef = useRef<Map<string, { data: ServerTrafficSummary; ts: number }>>(new Map())
  const probeCacheRef = useRef<Map<string, { data: ProbeHistoryResponse; ts: number }>>(new Map())
  const cdtReqRef = useRef(0)
  const probeReqRef = useRef(0)
  const cdtAbortRef = useRef<AbortController | null>(null)
  const probeAbortRef = useRef<AbortController | null>(null)
  const prevCdtServerRef = useRef(serverId)
  const prevProbeServerRef = useRef(serverId)

  useEffect(() => {
    return () => {
      cdtAbortRef.current?.abort()
      probeAbortRef.current?.abort()
    }
  }, [])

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
        if (!opts?.silent) {
          setHoverIdx(null)
          setHoverBarIdx(null)
        }
        if (!opts?.force && now - cached.ts < CACHE_TTL_MS) {
          setLoading(false)
          setError('')
          return
        }
      } else if (switchedServer) {
        setSummary(null)
      }

      const seq = ++cdtReqRef.current
      cdtAbortRef.current?.abort()
      const ctrl = new AbortController()
      cdtAbortRef.current = ctrl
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
          { signal: ctrl.signal },
        )
        if (seq !== cdtReqRef.current || ctrl.signal.aborted) return
        if (res.summary) {
          cdtCacheRef.current.set(key, { data: res.summary, ts: Date.now() })
        }
        setSummary(res.summary)
        if (res.probe !== undefined && res.probe) setLiveProbe(res.probe)
      } catch (err) {
        if (seq !== cdtReqRef.current || ctrl.signal.aborted) return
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
      cdtCacheRef.current.clear()
      void fetchHistory(range, { force: true, silent: true })
      setCalDone(true)
      window.setTimeout(() => setCalDone(false), 2200)
    } catch (err) {
      setError(err instanceof Error ? err.message : '对齐校准失败')
    } finally {
      setCalibrating(false)
    }
  }, [calibrating, serverId, range, fetchHistory])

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
      probeAbortRef.current?.abort()
      const ctrl = new AbortController()
      probeAbortRef.current = ctrl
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
          { signal: ctrl.signal },
        )
        if (seq !== probeReqRef.current || ctrl.signal.aborted) return
        probeCacheRef.current.set(key, { data: res, ts: Date.now() })
        setProbeHistory(res)
        if (res.probe) setLiveProbe(res.probe)
      } catch (err) {
        if (seq !== probeReqRef.current || ctrl.signal.aborted) return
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

  // 停留在探针 Tab 时按 45s 静默更新延迟/资源曲线；切回前台标签页时自动校验陈旧数据
  useEffect(() => {
    const onVisibility = () => {
      if (document.hidden) return
      if (activeTab === 'probe' && hasProbe) {
        const key = `${serverId}:${probeNodeId}:${pingHours}`
        const hit = probeCacheRef.current.get(key)
        if (!hit || Date.now() - hit.ts >= CACHE_TTL_MS) {
          void fetchProbeHistory(pingHours, { force: true, silent: true })
        }
      } else if (activeTab === 'cdt') {
        const key = `${serverId}:${range}`
        const hit = cdtCacheRef.current.get(key)
        if (!hit || Date.now() - hit.ts >= CACHE_TTL_MS) {
          void fetchHistory(range, { force: true, silent: true })
        }
      }
    }
    document.addEventListener('visibilitychange', onVisibility)
    if (activeTab !== 'probe' || !hasProbe) {
      return () => document.removeEventListener('visibilitychange', onVisibility)
    }
    const timer = window.setInterval(() => {
      if (!document.hidden) {
        void fetchProbeHistory(pingHours, { force: true, silent: true })
      }
    }, PROBE_BG_REFRESH_MS)
    return () => {
      window.clearInterval(timer)
      document.removeEventListener('visibilitychange', onVisibility)
    }
  }, [activeTab, hasProbe, serverId, probeNodeId, pingHours, range, fetchHistory, fetchProbeHistory])

  const chart = useMemo(() => {
    if (!summary || summary.points.length < 2) return null
    const W = 820
    const H = 226
    const padL = 46
    const padR = 14
    const padT = 22
    const padB = 26
    const innerW = W - padL - padR
    const innerH = H - padT - padB
    const baseY = padT + innerH

    const pts = summary.points
    const maxPointUsed = Math.max(...pts.map((p) => p.used_gb), 0)
    const maxPointEst = Math.max(...pts.map((p) => p.est_used_gb ?? p.used_gb), 0)
    const projGb =
      range === 'month' && summary.projected_month_end_gb
        ? Math.min(summary.quota_gb * 1.12, summary.projected_month_end_gb)
        : 0
    const maxY = Math.max(
      summary.quota_gb,
      summary.threshold_gb,
      maxPointUsed * 1.08,
      maxPointEst * 1.08,
      projGb,
      1,
    )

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

    const coords = pts.map((pt, idx) => {
      const estVal =
        pt.est_used_gb !== null && pt.est_used_gb !== undefined
          ? Math.max(pt.used_gb, pt.est_used_gb)
          : null
      return {
        x: padL + (idx / (pts.length - 1)) * actualW,
        y: yFor(pt.used_gb),
        estY: estVal !== null ? yFor(estVal) : null,
        estGb: estVal,
        gapGb: estVal !== null ? Math.max(0, estVal - pt.used_gb) : 0,
        pt,
      }
    })

    const linePath = smoothPath(coords)
    const areaPath = `${linePath} L ${coords[coords.length - 1].x.toFixed(1)} ${baseY.toFixed(1)} L ${coords[0].x.toFixed(1)} ${baseY.toFixed(1)} Z`

    // 按连续有探针估算数据的区间构造「探针估算曲线」与「官方↔探针滞后差值带」
    const probeSegments: { linePath: string; ribbonPath: string; hasGap: boolean }[] = []
    let segStart = -1
    const flushProbeSeg = (endExclusive: number) => {
      if (segStart < 0 || endExclusive - segStart < 2) {
        segStart = -1
        return
      }
      const slice = coords.slice(segStart, endExclusive)
      const topPts = slice.map((c) => ({ x: c.x, y: c.estY ?? c.y }))
      const botPts = slice.map((c) => ({ x: c.x, y: c.y }))
      const hasGap = slice.some((c) => c.gapGb >= 0.03)
      probeSegments.push({
        linePath: smoothPath(topPts),
        ribbonPath: hasGap ? ribbonPath(topPts, botPts) : '',
        hasGap,
      })
      segStart = -1
    }
    for (let i = 0; i < coords.length; i++) {
      if (coords[i].estY !== null) {
        if (segStart < 0) segStart = i
      } else {
        flushProbeSeg(i)
      }
    }
    flushProbeSeg(coords.length)
    const hasProbeLine = probeSegments.length > 0
    const lastCoord = coords[coords.length - 1]
    const tailGap =
      lastCoord && lastCoord.estY !== null && lastCoord.gapGb >= 0.05
        ? {
            x: lastCoord.x,
            yOfficial: lastCoord.y,
            yEst: lastCoord.estY,
            gapGb: lastCoord.gapGb,
            estGb: lastCoord.estGb ?? lastCoord.pt.used_gb,
          }
        : null

    const thrY = yFor(summary.threshold_gb)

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
      const startGb = last.estGb ?? last.pt.used_gb
      const startY = last.estY ?? last.y
      const endX = padL + innerW
      const endGb = summary.projected_month_end_gb
      const hitsThreshold = endGb >= summary.threshold_gb && summary.threshold_gb > startGb
      if (hitsThreshold) {
        const ratio =
          (summary.threshold_gb - startGb) / Math.max(0.01, endGb - startGb)
        const hitX = last.x + (endX - last.x) * Math.max(0.08, Math.min(1, ratio))
        projection = {
          x1: last.x,
          y1: startY,
          x2: hitX,
          y2: thrY,
          label: summary.eta_ts ? `${monthDayTimeText(summary.eta_ts).slice(0, 5)} 触达` : '预计触达',
          hitsThreshold: true,
        }
      } else {
        projection = {
          x1: last.x,
          y1: startY,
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
    const rawTicksX = tickIndices.map((idx) => ({
      x: coords[idx].x,
      label: range === '24h' ? clockText(pts[idx].ts) : monthDayTimeText(pts[idx].ts).slice(0, 5),
    }))
    const ticksX: { x: number; label: string }[] = []
    for (let i = 0; i < rawTicksX.length; i++) {
      const cur = rawTicksX[i]
      // 中间刻度若与首尾日期重名（例如跨度仅 2 天时前两点都在 12-08），去重避免 X 轴重复印字
      if (
        i === 1 &&
        (cur.label === rawTicksX[0].label || cur.label === rawTicksX[rawTicksX.length - 1].label)
      ) {
        continue
      }
      ticksX.push(cur)
    }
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
      linePath,
      areaPath,
      probeSegments,
      hasProbeLine,
      tailGap,
      thrY,
      projection,
      ticksY,
      ticksX,
    }
  }, [summary, range])

  const activePoint =
    chart && hoverIdx !== null && chart.coords[hoverIdx] ? chart.coords[hoverIdx] : null

  const unbilledGb = liveProbe?.unbilled_tx_gb ?? 0
  const hasUnbilled = unbilledGb >= 0.05

  const breakdown = summary?.breakdown
  const canStackUnbilled = Boolean(
    breakdown &&
      breakdown.mode === 'daily' &&
      (range === 'month' || range === '7d' || range === '30d') &&
      hasUnbilled,
  )
  const bdMax = useMemo(() => {
    if (!breakdown || !breakdown.items.length) return 1
    const lastIdx = breakdown.items.length - 1
    return Math.max(
      ...breakdown.items.map((d, i) => d.delta_gb + (canStackUnbilled && i === lastIdx ? unbilledGb : 0)),
      0.1,
    )
  }, [breakdown, canStackUnbilled, unbilledGb])

  const hoveredBar =
    breakdown && hoverBarIdx !== null && breakdown.items[hoverBarIdx]
      ? breakdown.items[hoverBarIdx]
      : null

  const breakdownLabels = useMemo(
    () =>
      breakdown
        ? selectBreakdownLabelIndices(breakdown.items, range, breakdown.mode)
        : new Set<number>(),
    [breakdown, range],
  )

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
  const officialGb = summary?.current_gb ?? 0
  const effectiveGb =
    summary && hasUnbilled
      ? Math.max(officialGb, liveProbe?.estimated_total_gb ?? officialGb + unbilledGb)
      : officialGb
  const thresholdGb = summary?.threshold_gb ?? 0
  const officialPct = thresholdGb > 0 ? Math.min(100, (officialGb / thresholdGb) * 100) : 0
  const effectivePct = thresholdGb > 0 ? (effectiveGb / thresholdGb) * 100 : 0
  const unbilledBarPct = hasUnbilled
    ? Math.max(1.4, Math.min(100 - officialPct, Math.min(100, effectivePct) - officialPct))
    : 0
  const pacingTone =
    effectivePct >= 100
      ? 'is-danger'
      : effectivePct > (summary?.month_elapsed_pct ?? 0) + 15
        ? 'is-warn'
        : 'is-ok'
  const driftAbs = Math.abs(liveProbe?.drift_pct ?? 0)
  const driftTone =
    liveProbe?.drift_pct === null || liveProbe?.drift_pct === undefined
      ? ''
      : driftAbs > 15
        ? ' is-danger'
        : driftAbs > 5
          ? ' is-warn'
          : ' is-ok'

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
                          className={`th-pacing-fill ${pacingTone}${unbilledBarPct > 0 ? ' has-est' : ''}`}
                          style={{ width: `${officialPct}%` }}
                          title={`官方 CDT 已入账 ${officialGb.toFixed(2)} GB`}
                        />
                        {unbilledBarPct > 0 && (
                          <div
                            className="th-pacing-fill-est"
                            style={{ width: `${unbilledBarPct}%` }}
                            title={`探针在途未入账 +${unbilledGb.toFixed(2)} GB`}
                          />
                        )}
                      </div>
                      <span className="th-pacing-num tnum">
                        <strong className={`th-pacing-total${hasUnbilled ? ' is-est' : ''}`}>
                          {effectiveGb.toFixed(1)}
                        </strong>
                        <span className="th-pacing-denom">
                          {' '}
                          / {summary.threshold_gb.toFixed(0)} GB
                        </span>
                        <span className={`th-pacing-pct ${pacingTone}`}>
                          （{effectivePct.toFixed(0)}%）
                        </span>
                      </span>
                    </div>
                    {liveProbe && (
                      <div className="th-cal-panel tnum">
                        <div className="th-cal-grid">
                          <div className="th-cal-item">
                            <span className="th-cal-k">
                              <i className="th-cal-dot is-official" />
                              官方入账
                            </span>
                            <strong className="th-cal-v">{officialGb.toFixed(2)} GB</strong>
                            <span className="th-cal-sub">
                              占阈值 {officialPct.toFixed(1)}%
                            </span>
                          </div>
                          <div className={`th-cal-item${hasUnbilled ? ' is-accent' : ''}`}>
                            <span className="th-cal-k">
                              <i className="th-cal-dot is-est" />
                              探针未入账
                            </span>
                            <strong className={`th-cal-v${hasUnbilled ? ' is-est' : ''}`}>
                              {hasUnbilled ? `+${unbilledGb.toFixed(2)} GB` : '0.00 GB'}
                            </strong>
                            <span className="th-cal-sub">
                              {hasUnbilled
                                ? `合并约 ${effectiveGb.toFixed(1)} GB · +${((unbilledGb / Math.max(1, thresholdGb)) * 100).toFixed(1)}%`
                                : '已与官方对齐'}
                            </span>
                          </div>
                          <div className="th-cal-item">
                            <span className="th-cal-k">
                              <i className="th-cal-dot is-probe" />
                              探针本月
                            </span>
                            <strong className="th-cal-v">
                              {liveProbe.month_tx_gb.toFixed(2)} GB
                            </strong>
                            <span className={`th-cal-bias${driftTone}`}>
                              偏置{' '}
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
                            </span>
                          </div>
                        </div>
                        <div className="th-cal-foot">
                          <span className="th-cal-tag">
                            {liveProbe.lag_window_hours ?? 24}h 滞后窗 ·{' '}
                            {calibrationKindLabel(liveProbe.calibration_kind)}
                            {liveProbe.calibrated_at
                              ? ` ${clockText(liveProbe.calibrated_at)}`
                              : ''}
                            {liveProbe.pool_shared ? ' · 同池合并' : ''}
                          </span>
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
                          (() => {
                            const ptRunning = Boolean(
                              activePoint.pt.active ?? activePoint.pt.status === 'Running',
                            )
                            return (
                              <span className="tnum">
                                {monthDayTimeText(activePoint.pt.ts)} ·{' '}
                                <span className={`th-hover-state${ptRunning ? ' is-on' : ''}`}>
                                  {ptRunning ? '运行中' : '已停机'}
                                </span>{' '}
                                · 官方 <b>{activePoint.pt.used_gb.toFixed(1)}G</b>
                                {activePoint.estGb !== null ? (
                                  activePoint.gapGb >= 0.05 ? (
                                    <>
                                      {' · 探针 '}
                                      <b className="th-hover-est">
                                        {activePoint.estGb.toFixed(1)}G
                                      </b>
                                      <span className="th-hover-gap">
                                        {' '}
                                        (+{activePoint.gapGb.toFixed(1)})
                                      </span>
                                    </>
                                  ) : (
                                    <span className="th-hover-synced"> · 已同步</span>
                                  )
                                ) : activePoint.pt.delta_gb > 0 ? (
                                  ` (+${activePoint.pt.delta_gb.toFixed(1)})`
                                ) : null}
                              </span>
                            )
                          })()
                        ) : (
                          <span>{RANGE_TITLES[range]}</span>
                        )}
                      </span>
                      <span className="ink-spark-legend">
                        <span className="ink-legend-item">
                          <i className="ink-legend-line" /> 官方 CDT
                        </span>
                        {chart?.hasProbeLine && (
                          <span className="ink-legend-item">
                            <i className="ink-legend-line is-probe" /> 探针估算
                          </span>
                        )}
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
                        onClick={(event) => {
                          const rect = event.currentTarget.getBoundingClientRect()
                          const relX = ((event.clientX - rect.left) / rect.width) * chart.W
                          const ratio = Math.max(0, Math.min(1, (relX - chart.padL) / chart.actualW))
                          const idx = Math.round(ratio * (chart.coords.length - 1))
                          setHoverIdx((cur) => (cur === idx ? null : idx))
                        }}
                      >
                        <defs>
                          <linearGradient id="thAreaGrad" x1="0" y1="0" x2="0" y2="1">
                            <stop offset="0%" stopColor="var(--blue)" stopOpacity="0.22" />
                            <stop offset="100%" stopColor="var(--blue)" stopOpacity="0.02" />
                          </linearGradient>
                          <linearGradient id="thLagGrad" x1="0" y1="0" x2="0" y2="1">
                            <stop offset="0%" stopColor="var(--accent)" stopOpacity="0.30" />
                            <stop offset="100%" stopColor="var(--accent)" stopOpacity="0.09" />
                          </linearGradient>
                        </defs>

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

                        <path d={chart.areaPath} fill="url(#thAreaGrad)" />

                        {/* 探针双轨滞后差值带（橙色夹层高度 = 当前未入账缺口）与探针估算折线 */}
                        {chart.probeSegments.map((seg, idx) => (
                          <g key={idx}>
                            {seg.ribbonPath && (
                              <path d={seg.ribbonPath} fill="url(#thLagGrad)" />
                            )}
                            <path
                              d={seg.linePath}
                              fill="none"
                              stroke="var(--accent)"
                              strokeWidth="2"
                              strokeLinecap="round"
                            />
                          </g>
                        ))}

                        <path
                          d={chart.linePath}
                          fill="none"
                          stroke="var(--blue)"
                          strokeWidth="1.9"
                          strokeLinecap="round"
                        />

                        {/* 当前末尾存在显著滞后差值时，标记官方与探针实时双端点 */}
                        {chart.tailGap && !activePoint && (
                          <g>
                            <line
                              x1={chart.tailGap.x}
                              y1={chart.tailGap.yEst}
                              x2={chart.tailGap.x}
                              y2={chart.tailGap.yOfficial}
                              stroke="var(--accent)"
                              strokeWidth="1.25"
                              strokeDasharray="2 2"
                              opacity="0.85"
                            />
                            <circle
                              cx={chart.tailGap.x}
                              cy={chart.tailGap.yOfficial}
                              r="2.8"
                              fill="var(--blue)"
                              stroke="var(--panel-solid)"
                              strokeWidth="1.4"
                            />
                            <circle
                              cx={chart.tailGap.x}
                              cy={chart.tailGap.yEst}
                              r="3.4"
                              fill="var(--accent)"
                              stroke="var(--panel-solid)"
                              strokeWidth="1.6"
                            />
                            <text
                              x={
                                chart.projection
                                  ? Math.max(chart.padL + 4, chart.tailGap.x - 6)
                                  : Math.min(chart.W - chart.padR - 2, chart.tailGap.x - 6)
                              }
                              y={Math.max(chart.padT + 11, chart.tailGap.yEst - 7)}
                              textAnchor="end"
                              className="th-gap-label"
                            >
                              +{chart.tailGap.gapGb.toFixed(1)}G 未入账
                            </text>
                          </g>
                        )}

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
                              y={
                                chart.projection.y2 - 8 >= 11
                                  ? chart.projection.y2 - 8
                                  : chart.projection.y2 + 14
                              }
                              textAnchor="end"
                              className={`th-proj-label${chart.projection.hitsThreshold ? ' is-warn' : ''}`}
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
                          y={chart.thrY - 7 >= 11 ? chart.thrY - 7 : chart.thrY + 13}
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
                            {activePoint.estY !== null && activePoint.gapGb >= 0.05 && (
                              <line
                                x1={activePoint.x}
                                y1={activePoint.estY}
                                x2={activePoint.x}
                                y2={activePoint.y}
                                stroke="var(--accent)"
                                strokeWidth="1.6"
                                opacity="0.85"
                              />
                            )}
                            <circle
                              cx={activePoint.x}
                              cy={activePoint.y}
                              r="3.8"
                              fill="var(--blue)"
                              stroke="var(--panel-solid)"
                              strokeWidth="2"
                            />
                            {activePoint.estY !== null && (
                              <circle
                                cx={activePoint.x}
                                cy={activePoint.estY}
                                r="3.8"
                                fill="var(--accent)"
                                stroke="var(--panel-solid)"
                                strokeWidth="2"
                              />
                            )}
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
                  {breakdown && breakdown.items.length > 0 && (() => {
                    const count = breakdown.items.length
                    const densityClass =
                      count > 20 ? ' is-dense' : count > 12 ? ' is-compact' : ''
                    const showValues = count <= 12
                    const showAvgLine =
                      breakdown.avg_gb > 0 && breakdown.mode !== 'monthly' && count >= 4
                    const avgRatio = showAvgLine
                      ? Math.max(0.06, Math.min(0.92, breakdown.avg_gb / bdMax))
                      : 0
                    const peakSummary =
                      breakdown.peak && breakdown.peak.delta_gb > 0 && (!showValues || showAvgLine)
                        ? `峰值 ${formatBreakdownLabel(breakdown.peak.label, range, breakdown.mode, count)} +${breakdown.peak.delta_gb.toFixed(1)}G${
                            !showAvgLine && breakdown.avg_gb > 0
                              ? ` · 均值 ${breakdown.avg_gb.toFixed(1)} GB`
                              : ''
                          }`
                        : !showAvgLine && breakdown.avg_gb > 0
                          ? `均值 ${breakdown.avg_gb.toFixed(1)} GB`
                          : 'GB'
                    const hoveringTodayUnbilled =
                      canStackUnbilled && hoverBarIdx === count - 1
                    return (
                      <div className="th-daily-card">
                        <div className="th-chart-head">
                          <span className="th-chart-title">
                            {hoveredBar ? (
                              hoveringTodayUnbilled ? (
                                <span className="tnum">
                                  <b>{hoveredBar.label}</b> · 官方 +{hoveredBar.delta_gb.toFixed(2)}{' '}
                                  + 在途 <b className="th-hover-est">+{unbilledGb.toFixed(2)} GB</b>
                                </span>
                              ) : (
                                <span className="tnum">
                                  <b>{hoveredBar.label}</b> · +{hoveredBar.delta_gb.toFixed(2)} GB
                                </span>
                              )
                            ) : (
                              breakdownTitle
                            )}
                          </span>
                          <span className="hint tnum" style={{ margin: 0 }}>
                            {peakSummary}
                          </span>
                        </div>

                        <div
                          className={`th-bd-stage mode-${breakdown.mode}${densityClass}`}
                          onMouseLeave={() => setHoverBarIdx(null)}
                        >
                          <div className="th-bd-baseline" aria-hidden="true" />
                          {showAvgLine && (
                            <div
                              className="th-bd-avg-line"
                              style={{ ['--avg-ratio' as string]: avgRatio }}
                              aria-hidden="true"
                            >
                              <span className="th-bd-avg-tag tnum">
                                均 {breakdown.avg_gb.toFixed(1)}G
                              </span>
                            </div>
                          )}
                          <div
                            className={`th-bd-grid mode-${breakdown.mode}${densityClass}`}
                            style={{
                              gridTemplateColumns: `repeat(${count}, minmax(0, 1fr))`,
                            }}
                          >
                            {breakdown.items.map((item, idx) => {
                              const isTodayUnbilled = canStackUnbilled && idx === count - 1
                              const officialGbItem = item.delta_gb
                              const unbilledItem = isTodayUnbilled ? unbilledGb : 0
                              const totalItemGb = officialGbItem + unbilledItem
                              const unbilledPct =
                                unbilledItem > 0
                                  ? Math.max(4, Math.min(100, (unbilledItem / bdMax) * 100))
                                  : 0
                              const officialPct =
                                officialGbItem > 0
                                  ? Math.max(
                                      3,
                                      Math.min(100 - unbilledPct, (officialGbItem / bdMax) * 100),
                                    )
                                  : 0
                              const tierClass = item.is_peak
                                ? ' is-peak'
                                : breakdown.avg_gb > 0 && breakdown.mode !== 'monthly'
                                  ? totalItemGb >= breakdown.avg_gb
                                    ? ' is-above-avg'
                                    : totalItemGb > 0
                                      ? ' is-below-avg'
                                      : ''
                                  : ''
                              const showLabel = breakdownLabels.has(idx)
                              const shortLabel = formatBreakdownLabel(
                                item.label,
                                range,
                                breakdown.mode,
                                count,
                              )
                              const titleText = isTodayUnbilled
                                ? `${item.label}：官方 +${officialGbItem.toFixed(2)} GB，在途 +${unbilledItem.toFixed(2)} GB`
                                : `${item.label}：+${officialGbItem.toFixed(2)} GB`
                              return (
                                <div
                                  className={`th-daily-col${tierClass}${hoverBarIdx === idx ? ' is-hover' : ''}`}
                                  key={item.key}
                                  onMouseEnter={() => setHoverBarIdx(idx)}
                                  onClick={() =>
                                    setHoverBarIdx((cur) => (cur === idx ? null : idx))
                                  }
                                  title={titleText}
                                >
                                  {showValues && (
                                    <span className="th-daily-val tnum">
                                      {totalItemGb > 0 ? `+${totalItemGb.toFixed(1)}` : '0'}
                                    </span>
                                  )}
                                  <div className="th-daily-bar-track">
                                    {totalItemGb <= 0 ? (
                                      <div className="th-daily-bar-zero" />
                                    ) : (
                                      <>
                                        {unbilledItem > 0 && (
                                          <div
                                            className="th-daily-bar-unbilled"
                                            style={{ height: `${unbilledPct}%` }}
                                          />
                                        )}
                                        {officialGbItem > 0 && (
                                          <div
                                            className={`th-daily-bar-fill${unbilledItem > 0 ? ' has-cap' : ''}`}
                                            style={{ height: `${officialPct}%` }}
                                          />
                                        )}
                                      </>
                                    )}
                                  </div>
                                  <span
                                    className="th-daily-day tnum"
                                    aria-hidden={!showLabel}
                                  >
                                    {showLabel ? shortLabel : '\u00A0'}
                                  </span>
                                </div>
                              )
                            })}
                          </div>
                        </div>
                      </div>
                    )
                  })()}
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
