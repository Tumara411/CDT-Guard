import {
  Activity,
  AlertTriangle,
  ArrowDown,
  ArrowUp,
  BarChart3,
  CheckCircle2,
  ChevronDown,
  ChevronUp,
  Cloud,
  CloudOff,
  Gauge,
  HeartPulse,
  Info,
  Loader2,
  MapPin,
  Repeat,
  Scale,
  Server as ServerIcon,
  ShieldAlert,
  TrendingUp,
  UserMinus,
  UserPlus,
  X,
  XCircle,
  Zap,
} from 'lucide-react'
import { Suspense, lazy, memo, useMemo, useState } from 'react'
import type { EventItem, Overview, ProbeSpeedPoint, Server, TrafficTrend } from '../types'
import { formatGb, formatRate, splitRate, useRoll } from '../lib/format'
import { clockText, timeAgo } from '../time'
import { poolOf, regionLabel } from '../regions'
import { ownerIcon, ownerLabel } from '../owners'
import { Badge, Empty, Meter, OwnerIcon, money, statusLabel, statusTone } from './ui'
import KoiPondCanvas, { type SceneMode } from './KoiPondCanvas'
import RegionGlobe from './RegionGlobe'
import { pickDefaultAnalysisServer, type DrawerTab } from '../lib/analysis'

const TrafficHistoryModal = lazy(() => import('./TrafficHistoryModal'))

const RollingRateValue = memo(function RollingRateValue({ bps }: { bps: number }) {
  const rolled = useRoll(bps, 480)
  const fmt = splitRate(rolled)
  return (
    <div className="ink-kpi-value tnum">
      {fmt.num}
      <small>{fmt.unit}</small>
    </div>
  )
})

const EVENT_ICON: Record<string, typeof Info> = {
  shift_done: Zap,
  shift_failover: AlertTriangle,
  manual: Repeat,
  group_new: UserPlus,
  group_dissolve: UserMinus,
  breaker: ShieldAlert,
  limit_stop: ShieldAlert,
  recovery: Activity,
  keepalive: HeartPulse,
  error: AlertTriangle,
  daily_report: Gauge,
  stop: CloudOff,
  start: Cloud,
  balance_switch: Scale,
  balance_done: Scale,
  balance_manual: Scale,
  balance_new: UserPlus,
  balance_recover: Activity,
  balance_limit: ShieldAlert,
  balance_failover: AlertTriangle,
  balance_error: AlertTriangle,
  balance_breaker: ShieldAlert,
  balance_dissolve: UserMinus,
  keepalive_pause: CloudOff,
  keepalive_resume: Cloud,
  keepalive_quiet: Cloud,
  keepalive_rest_error: AlertTriangle,
  warning: AlertTriangle,
  probe_burst: Zap,
  probe_assist_stop: ShieldAlert,
}

type HeroMode = 'speed' | 'cdt'
const HERO_MODE_KEY = 'cdt_hero_mode'

function readHeroMode(): HeroMode {
  try {
    return localStorage.getItem(HERO_MODE_KEY) === 'cdt' ? 'cdt' : 'speed'
  } catch {
    return 'speed'
  }
}

/** 10 分钟实时下行/上行双线尾迹图（忠实还原 Monitor / Inkpond Hero 曲线） */
function SpeedWakeChart({
  points,
  rxBps,
  txBps,
}: {
  points: ProbeSpeedPoint[]
  rxBps: number
  txBps: number
}) {
  const { rxPath, rxArea, txPath, txArea } = useMemo(() => {
    const W = 600
    const H = 56
    const padTop = 7
    const padBottom = 5
    const usableH = H - padTop - padBottom

    const src: ProbeSpeedPoint[] =
      points.length >= 2
        ? points
        : [
            { ts: 0, rx_bps: rxBps, tx_bps: txBps },
            { ts: 1, rx_bps: rxBps, tx_bps: txBps },
          ]

    let peak = 1024
    for (const p of src) {
      if (p.rx_bps > peak) peak = p.rx_bps
      if (p.tx_bps > peak) peak = p.tx_bps
    }
    const maxY = peak * 1.18
    const yFor = (bps: number) => padTop + usableH * (1 - Math.min(1, Math.max(0, bps) / maxY))

    const rxCoords = src.map((p, i) => ({
      x: (i / Math.max(1, src.length - 1)) * W,
      y: yFor(p.rx_bps),
    }))
    const txCoords = src.map((p, i) => ({
      x: (i / Math.max(1, src.length - 1)) * W,
      y: yFor(p.tx_bps),
    }))
    const rLine = smoothPath(rxCoords)
    const tLine = smoothPath(txCoords)
    return {
      rxPath: rLine,
      rxArea: `${rLine} L ${W} ${H} L 0 ${H} Z`,
      txPath: tLine,
      txArea: `${tLine} L ${W} ${H} L 0 ${H} Z`,
    }
  }, [points, rxBps, txBps])

  return (
    <div className="ink-spark-wrap">
      <svg className="ink-spark-svg" viewBox="0 0 600 56" preserveAspectRatio="none" aria-hidden="true">
        <defs>
          <linearGradient id="inkRxFill" x1="0" y1="0" x2="0" y2="1">
            <stop offset="0%" className="ink-stop-rx" stopOpacity="0.2" />
            <stop offset="100%" className="ink-stop-rx" stopOpacity="0.01" />
          </linearGradient>
          <linearGradient id="inkTxFill" x1="0" y1="0" x2="0" y2="1">
            <stop offset="0%" className="ink-stop-tx" stopOpacity="0.14" />
            <stop offset="100%" className="ink-stop-tx" stopOpacity="0.01" />
          </linearGradient>
        </defs>
        <path d={rxArea} fill="url(#inkRxFill)" />
        <path d={txArea} fill="url(#inkTxFill)" />
        <path
          d={txPath}
          fill="none"
          stroke="var(--accent)"
          strokeWidth="1.4"
          strokeDasharray="3.5 3.5"
          opacity="0.88"
        />
        <path
          d={rxPath}
          fill="none"
          stroke="var(--blue)"
          strokeWidth="1.75"
          strokeLinecap="round"
        />
      </svg>
      <div className="ink-spark-meta">
        <span className="tnum">十分钟前</span>
        <span className="ink-spark-legend">
          <span className="ink-legend-item">
            <i className="ink-legend-line" /> 下行
          </span>
          <span className="ink-legend-item">
            <i className="ink-legend-line dashed" /> 上行
          </span>
          <span>现在</span>
        </span>
      </div>
    </div>
  )
}

