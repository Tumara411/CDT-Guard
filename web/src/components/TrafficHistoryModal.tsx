import { useCallback, useEffect, useMemo, useState } from 'react'
import {
  Activity,
  AlertTriangle,
  Clock,
  LoaderCircle,
  MapPin,
  RefreshCw,
  TrendingUp,
} from 'lucide-react'
import { api } from '../api'
import type { Server, ServerSamplesResponse, ServerTrafficSummary } from '../types'
import { regionLabel } from '../regions'
import { clockText, monthDayTimeText } from '../time'
import { Badge, Modal, Segmented, statusLabel, statusTone } from './ui'

type RangeHours = '24' | '168'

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
  onClose,
}: {
  server: Server
  onClose: () => void
}) {
  const [range, setRange] = useState<RangeHours>('168')
  const [loading, setLoading] = useState(true)
  const [error, setError] = useState('')
  const [summary, setSummary] = useState<ServerTrafficSummary | null>(null)
  const [hoverIdx, setHoverIdx] = useState<number | null>(null)

  const fetchHistory = useCallback(
    async (hours: RangeHours) => {
      setLoading(true)
      setError('')
      setHoverIdx(null)
      try {
        const res = await api<ServerSamplesResponse>(
          `/api/v1/servers/${server.id}/samples?hours=${hours}`,
        )
        setSummary(res.summary)
      } catch (err) {
        setError(err instanceof Error ? err.message : '加载历史流量失败')
      } finally {
        setLoading(false)
      }
    },
    [server.id],
  )

  useEffect(() => {
    void fetchHistory(range)
  }, [fetchHistory, range])

  const chart = useMemo(() => {
    if (!summary || summary.points.length < 2) return null
    const W = 600
    const H = 178
    const padL = 42
    const padR = 12
    const padT = 16
    const padB = 26
    const innerW = W - padL - padR
    const innerH = H - padT - padB

    const pts = summary.points
    const maxPointUsed = Math.max(...pts.map((p) => p.used_gb), 0)
    const maxY = Math.max(summary.quota_gb, summary.threshold_gb, maxPointUsed * 1.08, 1)
    const maxDelta = Math.max(...pts.map((p) => p.delta_gb), 0.01)

    const yFor = (gb: number) => padT + innerH * (1 - Math.min(maxY, Math.max(0, gb)) / maxY)
    const coords = pts.map((pt, idx) => ({
      x: padL + (idx / (pts.length - 1)) * innerW,
      y: yFor(pt.used_gb),
      pt,
    }))

    const linePath = smoothPath(coords)
    const baseY = padT + innerH
    const areaPath = `${linePath} L ${coords[coords.length - 1].x.toFixed(1)} ${baseY.toFixed(1)} L ${coords[0].x.toFixed(1)} ${baseY.toFixed(1)} Z`
    const thrY = yFor(summary.threshold_gb)
    const barW = Math.max(3, Math.min(10, innerW / pts.length - 2))

    const bars = coords.map((c) => {
      const h = c.pt.delta_gb > 0 ? Math.max(2, (c.pt.delta_gb / maxDelta) * (innerH * 0.28)) : 0
      return {
        x: c.x - barW / 2,
        y: baseY - h,
        w: barW,
        h,
      }
    })

    const ticksY = [0, maxY * 0.5, maxY].map((val) => ({
      val,
      y: yFor(val),
      label: `${Math.round(val)}G`,
    }))

    const tickIndices = [0, Math.floor((pts.length - 1) / 3), Math.floor(((pts.length - 1) * 2) / 3), pts.length - 1]
    const ticksX = tickIndices.map((idx) => ({
      x: coords[idx].x,
      label: range === '24' ? clockText(pts[idx].ts) : monthDayTimeText(pts[idx].ts).slice(0, 5),
    }))

    return { W, H, padL, padR, padT, padB, innerW, innerH, baseY, coords, linePath, areaPath, thrY, bars, ticksY, ticksX }
  }, [summary, range])

  const activePoint =
    chart && hoverIdx !== null && chart.coords[hoverIdx] ? chart.coords[hoverIdx] : null

  const dailyMax = useMemo(() => {
    if (!summary || !summary.daily.length) return 1
    return Math.max(...summary.daily.map((d) => d.delta_gb), 0.1)
  }, [summary])

  const etaTone =
    summary?.eta_state === 'reached' || summary?.eta_state === 'critical'
      ? 'is-danger'
      : summary?.eta_state === 'warn'
        ? 'is-warn'
        : summary?.eta_state === 'ok'
          ? 'is-ok'
          : ''

  return (
    <Modal
      title={`${server.label} · 历史流量与阈值预测`}
      icon={<TrendingUp size={16} style={{ color: 'var(--accent)' }} />}
      onClose={onClose}
      wide
      footer={
        <>
          <span className="foot-note tnum">
            {summary
              ? `采样库保留最近 7 天明细 · 本窗口共 ${summary.sample_count} 条采样`
              : '采样数据来自后台巡检自动入库，无额外阿里云 API 消耗'}
          </span>
          <span className="spacer" />
          <button type="button" className="btn primary" onClick={onClose}>
            关闭
          </button>
        </>
      }
    >
      {/* 顶部实例元信息 + 24h / 7d 切换 */}
      <div className="th-head-bar">
        <div className="th-meta-pills">
          <Badge tone={statusTone(server.instance_status)} pulse={server.instance_status === 'Running'}>
            {statusLabel(server.instance_status, server.stopped_mode)}
          </Badge>
          <span className="th-meta-chip">
            <MapPin size={11} /> {regionLabel(server.region_id)}
          </span>
          <code className="th-meta-chip">{server.instance_id}</code>
        </div>
        <div style={{ display: 'flex', alignItems: 'center', gap: 8 }}>
          <Segmented
            value={range}
            onChange={(val) => setRange(val as RangeHours)}
            options={[
              { value: '24', label: '近 24 小时' },
              { value: '168', label: '近 7 天' },
            ]}
          />
          <button
            type="button"
            className="btn ghost icon sm"
            title="重新加载"
            disabled={loading}
            onClick={() => void fetchHistory(range)}
          >
            <RefreshCw size={13} className={loading ? 'spin' : ''} />
          </button>
        </div>
      </div>

      {error && (
        <div className="auth-error">
          <AlertTriangle size={14} />
          <span>{error}</span>
        </div>
      )}

      {loading && !summary ? (
        <div className="th-loading">
          <LoaderCircle size={18} className="spin" />
          <span>正在聚合历史流量样本…</span>
        </div>
      ) : summary ? (
        <>
          {/* 4 格编辑风指标概览 */}
          <div className="th-kpis">
            <div className="th-kpi">
              <span className="th-kpi-label">当前已用 / 停机阈值</span>
              <strong className="th-kpi-val tnum">
                {summary.current_gb.toFixed(1)}
                <small> / {summary.threshold_gb.toFixed(0)} GB</small>
              </strong>
              <span className="th-kpi-sub tnum">
                剩余安全额度 {summary.remaining_gb.toFixed(1)} GB（池总额 {summary.quota_gb.toFixed(0)} GB）
              </span>
            </div>

            <div className="th-kpi">
              <span className="th-kpi-label">{range === '24' ? '近 24 小时新增' : '近 7 天新增'}</span>
              <strong className="th-kpi-val tnum">+{summary.delta_gb.toFixed(2)} GB</strong>
              <span className="th-kpi-sub tnum">
                自动兼容月初清零 · 仅计真实新增消耗
              </span>
            </div>

            <div className="th-kpi">
              <span className="th-kpi-label">平均消耗速率</span>
              <strong className="th-kpi-val tnum">
                {summary.burn_rate_gbh.toFixed(2)}
                <small> GB/h</small>
              </strong>
              <span className="th-kpi-sub tnum">
                折合日均 {summary.burn_rate_day.toFixed(1)} GB/天
              </span>
            </div>

            <div className={`th-kpi ${etaTone}`}>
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
                {summary.eta_state === 'reached'
                  ? '已进入超限停机保护'
                  : summary.eta_ts
                    ? `预计 ${monthDayTimeText(summary.eta_ts)} 触达`
                    : summary.eta_state === 'insufficient'
                      ? '至少需要 2 条采样估算趋势'
                      : '按当前速率暂不会触达阈值'}
              </span>
            </div>
          </div>

          {/* 交互式双图层曲线（累计面积线 + 分段增量柱 + 阈值虚线） */}
          <div className="th-chart-card">
            <div className="th-chart-head">
              <span className="th-chart-title">
                <Activity size={12} />
                {activePoint ? (
                  <span className="tnum">
                    {monthDayTimeText(activePoint.pt.ts)} · 累计 <b>{activePoint.pt.used_gb.toFixed(2)} GB</b>
                    {activePoint.pt.delta_gb > 0 && ` · 本段 +${activePoint.pt.delta_gb.toFixed(2)} GB`}
                    {activePoint.pt.status && ` · ${statusLabel(activePoint.pt.status)}`}
                  </span>
                ) : (
                  <span>
                    {range === '24' ? '过去 24 小时累计流量走势' : '过去 7 天累计流量走势'}（悬停查看各时段明细）
                  </span>
                )}
              </span>
              <span className="ink-spark-legend">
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
                  const ratio = Math.max(0, Math.min(1, (relX - chart.padL) / chart.innerW))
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
                    <text
                      x={chart.padL - 6}
                      y={t.y + 3.5}
                      textAnchor="end"
                      className="th-axis-text"
                    >
                      {t.label}
                    </text>
                  </g>
                ))}

                {/* 底部时段增量柱（标示突发消耗时段） */}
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
                      opacity={hoverIdx === idx ? 0.55 : 0.22}
                    />
                  ) : null,
                )}

                {/* 累计流量面积 + 平滑主线 */}
                <path d={chart.areaPath} fill="url(#thAreaGrad)" />
                <path
                  d={chart.linePath}
                  fill="none"
                  stroke="var(--blue)"
                  strokeWidth="2"
                  strokeLinecap="round"
                />

                {/* 停机阈值虚线 */}
                <line
                  x1={chart.padL}
                  y1={chart.thrY}
                  x2={chart.W - chart.padR}
                  y2={chart.thrY}
                  stroke="var(--accent)"
                  strokeWidth="1.4"
                  strokeDasharray="4 4"
                  opacity="0.88"
                />
                <text
                  x={chart.W - chart.padR - 2}
                  y={Math.max(chart.padT + 10, chart.thrY - 5)}
                  textAnchor="end"
                  className="th-thr-label"
                >
                  阈值 {summary.threshold_gb.toFixed(0)} GB
                </text>

                {/* X 轴时间刻度 */}
                {chart.ticksX.map((t, idx) => (
                  <text
                    key={`${t.label}-${idx}`}
                    x={t.x}
                    y={chart.H - 6}
                    textAnchor={idx === 0 ? 'start' : idx === chart.ticksX.length - 1 ? 'end' : 'middle'}
                    className="th-axis-text"
                  >
                    {t.label}
                  </text>
                ))}

                {/* 悬停交互准星 */}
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
                      stroke="var(--card)"
                      strokeWidth="2"
                    />
                  </g>
                )}
              </svg>
            ) : (
              <div className="th-empty">
                <Activity size={18} />
                <span>
                  该实例在所选窗口内样本不足（当前 {summary.sample_count} 条）。后台巡检会自动按每 10 分钟或流量变化记录采样，稍后再来看即可看到完整走势与 ETA 预测。
                </span>
              </div>
            )}
          </div>

          {/* 7 天按日消耗柱状分布（仅 7 天视图且有数据时展示） */}
          {range === '168' && summary.daily.length > 1 && (
            <div className="th-daily-card">
              <div className="th-chart-head">
                <span className="th-chart-title">近 7 日每日新增流量</span>
                <span className="hint tnum" style={{ margin: 0 }}>
                  单位：GB
                </span>
              </div>
              <div className="th-daily-grid">
                {summary.daily.map((day) => {
                  const pct = Math.min(100, Math.round((day.delta_gb / dailyMax) * 100))
                  return (
                    <div className="th-daily-col" key={day.date} title={`${day.date}：新增 +${day.delta_gb.toFixed(2)} GB`}>
                      <span className="th-daily-val tnum">
                        {day.delta_gb > 0 ? `+${day.delta_gb.toFixed(1)}` : '0'}
                      </span>
                      <div className="th-daily-bar-track">
                        <div
                          className="th-daily-bar-fill"
                          style={{ height: `${day.delta_gb > 0 ? Math.max(8, pct) : 2}%` }}
                        />
                      </div>
                      <span className="th-daily-day tnum">{day.label}</span>
                    </div>
                  )
                })}
              </div>
            </div>
          )}
        </>
      ) : null}
    </Modal>
  )
}