/** 最近事件默认一眼展示 2 条，可一键展开全部或整块收起 */
const RECENT_EVENT_DEFAULT = 2

function normalizeRegionPrefix(regionId: string): string {
  const raw = (regionId || '').trim()
  if (!raw) return 'cn-hongkong'
  if (raw.startsWith('cn-hongkong')) return 'cn-hongkong'
  return raw
}

/** 生成平滑贝塞尔路径（用于 Inkpond 风格双线面积曲线） */
function smoothPath(points: { x: number; y: number }[]): string {
  if (points.length === 0) return ''
  if (points.length === 1) return `M ${points[0].x} ${points[0].y}`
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

function TrafficSparkline({
  servers,
  trend,
}: {
  servers: Server[]
  trend?: TrafficTrend
}) {
  const hasRealTrend = Boolean(trend && trend.points.length >= 2)
  const { usagePath, areaPath, thresholdPath } = useMemo(() => {
    const W = 600
    const H = 54
    const padTop = 8
    const padBottom = 6
    const usableH = H - padTop - padBottom

    if (trend && trend.points.length >= 2) {
      const pts = trend.points
      const thrPct = Math.min(100, Math.max(10, trend.threshold_pct || 90))
      const usagePts = pts.map((pt, idx) => {
        const x = (idx / (pts.length - 1)) * W
        const pct = Math.min(100, Math.max(0, pt.pct))
        return { x, y: padTop + usableH * (1 - pct / 100) }
      })
      const thrY = padTop + usableH * (1 - thrPct / 100)
      const uPath = smoothPath(usagePts)
      const aPath = `${uPath} L ${W} ${H} L 0 ${H} Z`
      const tPath = `M 0 ${thrY.toFixed(1)} L ${W} ${thrY.toFixed(1)}`
      return { usagePath: uPath, areaPath: aPath, thresholdPath: tPath }
    }

    // 历史采样点不足 2 个时，回退展示各台实例当前用量占比与停机阈值分布
    const samples = servers.map((s) => {
      const base = s.quota_gb > 0 ? s.quota_gb : poolOf(s.region_id).quota
      const usedPct = s.traffic_used === null ? 0 : Math.min(100, Math.max(0, (s.traffic_used / base) * 100))
      const thrPct = Math.min(100, Math.max(10, (s.threshold_gb / base) * 100))
      return { usedPct, thrPct }
    })

    const count = 18
    const usagePts: { x: number; y: number }[] = []
    const thrPts: { x: number; y: number }[] = []

    for (let i = 0; i < count; i++) {
      const x = (i / (count - 1)) * W
      let u = 18 + Math.sin(i * 0.55) * 6 + Math.cos(i * 0.28) * 4
      let t = 88
      if (samples.length === 1) {
        const baseU = samples[0].usedPct
        u = Math.max(4, Math.min(100, baseU + Math.sin(i * 0.52) * Math.min(5, Math.max(2, baseU * 0.08))))
        t = samples[0].thrPct
      } else if (samples.length > 1) {
        const pos = (i / (count - 1)) * (samples.length - 1)
        const lo = Math.floor(pos)
        const hi = Math.min(samples.length - 1, lo + 1)
        const f = pos - lo
        const interpU = samples[lo].usedPct * (1 - f) + samples[hi].usedPct * f
        const interpT = samples[lo].thrPct * (1 - f) + samples[hi].thrPct * f
        u = Math.max(3, Math.min(100, interpU + Math.sin(i * 0.8) * 1.6))
        t = Math.max(10, Math.min(100, interpT))
      }
      usagePts.push({ x, y: padTop + usableH * (1 - u / 100) })
      thrPts.push({ x, y: padTop + usableH * (1 - t / 100) })
    }

    const uPath = smoothPath(usagePts)
    const aPath = `${uPath} L ${W} ${H} L 0 ${H} Z`
    const tPath = smoothPath(thrPts)
    return { usagePath: uPath, areaPath: aPath, thresholdPath: tPath }
  }, [servers, trend])

  const metaLeft =
    hasRealTrend && trend
      ? `近 ${trend.hours} 小时 · +${trend.delta_gb.toFixed(1)} GB`
      : servers.length > 0
        ? `共 ${servers.length} 台 · 待积累采样`
        : '暂无采样'

  return (
    <div className="ink-spark-wrap">
      <svg className="ink-spark-svg" viewBox="0 0 600 54" preserveAspectRatio="none" aria-hidden="true">
        <defs>
          <linearGradient id="inkUsageFill" x1="0" y1="0" x2="0" y2="1">
            <stop offset="0%" stopColor="var(--blue)" stopOpacity="0.24" />
            <stop offset="100%" stopColor="var(--blue)" stopOpacity="0.01" />
          </linearGradient>
        </defs>
        <path d={areaPath} fill="url(#inkUsageFill)" />
        <path
          d={thresholdPath}
          fill="none"
          stroke="var(--accent)"
          strokeWidth="1.5"
          strokeDasharray="4 4"
          opacity="0.82"
        />
        <path
          d={usagePath}
          fill="none"
          stroke="var(--blue)"
          strokeWidth="1.8"
          strokeLinecap="round"
        />
      </svg>
      <div className="ink-spark-meta">
        <span className="tnum">{metaLeft}</span>
        <span className="ink-spark-legend">
          <span className="ink-legend-item">
            <i className="ink-legend-line" /> 已用
          </span>
          <span className="ink-legend-item">
            <i className="ink-legend-line dashed" /> 阈值
            {hasRealTrend && trend ? ` ${trend.threshold_pct.toFixed(0)}%` : ''}
          </span>
        </span>
      </div>
    </div>
  )
}

export default function DashboardView({
  overview,
  scene,
  onNavigate,
  onOpenProbeSettings,
}: {
  overview: Overview
  scene: SceneMode
  onNavigate: (view: 'servers' | 'keepalive' | 'shift' | 'balance' | 'dns' | 'settings') => void
  onOpenProbeSettings?: () => void
}) {
  const [eventsExpanded, setEventsExpanded] = useState(false)
  const [eventsCollapsed, setEventsCollapsed] = useState(false)
  const [selectedRegion, setSelectedRegion] = useState('')
  const [historyState, setHistoryState] = useState<{ server: Server; tab: DrawerTab } | null>(null)
  const [heroMode, setHeroMode] = useState<HeroMode>(() => readHeroMode())

  const probe = overview.probe
  const hasLiveProbe = Boolean(probe?.enabled && probe.connected && probe.matched_count > 0)
  const showSpeedHero = hasLiveProbe && heroMode === 'speed'

  const switchHeroMode = (mode: HeroMode) => {
    setHeroMode(mode)
    try {
      localStorage.setItem(HERO_MODE_KEY, mode)
    } catch {
      /* ignore */
    }
  }

  const openHistory = (srv: Server, tab: DrawerTab = 'cdt') => {
    setHistoryState({ server: srv, tab: tab === 'probe' && srv.probe ? 'probe' : 'cdt' })
  }

  const dutyServerIds = useMemo(() => {
    const ids = new Set<number>()
    for (const g of overview.groups) {
      if (!g.enabled) continue
      if (g.duty_server_id) ids.add(g.duty_server_id)
      for (const m of g.members) {
        if (m.enabled && m.is_duty) ids.add(m.server_id)
      }
    }
    for (const b of overview.balances ?? []) {
      if (!b.enabled) continue
      if (b.duty_server_id) ids.add(b.duty_server_id)
      for (const m of b.members) {
        if (m.enabled && m.is_duty) ids.add(m.server_id)
      }
    }
    return ids
  }, [overview.groups, overview.balances])

  const servers = overview.servers
  const running = servers.filter((s) => s.instance_status === 'Running').length
  const overLimit = servers.filter((s) => s.traffic_used !== null && s.traffic_used >= s.threshold_gb).length
  const stopped = servers.length - running

  const balanceGroups = overview.balances ?? []
  const activeBalances = balanceGroups.filter((group) => group.enabled)
  const activeShifts = overview.groups.filter((group) => group.enabled).length
  const activeKeepalives = overview.keepalives.filter((item) => item.enabled).length

  // 按（阿里云账号 + 流量池）去重汇总 CDT 当月用量与安全阈值，避免同账号同池多机重复叠加
  const telemetry = useMemo(() => {
    const pools = new Map<string, { used: number; quota: number; threshold: number }>()
    let topServer: Server | null = null
    let topPct = -1

    // 账单：按货币汇总本月消费；余额按账号去重（同一 AK 共享余额）
    const costByCurrency = new Map<string, number>()
    const balSeen = new Map<string, { currency: string; amount: number }>()

    for (const s of servers) {
      const pool = poolOf(s.region_id)
      const base = s.quota_gb > 0 ? s.quota_gb : pool.quota
      const used = s.traffic_used ?? 0
      const pct = base > 0 ? (used / base) * 100 : 0
      if (s.traffic_used !== null && pct > topPct) {
        topPct = pct
        topServer = s
      }

      const poolKey = `${s.access_key_masked || `srv-${s.id}`}:${pool.key}`
      const cur = pools.get(poolKey)
      if (!cur) {
        pools.set(poolKey, { used, quota: base, threshold: s.threshold_gb })
      } else {
        cur.used = Math.max(cur.used, used)
        cur.quota = Math.max(cur.quota, base)
        cur.threshold = Math.min(cur.threshold, s.threshold_gb)
      }

      const curCode = s.billing?.currency || 'CNY'
      if (s.billing?.monthly_cost !== null && s.billing?.monthly_cost !== undefined) {
        costByCurrency.set(curCode, (costByCurrency.get(curCode) ?? 0) + s.billing.monthly_cost)
      }
      if (s.billing?.balance !== null && s.billing?.balance !== undefined) {
        const akKey = `${s.access_key_masked || `srv-${s.id}`}:${s.site}`
        if (!balSeen.has(akKey)) {
          balSeen.set(akKey, { currency: curCode, amount: s.billing.balance })
        }
      }
    }

    let totalUsed = 0
    let totalQuota = 0
    let totalThreshold = 0
    pools.forEach((p) => {
      totalUsed += p.used
      totalQuota += p.quota
      totalThreshold += p.threshold
    })

    const balByCurrency = new Map<string, number>()
    balSeen.forEach((b) => {
      balByCurrency.set(b.currency, (balByCurrency.get(b.currency) ?? 0) + b.amount)
    })

    const primaryCost = costByCurrency.has('CNY')
      ? { currency: 'CNY', value: costByCurrency.get('CNY')! }
      : costByCurrency.size > 0
        ? { currency: Array.from(costByCurrency.keys())[0], value: Array.from(costByCurrency.values())[0] }
        : null

    const secondaryCost =
      primaryCost && costByCurrency.size > 1
        ? Array.from(costByCurrency.entries()).find(([c]) => c !== primaryCost.currency) ?? null
        : null

    const primaryBal = balByCurrency.has('CNY')
      ? { currency: 'CNY', value: balByCurrency.get('CNY')! }
      : balByCurrency.size > 0
        ? { currency: Array.from(balByCurrency.keys())[0], value: Array.from(balByCurrency.values())[0] }
        : null

    const secondaryBal =
      primaryBal && balByCurrency.size > 1
        ? Array.from(balByCurrency.entries()).find(([c]) => c !== primaryBal.currency) ?? null
        : null

    return {
      poolCount: pools.size,
      totalUsed,
      totalQuota,
      totalThreshold,
      remainingSafe: Math.max(0, totalThreshold - totalUsed),
      topServer,
      topPct: Math.max(0, topPct),
      primaryCost,
      secondaryCost,
      primaryBal,
      secondaryBal,
      accountCount: balSeen.size,
    }
  }, [servers])

  const filteredServers = useMemo(() => {
    if (!selectedRegion) return servers
    return servers.filter((s) => normalizeRegionPrefix(s.region_id) === selectedRegion)
  }, [servers, selectedRegion])

  const globeRegions = useMemo(
    () =>
      servers.map((s) => ({
        regionId: s.region_id,
        running: s.instance_status === 'Running',
      })),
    [servers],
  )

  const scheduleBrief = useMemo(() => {
    const parts: string[] = []
    if (overview.keepalives.length > 0) parts.push(`保活 ${overview.keepalives.length}`)
    if (overview.groups.length > 0) parts.push(`换班 ${overview.groups.length}`)
    if (balanceGroups.length > 0) parts.push(`均衡 ${balanceGroups.length}`)
    return parts.length > 0 ? parts.join(' · ') : '暂无规则'
  }, [overview.keepalives.length, overview.groups.length, balanceGroups.length])

  const recentEvents = eventsExpanded
    ? overview.events
    : overview.events.slice(0, RECENT_EVENT_DEFAULT)
  const dnsHasError = overview.dns.records.some((item) => item.state === 'error')

  return (
    <>
      {/* Hero 遥测带（状态胶囊与双主指标共用两列垂线网格） */}
      <section className="ink-hero-bleed" aria-label="运行总览">
        <KoiPondCanvas scene={scene} />
        <div className="ink-hero-inner">
          <div className="ink-hero-left ink-hero-text" data-pond-dim="" data-sky-dim="">
            {/* 两列严格垂线对齐：Row1 状态胶囊 / 最高节点 / 指标切换；Row2 双大字主指标 */}
            <div className="ink-hero-head-grid">
              <button
                type="button"
                className="ink-live-pill"
                onClick={() => onNavigate('servers')}
                title="前往实例管理"
              >
                <i className={`ink-live-dot${overLimit > 0 ? ' has-warn' : ''}`} />
                <span className="tnum">
                  <strong>{running}</strong>
                  <span className="ink-live-muted"> / {servers.length} 运行</span>
                </span>
                {overLimit > 0 ? (
                  <span className="ink-live-hot">· {overLimit} 超限</span>
                ) : stopped > 0 ? (
                  <span className="ink-live-muted">· {stopped} 停机</span>
                ) : null}
              </button>

              {showSpeedHero && probe?.top_cpu ? (
                <button
                  type="button"
                  className="ink-top-highlight"
                  title="查看实时探针与延迟"
                  onClick={() => {
                    const target = servers.find((s) => s.id === probe.top_cpu?.server_id)
                    if (target) openHistory(target, 'probe')
                  }}
                >
                  <span>CPU 最高</span>
                  <strong>{probe.top_cpu.label}</strong>
                  <span className="tnum">{probe.top_cpu.cpu.toFixed(1)}%</span>
                </button>
              ) : telemetry.topServer ? (
                <button
                  type="button"
                  className="ink-top-highlight"
                  title="查看流量分析"
                  onClick={() => openHistory(telemetry.topServer!, 'cdt')}
                >
                  <span>流量最高</span>
                  <strong>{telemetry.topServer.label}</strong>
                  <span className="tnum">{telemetry.topPct.toFixed(1)}%</span>
                </button>
              ) : (
                <span className="ink-grid-spacer" />
              )}

              {hasLiveProbe ? (
                <div className="ink-hero-switch" role="group" aria-label="首屏指标切换">
                  <button
                    type="button"
                    className={heroMode === 'speed' ? 'on' : ''}
                    onClick={() => switchHeroMode('speed')}
                  >
                    实时网速
                  </button>
                  <button
                    type="button"
                    className={heroMode === 'cdt' ? 'on' : ''}
                    onClick={() => switchHeroMode('cdt')}
                  >
                    CDT 额度
                  </button>
                </div>
              ) : (
                <span className="ink-grid-spacer" />
              )}

              {showSpeedHero && probe ? (
                <>
                  <div className="ink-kpi-item">
                    <span className="ink-kpi-label">
                      <ArrowDown size={12} className="arrow-rx" /> 实时下行
                    </span>
                    <RollingRateValue bps={probe.total_rx_bps ?? 0} />
                  </div>
                  <div className="ink-kpi-item">
                    <span className="ink-kpi-label">
                      <ArrowUp size={12} className="arrow-tx" /> 实时上行
                    </span>
                    <RollingRateValue bps={probe.total_tx_bps ?? 0} />
                  </div>
                </>
              ) : (
                <>
                  <div className="ink-kpi-item">
                    <span className="ink-kpi-label">
                      <ArrowDown size={12} className="arrow-rx" /> 当月已用
                    </span>
                    <div className="ink-kpi-value tnum">
                      {telemetry.totalUsed.toFixed(1)}
                      <small>GB</small>
                    </div>
                  </div>
                  <div className="ink-kpi-item">
                    <span className="ink-kpi-label">
                      <ArrowUp size={12} className="arrow-tx" /> 剩余安全
                    </span>
                    <div className="ink-kpi-value tnum">
                      {telemetry.remainingSafe.toFixed(1)}
                      <small>GB</small>
                    </div>
                  </div>
                </>
              )}
              <span className="ink-grid-spacer" />
            </div>

            {showSpeedHero && probe ? (
              <>
                <SpeedWakeChart
                  points={probe.speed_points}
                  rxBps={probe.total_rx_bps}
                  txBps={probe.total_tx_bps}
                />

                <dl className="ink-summary">
                  <button
                    type="button"
                    className="ink-summary-cell"
                    onClick={() => {
                      const target = pickDefaultAnalysisServer(servers, servers, (s) =>
                        dutyServerIds.has(s.id),
                      )
                      if (target) openHistory(target, 'cdt')
                    }}
                  >
                    <dt>CDT 已用</dt>
                    <dd className="tnum">{telemetry.totalUsed.toFixed(1)} GB</dd>
                    <span className="ink-summary-sub tnum">
                      余 {telemetry.remainingSafe.toFixed(1)} / {telemetry.totalQuota.toFixed(0)} GB
                    </span>
                  </button>

                  <button
                    type="button"
                    className="ink-summary-cell"
                    onClick={() => onNavigate('servers')}
                  >
                    <dt>今日流量</dt>
                    <dd className="tnum ink-flow-dd">
                      ↓{formatGb(probe.day_rx_gb)} ↑{formatGb(probe.day_tx_gb)}
                    </dd>
                    <span className="ink-summary-sub tnum">
                      累计 ↓{formatGb(probe.total_rx_gb)} ↑{formatGb(probe.total_tx_gb)}
                    </span>
                  </button>

                  <button
                    type="button"
                    className="ink-summary-cell"
                    onClick={() => onNavigate(overview.groups.length > 0 ? 'shift' : 'keepalive')}
                  >
                    <dt>调度</dt>
                    <dd className="tnum">
                      {activeKeepalives + activeShifts + activeBalances.length} 项运行
                    </dd>
                    <span className="ink-summary-sub tnum">{scheduleBrief}</span>
                  </button>

                  <button
                    type="button"
                    className="ink-summary-cell"
                    onClick={() => onNavigate('servers')}
                  >
                    <dt>本月消费</dt>
                    <dd className="tnum">
                      {telemetry.primaryCost
                        ? money(telemetry.primaryCost.value, telemetry.primaryCost.currency)
                        : '—'}
                    </dd>
                    <span className="ink-summary-sub tnum">
                      {telemetry.primaryBal
                        ? `余额 ${money(telemetry.primaryBal.value, telemetry.primaryBal.currency)}`
                        : telemetry.secondaryCost
                          ? money(telemetry.secondaryCost[1], telemetry.secondaryCost[0])
                          : `${telemetry.poolCount} 个流量池`}
                    </span>
                  </button>
                </dl>
              </>
            ) : (
              <>
                <TrafficSparkline servers={servers} trend={overview.traffic_trend} />

                <dl className="ink-summary">
                  <button
                    type="button"
                    className="ink-summary-cell"
                    onClick={() => onNavigate(overview.groups.length > 0 ? 'shift' : 'keepalive')}
                  >
                    <dt>调度</dt>
                    <dd className="tnum">
                      {activeKeepalives + activeShifts + activeBalances.length} 项运行
                    </dd>
                    <span className="ink-summary-sub tnum">{scheduleBrief}</span>
                  </button>

                  <button
                    type="button"
                    className="ink-summary-cell"
                    onClick={() => onNavigate('servers')}
                  >
                    <dt>本月消费</dt>
                    <dd className="tnum">
                      {telemetry.primaryCost
                        ? money(telemetry.primaryCost.value, telemetry.primaryCost.currency)
                        : '—'}
                    </dd>
                    <span className="ink-summary-sub tnum">
                      {telemetry.secondaryCost
                        ? money(telemetry.secondaryCost[1], telemetry.secondaryCost[0])
                        : `${telemetry.poolCount} 池 · ${telemetry.totalQuota.toFixed(0)} GB`}
                    </span>
                  </button>

                  <button
                    type="button"
                    className="ink-summary-cell"
                    onClick={() => onNavigate('servers')}
                  >
                    <dt>账户余额</dt>
                    <dd className="tnum">
                      {telemetry.primaryBal
                        ? money(telemetry.primaryBal.value, telemetry.primaryBal.currency)
                        : '—'}
                    </dd>
                    <span className="ink-summary-sub tnum">
                      {telemetry.secondaryBal
                        ? money(telemetry.secondaryBal[1], telemetry.secondaryBal[0])
                        : telemetry.accountCount > 0
                          ? `${telemetry.accountCount} 个账号`
                          : '需 BSS 权限'}
                    </span>
                  </button>

                  <button
                    type="button"
                    className="ink-summary-cell"
                    onClick={() => onNavigate('dns')}
                  >
                    <dt>解析与通知</dt>
                    <dd className="tnum">
                      {overview.dns.enabled ? `DNS ${overview.dns.records.length}` : 'DNS 关'}
                    </dd>
                    <span className={`ink-summary-sub${dnsHasError ? ' is-warn' : ''}`}>
                      {dnsHasError
                        ? '解析异常'
                        : overview.notifications.channels.length > 0
                          ? overview.notifications.channels.join(' · ')
                          : '未设通知'}
                    </span>
                  </button>
                </dl>
              </>
            )}
          </div>

          {/* 右侧点阵 3D 地域分布地球 + 快捷地域筛选胶囊 */}
          <RegionGlobe
            regions={globeRegions}
            selectedRegion={selectedRegion}
            onSelectRegion={setSelectedRegion}
          />
        </div>
      </section>

      {/* 实例状态列表 */}
      <div className="section dash-section">
        <div className="section-head">
          <h2>实例状态</h2>
          {selectedRegion && (
            <span className="section-desc">
              {regionLabel(selectedRegion)} · {filteredServers.length}
            </span>
          )}
          <div className="section-actions">
            {selectedRegion && (
              <button
                type="button"
                className="btn ghost sm"
                onClick={() => setSelectedRegion('')}
              >
                <X size={12} /> 清除筛选
              </button>
            )}
            {servers.length > 0 && (
              <button
                type="button"
                className="btn sm"
                onClick={() => {
                  const target = pickDefaultAnalysisServer(filteredServers, servers, (s) =>
                    dutyServerIds.has(s.id),
                  )
                  if (!target) return
                  openHistory(target, 'cdt')
                }}
              >
                <BarChart3 size={13} /> 流量分析
              </button>
            )}
            <button type="button" className="btn sm" onClick={() => onNavigate('servers')}>
              管理实例
            </button>
          </div>
        </div>
        {filteredServers.length === 0 ? (
          <div className="card">
            <Empty icon={<ServerIcon size={20} />} title="还没有实例">
              去「实例管理」添加阿里云账号与 ECS 实例后，这里会展示每台的状态与地域分布。
            </Empty>
          </div>
        ) : (
          <div className="card inst-list">
            <table className={`inst-table${hasLiveProbe ? ' has-probe' : ''}`}>
              <colgroup>
                {hasLiveProbe ? (
                  <>
                    <col style={{ width: '10%' }} />
                    <col style={{ width: '13%' }} />
                    <col style={{ width: '10%' }} />
                    <col style={{ width: '13%' }} />
                    <col style={{ width: '15%' }} />
                    <col style={{ width: '15%' }} />
                    <col style={{ width: '10%' }} />
                    <col style={{ width: '14%' }} />
                  </>
                ) : (
                  <>
                    <col style={{ width: '12%' }} />
                    <col style={{ width: '15%' }} />
                    <col style={{ width: '13%' }} />
                    <col style={{ width: '15%' }} />
                    <col style={{ width: '19%' }} />
                    <col style={{ width: '12%' }} />
                    <col style={{ width: '14%' }} />
                  </>
                )}
              </colgroup>
              <thead>
                <tr>
                  <th>状态</th>
                  <th>实例</th>
                  <th>地域</th>
                  <th>IP</th>
                  <th>归属</th>
                  {hasLiveProbe && <th>实时遥测</th>}
                  <th>费用</th>
                  <th>CDT 流量</th>
                </tr>
              </thead>
              <tbody>
                {filteredServers.map((server) => {
                  const isRunning = server.instance_status === 'Running'
                  const owner = server.managed ?? null
                  const dutyOf = overview.groups.find(
                    (group) => group.duty_server_id === server.id,
                  )
                  const dutyBalance = (overview.balances ?? []).find(
                    (group) => group.duty_server_id === server.id,
                  )
                  return (
                    <tr key={server.id} className={isRunning ? 'is-live' : ''}>
                      <td data-label="状态">
                        <Badge tone={statusTone(server.instance_status)} pulse={isRunning}>
                          {statusLabel(server.instance_status)}
                        </Badge>
                      </td>
                      <td data-label="实例">
                        <span
                          className="inst-name"
                          title={
                            server.instance_id
                              ? `${server.label} · ${server.instance_id}`
                              : server.label
                          }
                        >
                          {server.label}
                        </span>
                      </td>
                      <td data-label="地域">
                        <span className="inst-region" title={server.region_id}>
                          <MapPin size={11} />
                          <span className="inst-region-text">{regionLabel(server.region_id)}</span>
                        </span>
                      </td>
                      <td data-label="IP">
                        <span className="inst-ip-text tnum">{server.public_ip || '—'}</span>
                      </td>
                      <td data-label="归属">
                        <div className="inst-owner-line">
                          <span
                            className={`inst-owner${owner ? '' : ' is-idle'}`}
                            title={ownerLabel(owner)}
                          >
                            <OwnerIcon kind={ownerIcon(owner)} size={12} />
                            <span className="inst-owner-text">
                              {owner
                                ? owner.kind === 'keepalive'
                                  ? '单机保活'
                                  : owner.name
                                : '手动'}
                              {owner && !owner.active && <i> · 暂停</i>}
                            </span>
                          </span>
                          {dutyOf && <span className="duty-tag">当班</span>}
                          {dutyBalance && <span className="duty-tag duty-tag-balance">当班</span>}
                        </div>
                      </td>
                      {hasLiveProbe && (
                        <td data-label="实时遥测">
                          {server.probe ? (
                            <button
                              type="button"
                              className="inst-probe-btn tnum"
                              title="点击查看实时资源曲线与三网延迟/丢包"
                              onClick={() => openHistory(server, 'probe')}
                            >
                              {server.probe.online ? (
                                <>
                                  <span className="inst-probe-cpu">
                                    CPU <b>{server.probe.cpu.toFixed(0)}%</b> · 存{' '}
                                    <b>{Math.round(server.probe.mem_pct)}%</b>
                                  </span>
                                  <span className="inst-probe-net">
                                    <em>↓{formatRate(server.probe.net_rx_bps)}</em>
                                    <em>↑{formatRate(server.probe.net_tx_bps)}</em>
                                  </span>
                                </>
                              ) : (
                                <span className="inst-probe-off">探针离线</span>
                              )}
                            </button>
                          ) : (
                            <span className="inst-probe-off">未绑定</span>
                          )}
                        </td>
                      )}
                      <td data-label="费用">
                        <div className="inst-cost">
                          <span title="本月消费">
                            <em>本月</em>
                            {money(server.billing.monthly_cost, server.billing.currency)}
                          </span>
                          <span title="账户余额">
                            <em>余额</em>
                            {money(server.billing.balance, server.billing.currency)}
                          </span>
                        </div>
                      </td>
                      <td data-label="CDT 流量">
                        <button
                          type="button"
                          className="inst-flow inst-flow-btn"
                          title="点击查看本月 CDT 账期走势、90 天历史与预计触达阈值时间（ETA）"
                          onClick={() => openHistory(server, 'cdt')}
                        >
                          <Meter
                            used={server.traffic_used}
                            quota={server.quota_gb}
                            threshold={server.threshold_gb}
                            region={server.region_id}
                            unbilledGb={server.probe?.unbilled_tx_gb ?? 0}
                            compact
                          />
                          <TrendingUp size={11} className="inst-flow-hint" aria-hidden />
                        </button>
                      </td>
                    </tr>
                  )
                })}
              </tbody>
            </table>
          </div>
        )}
      </div>

      {/* 最近事件流（默认露出 2 条，支持一键展开全部 / 折叠收起） */}
      <div className="section dash-section dash-events">
        <div className="section-head">
          <h2>最近事件</h2>
          {overview.events.length > 0 && (
            <div className="section-actions">
              {!eventsCollapsed && overview.events.length > RECENT_EVENT_DEFAULT && (
                <button
                  type="button"
                  className="btn ghost sm"
                  onClick={() => setEventsExpanded((v) => !v)}
                >
                  {eventsExpanded ? (
                    <>
                      <ChevronUp size={12} /> 收起至 2 条
                    </>
                  ) : (
                    <>
                      <ChevronDown size={12} /> 展开全部（{overview.events.length}）
                    </>
                  )}
                </button>
              )}
              <button
                type="button"
                className="btn ghost sm"
                onClick={() => setEventsCollapsed((v) => !v)}
                aria-expanded={!eventsCollapsed}
              >
                {eventsCollapsed ? (
                  <>
                    <ChevronDown size={12} /> 展开（{overview.events.length}）
                  </>
                ) : (
                  <>
                    <ChevronUp size={12} /> 折叠
                  </>
                )}
              </button>
            </div>
          )}
        </div>
        {!eventsCollapsed && (
          <div className="card card-pad dash-events-card">
            {recentEvents.length === 0 ? (
              <div className="empty empty-compact">
                <strong>暂无事件</strong>
              </div>
            ) : (
              <>
                <div className="events is-compact">
                  {recentEvents.map((event) => (
                    <EventRow key={event.id} event={event} />
                  ))}
                </div>
                {eventsExpanded && overview.events.length > 5 && (
                  <button
                    type="button"
                    className="btn ghost events-more"
                    onClick={() => setEventsExpanded(false)}
                  >
                    <ChevronUp size={13} />
                    收起至 {RECENT_EVENT_DEFAULT} 条
                  </button>
                )}
              </>
            )}
          </div>
        )}
      </div>

      {historyState && (
        <Suspense fallback={null}>
          <TrafficHistoryModal
            server={
              servers.find((s) => s.id === historyState.server.id) ?? historyState.server
            }
            servers={servers}
            initialTab={historyState.tab}
            defaultPingHours={probe?.ping_hours ?? 6}
            probeEnabled={Boolean(probe?.enabled)}
            onOpenProbeSettings={onOpenProbeSettings}
            onSelectServer={(next) =>
              setHistoryState((prev) => (prev ? { ...prev, server: next } : null))
            }
            onClose={() => setHistoryState(null)}
          />
        </Suspense>
      )}
    </>
  )
}

function isNotifyStep(text: string) {
  return text.includes('通知') || text.includes('报告')
}

function orderSteps(steps: { ts: number; text: string }[]) {
  if (steps.length < 2) return steps
  const notify: typeof steps = []
  const rest: typeof steps = []
  for (const step of steps) {
    if (isNotifyStep(step.text)) notify.push(step)
    else rest.push(step)
  }
  return notify.length ? [...rest, ...notify] : steps
}

function EventRow({ event }: { event: EventItem }) {
  const [open, setOpen] = useState(false)
  const Icon = EVENT_ICON[event.kind] ?? Info
  const level = event.level === 'error' ? 'error' : event.level === 'warning' ? 'warning' : 'info'
  const running = event.status === 'running'
  const failed = event.status === 'error'
  const steps = orderSteps(event.progress ?? [])
  const hasProgress = steps.length > 0
  const finishedAt = event.finished_at || 0

  return (
    <div className={`event ${open ? 'is-open' : ''}`}>
      <button type="button" className="event-main" onClick={() => setOpen((v) => !v)}>
        <div className={`event-icon ${level} ${running ? 'spinning' : ''}`}>
          {running ? (
            <Loader2 size={13} className="spin" />
          ) : failed ? (
            <XCircle size={13} />
          ) : (
            <Icon size={13} />
          )}
        </div>
        <div className="event-body">
          <div className="event-title-line">
            <strong>{event.title}</strong>
            {running ? (
              <span className="event-status running">
                <Loader2 size={10} className="spin" /> 进行中
              </span>
            ) : failed ? (
              <span className="event-status failed">
                <XCircle size={10} /> 失败
              </span>
            ) : (
              <span className="event-status done">
                <CheckCircle2 size={10} /> 完成
              </span>
            )}
          </div>
          {event.detail && !open && <p>{event.detail}</p>}
        </div>
        <span className="event-time">{timeAgo(event.ts)}</span>
        <ChevronDown size={14} className={`event-chevron ${open ? 'open' : ''}`} />
      </button>

      {open && (
        <div className="event-detail">
          {event.detail && <p className="event-detail-summary">{event.detail}</p>}
          {hasProgress && (
            <ul className="event-progress">
              {steps.map((step, index) => (
                <li key={`${step.ts}-${index}`}>
                  <span className="event-progress-time">{clockText(step.ts)}</span>
                  <span className="event-progress-dot" />
                  <span className="event-progress-text">{step.text}</span>
                </li>
              ))}
            </ul>
          )}
          {running ? (
            <span className="event-finished running-hint">
              <Loader2 size={11} className="spin" /> 后台正在确认实例状态…
            </span>
          ) : finishedAt > 0 ? (
            <span className="event-finished">
              {failed ? <XCircle size={11} /> : <CheckCircle2 size={11} />}
              {failed ? '失败于 ' : '完成于 '}
              {clockText(finishedAt)}
            </span>
          ) : null}
        </div>
      )}
    </div>
  )
}
