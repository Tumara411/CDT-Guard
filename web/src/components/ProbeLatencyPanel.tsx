import { useMemo, useState } from 'react'
import {
  Activity,
  AlertTriangle,
  ArrowDown,
  ArrowUp,
  Cpu,
  HardDrive,
  LoaderCircle,
  MemoryStick,
  Network,
  Radio,
  Server as ServerIcon,
} from 'lucide-react'
import type { ProbeHistoryResponse, ProbePingStrip, ServerProbe } from '../types'
import {
  formatBytes,
  formatGb,
  formatMs,
  formatRate,
  formatUptime,
  latencyClass,
  lossClass,
} from '../lib/format'
import { clockText, monthDayTimeText } from '../time'
import { Segmented } from './ui'

const PING_WINDOWS: { value: string; label: string }[] = [
  { value: '1', label: '1 小时' },
  { value: '6', label: '6 小时' },
  { value: '24', label: '24 小时' },
]

const MATCH_LABEL: Record<string, string> = {
  manual: '手动绑定',
  ip: 'IP 自动匹配',
  name: '名称自动匹配',
  disabled: '已禁用绑定',
  manual_missing: '绑定节点已离线/移除',
  none: '未匹配',
}

/** 忠实还原 Monitor / Inkpond 三网折线配色：电信钢蓝、联通陶橙、移动暖赭 */
const CARRIER_PALETTE = ['#4a739c', '#c45c3e', '#9d8029', '#4d8b6f', '#7a69a8', '#b56d4e']

function carrierColor(name: string, index: number): string {
  if (name.includes('电信') || name.toUpperCase().includes('CT')) return CARRIER_PALETTE[0]
  if (name.includes('联通') || name.toUpperCase().includes('CU')) return CARRIER_PALETTE[1]
  if (name.includes('移动') || name.toUpperCase().includes('CM')) return CARRIER_PALETTE[2]
  return CARRIER_PALETTE[index % CARRIER_PALETTE.length]
}

/** 计算简单滑动平均（跳过 null 断档，保留真实停机空隙） */
function movingAvg(vals: (number | null)[], radius = 2): (number | null)[] {
  return vals.map((v, i) => {
    if (v === null) return null
    let sum = 0
    let cnt = 0
    for (let k = Math.max(0, i - radius); k <= Math.min(vals.length - 1, i + radius); k++) {
      const cur = vals[k]
      if (cur !== null) {
        sum += cur
        cnt += 1
      }
    }
    return cnt > 0 ? sum / cnt : v
  })
}

/** 将含 null 断档的坐标序列拆成多段 SVG polyline path */
function segmentedPath(coords: ({ x: number; y: number } | null)[]): string {
  let d = ''
  let open = false
  for (const pt of coords) {
    if (!pt) {
      open = false
      continue
    }
    d += open
      ? ` L ${pt.x.toFixed(1)} ${pt.y.toFixed(1)}`
      : ` M ${pt.x.toFixed(1)} ${pt.y.toFixed(1)}`
    open = true
  }
  return d.trim()
}

/** 构造贴靠 baseY 的分段面积填充 path（可用于正向面积或负轴倒置丢包面积） */
function segmentedArea(coords: ({ x: number; y: number } | null)[], baseY: number): string {
  let d = ''
  let seg: { x: number; y: number }[] = []
  const flush = () => {
    if (seg.length === 0) return
    if (seg.length === 1) {
      const p = seg[0]
      d += ` M ${(p.x - 1.5).toFixed(1)} ${baseY.toFixed(1)} L ${(p.x - 1.5).toFixed(1)} ${p.y.toFixed(1)} L ${(p.x + 1.5).toFixed(1)} ${p.y.toFixed(1)} L ${(p.x + 1.5).toFixed(1)} ${baseY.toFixed(1)} Z`
    } else {
      d += ` M ${seg[0].x.toFixed(1)} ${seg[0].y.toFixed(1)}`
      for (let i = 1; i < seg.length; i++) {
        d += ` L ${seg[i].x.toFixed(1)} ${seg[i].y.toFixed(1)}`
      }
      d += ` L ${seg[seg.length - 1].x.toFixed(1)} ${baseY.toFixed(1)} L ${seg[0].x.toFixed(1)} ${baseY.toFixed(1)} Z`
    }
    seg = []
  }
  for (const pt of coords) {
    if (!pt) flush()
    else seg.push(pt)
  }
  flush()
  return d.trim()
}

/** 计算友好的 Y 轴上限与刻度 */
function niceAxis(maxVal: number, steps = 4): { top: number; ticks: number[] } {
  const safe = Math.max(10, maxVal)
  const rawStep = safe / steps
  const mag = Math.pow(10, Math.floor(Math.log10(rawStep)))
  const norm = rawStep / mag
  const step = (norm <= 1 ? 1 : norm <= 2 ? 2 : norm <= 2.5 ? 2.5 : norm <= 5 ? 5 : 10) * mag
  const top = Math.ceil(safe / step) * step
  const ticks: number[] = []
  for (let v = step; v <= top + 1e-6; v += step) {
    ticks.push(Math.round(v))
  }
  return { top, ticks }
}

/** 双列 20 格「延迟 + 丢包」色块条（参考用户 Monitor dual6 布局） */
export function DualPingStrips({
  strips,
  hours,
  compact = false,
}: {
  strips: ProbePingStrip[]
  hours: number
  compact?: boolean
}) {
  const [tip, setTip] = useState<string>('')
  if (!strips.length) return null

  return (
    <div className={`ping-dual-wrap${compact ? ' is-compact' : ''}`}>
      {!compact && (
        <div className="ping-dual-caption">
          <span>
            <Radio size={12} /> 三网延迟与丢包色块（近 {hours} 小时 · 20 格）
          </span>
          <span className="tnum ping-dual-tip">
            {tip || '左列延迟（ms）· 右列丢包（%）· 悬停色块查看时段'}
          </span>
        </div>
      )}
      <div className="ping-dual-list" onMouseLeave={() => setTip('')}>
        {strips.map((line) => (
          <div className="ping-dual-row" key={line.task_id}>
            {/* 左列：线路名 + 实时延迟 + 20 格延迟色块 */}
            <div className="ping-dual-col">
              <div className="ping-dual-head">
                <span className="ping-dual-name" title={line.name}>
                  {line.name}
                </span>
                <span
                  className={`ping-dual-val tnum ${latencyClass(line.latest_ms)}`}
                  title={`常态 ${formatMs(line.typical_ms)} · 均值 ${formatMs(line.avg_ms)} · P95 ${formatMs(line.p95_ms)}`}
                >
                  {formatMs(line.latest_ms)}
                </span>
              </div>
              <div className="ping-slot-bar" role="img" aria-label={`${line.name} 延迟色块`}>
                {line.slots.map((slot, idx) => {
                  const text = `${clockText(slot.ts)} · ${line.name} 延迟 ${slot.tone === 'none' ? '无数据' : formatMs(slot.ms)}${line.typical_ms !== null ? `（常态 ${formatMs(line.typical_ms)}）` : ''}`
                  return (
                    <span
                      key={idx}
                      className={`ping-slot tone-${slot.tone} depth-${slot.depth}`}
                      title={text}
                      onMouseEnter={() => !compact && setTip(text)}
                    />
                  )
                })}
              </div>
            </div>

            {/* 右列：丢包率 + 20 格独立丢包色块 */}
            <div className="ping-dual-col">
              <div className="ping-dual-head is-right">
                <span
                  className={`ping-dual-val tnum ${lossClass(line.loss_pct)}`}
                  title={`${line.name} 最近 ${hours} 小时丢包率 ${line.loss_pct.toFixed(1)}%`}
                >
                  {line.loss_pct.toFixed(1)} %
                </span>
              </div>
              <div className="ping-slot-bar" role="img" aria-label={`${line.name} 丢包色块`}>
                {line.slots.map((slot, idx) => {
                  const lp = slot.loss_pct
                  const ltone =
                    slot.loss_tone ??
                    (lp === null || lp === undefined
                      ? 'none'
                      : lp === 0
                        ? 'ok'
                        : lp < 20
                          ? 'warn'
                          : 'hot')
                  const text = `${clockText(slot.ts)} · ${line.name} ${lp === null || lp === undefined ? '无数据' : `丢包 ${lp.toFixed(1)} %`}`
                  return (
                    <span
                      key={idx}
                      className={`ping-slot is-loss tone-${ltone}`}
                      title={text}
                      onMouseEnter={() => !compact && setTip(text)}
                    />
                  )
                })}
              </div>
            </div>
          </div>
        ))}
      </div>
    </div>
  )
}

/** 镜像双轴「↑ 延迟 (ms) / ↓ 丢包率 (%)」联动 SVG 曲线（忠实还原用户 dual6 定制） */
function MirroredLatencyLossChart({
  strips,
  hours,
  trimPeaks,
}: {
  strips: ProbePingStrip[]
  hours: number
  trimPeaks: boolean
}) {
  const [hidden, setHidden] = useState<Set<string>>(() => new Set())
  const [hoverIdx, setHoverIdx] = useState<number | null>(null)

  const toggleLine = (id: string) => {
    setHidden((prev) => {
      const next = new Set(prev)
      if (next.has(id)) next.delete(id)
      else if (next.size < strips.length - 1) next.add(id)
      else next.clear()
      return next
    })
  }

  const visibleStrips = useMemo(
    () => strips.filter((s) => !hidden.has(s.task_id)),
    [strips, hidden],
  )

  const model = useMemo(() => {
    if (!visibleStrips.length) return null
    const W = 640
    const padL = 48
    const padR = 14
    const padT = 10
    const latH = 114
    const midY = padT + latH
    const lossH = 56
    const botY = midY + lossH
    const H = botY + 22
    const innerW = W - padL - padR

    // 优先使用高分辨率 series，兼容旧快照回退 slots
    const normLines = visibleStrips.map((strip) => {
      const idx = strips.findIndex((s) => s.task_id === strip.task_id)
      const color = carrierColor(strip.name, Math.max(0, idx))
      const pts =
        strip.series && strip.series.length >= 2
          ? strip.series
          : strip.slots.map((sl) => ({
              ts: sl.ts,
              ms: sl.ms,
              loss: sl.loss_pct ?? (sl.tone === 'timeout' ? 100 : sl.tone === 'none' ? null : 0),
            }))
      return { strip, color, pts }
    })

    const maxLen = Math.max(...normLines.map((l) => l.pts.length), 2)
    const refPts = normLines.reduce((best, cur) => (cur.pts.length > best.pts.length ? cur : best), normLines[0]).pts

    let maxMs = 0
    let maxLoss = 0
    for (const line of normLines) {
      for (const p of line.pts) {
        if (typeof p.ms === 'number' && p.ms > maxMs) maxMs = p.ms
        if (typeof p.loss === 'number' && p.loss > maxLoss) maxLoss = p.loss
      }
    }

    const latAxis = niceAxis(Math.max(25, maxMs * 1.12), 4)
    const scaleLat = (v: number) =>
      trimPeaks ? Math.sqrt(Math.max(0, v)) / Math.sqrt(latAxis.top) : Math.max(0, v) / latAxis.top
    const yLat = (ms: number) => midY - Math.min(1, scaleLat(ms)) * latH

    // 负轴丢包刻度（严格对齐 dual6：0 -> 10% / 20% / 50% / 100%）
    const lossTop = maxLoss <= 0 ? 10 : maxLoss <= 20 ? 20 : maxLoss <= 50 ? 50 : 100
    const lossTicks =
      lossTop === 10
        ? [0, 5, 10]
        : lossTop === 20
          ? [0, 10, 20]
          : lossTop === 50
            ? [0, 25, 50]
            : [0, 50, 100]
    const yLoss = (pct: number) => midY + Math.min(1, Math.max(0, pct) / lossTop) * lossH

    const xAt = (i: number, len: number) => padL + (len <= 1 ? 0 : (i / (len - 1)) * innerW)

    const rendered = normLines.map(({ strip, color, pts }) => {
      const rawMs = pts.map((p) => (typeof p.ms === 'number' ? p.ms : null))
      const smoothMs = pts.length >= 12 ? movingAvg(rawMs, 2) : rawMs
      const rawCoords = rawMs.map((v, i) => (v === null ? null : { x: xAt(i, pts.length), y: yLat(v) }))
      const smoothCoords = smoothMs.map((v, i) =>
        v === null ? null : { x: xAt(i, pts.length), y: yLat(v) },
      )
      const lossCoords = pts.map((p, i) =>
        typeof p.loss === 'number' ? { x: xAt(i, pts.length), y: yLoss(p.loss) } : null,
      )
      return {
        strip,
        color,
        pts,
        rawPath: pts.length >= 12 ? segmentedPath(rawCoords) : '',
        smoothPath: segmentedPath(smoothCoords),
        smoothCoords,
        lossLinePath: segmentedPath(lossCoords),
        lossAreaPath: segmentedArea(lossCoords, midY),
        lossCoords,
      }
    })

    const xTickCount = Math.min(6, refPts.length)
    const xTicks = Array.from({ length: xTickCount }, (_, k) => {
      const idx = Math.round((k / Math.max(1, xTickCount - 1)) * (refPts.length - 1))
      const ts = refPts[idx]?.ts ?? 0
      return {
        x: xAt(idx, refPts.length),
        label: hours >= 24 ? monthDayTimeText(ts).slice(6, 11) || clockText(ts) : clockText(ts),
      }
    })

    return {
      W,
      H,
      padL,
      padR,
      padT,
      midY,
      botY,
      innerW,
      maxLen,
      refPts,
      latAxis,
      yLat,
      lossTicks,
      yLoss,
      rendered,
      xTicks,
    }
  }, [visibleStrips, strips, hours, trimPeaks])

  const hoverInfo = useMemo(() => {
    if (!model || hoverIdx === null) return null
    const ratio = model.maxLen <= 1 ? 0 : hoverIdx / (model.maxLen - 1)
    const x = model.padL + ratio * model.innerW
    const refI = Math.min(model.refPts.length - 1, Math.round(ratio * (model.refPts.length - 1)))
    const ts = model.refPts[refI]?.ts ?? 0
    const rows = model.rendered.map((r) => {
      const i = Math.min(r.pts.length - 1, Math.round(ratio * (r.pts.length - 1)))
      const p = r.pts[i]
      return {
        id: r.strip.task_id,
        name: r.strip.name,
        color: r.color,
        ms: p?.ms ?? null,
        loss: p?.loss ?? null,
        latCoord: r.smoothCoords[i] ?? null,
        lossCoord: r.lossCoords[i] ?? null,
      }
    })
    return { x, ts, rows, placeLeft: ratio > 0.62 }
  }, [model, hoverIdx])

  if (!model) return null

  return (
    <div className="ping-mirror-card">
      <div className="ping-mirror-axis-bar" style={{ paddingLeft: 44, paddingRight: 10 }}>
        <span>↑ 延迟 (ms)</span>
        <span>↓ 丢包率 (%)</span>
      </div>

      <div className="ping-mirror-stage">
        <svg
          className="ping-mirror-svg"
          viewBox={`0 0 ${model.W} ${model.H}`}
          onMouseLeave={() => setHoverIdx(null)}
          onMouseMove={(e) => {
            const rect = e.currentTarget.getBoundingClientRect()
            const rx = ((e.clientX - rect.left) / rect.width) * model.W
            const ratio = Math.max(0, Math.min(1, (rx - model.padL) / model.innerW))
            setHoverIdx(Math.round(ratio * (model.maxLen - 1)))
          }}
        >
          {/* 上半区：延迟水平虚线网格 */}
          {model.latAxis.ticks.map((v) => {
            const y = model.yLat(v)
            return (
              <g key={`lat-${v}`}>
                <line
                  x1={model.padL}
                  x2={model.W - model.padR}
                  y1={y}
                  y2={y}
                  stroke="var(--line)"
                  strokeDasharray="3 3"
                  strokeWidth="1"
                />
                <text x={model.padL - 8} y={y + 3.5} textAnchor="end" className="th-axis-text">
                  {v} ms
                </text>
              </g>
            )
          })}

          {/* 下半区：倒置丢包水平网格（0 为加粗实线中轴） */}
          {model.lossTicks.map((v) => {
            const y = model.yLoss(v)
            const isZero = v === 0
            return (
              <g key={`loss-${v}`}>
                <line
                  x1={model.padL}
                  x2={model.W - model.padR}
                  y1={y}
                  y2={y}
                  stroke={isZero ? 'var(--line-strong, var(--muted))' : 'var(--line)'}
                  strokeOpacity={isZero ? 0.85 : 1}
                  strokeDasharray={isZero ? undefined : '3 3'}
                  strokeWidth={isZero ? 1.25 : 1}
                />
                <text
                  x={model.padL - 8}
                  y={y + 3.5}
                  textAnchor="end"
                  className={`th-axis-text${isZero ? ' is-zero' : ''}`}
                >
                  {isZero ? '0' : `${v} %`}
                </text>
              </g>
            )
          })}

          {/* 下半区：倒置丢包面积 + 折线 */}
          {model.rendered.map((r) => (
            <g key={`loss-s-${r.strip.task_id}`}>
              {r.lossAreaPath && <path d={r.lossAreaPath} fill={r.color} fillOpacity="0.18" />}
              {r.lossLinePath && (
                <path
                  d={r.lossLinePath}
                  fill="none"
                  stroke={r.color}
                  strokeWidth="1.35"
                  strokeLinejoin="round"
                />
              )}
            </g>
          ))}

          {/* 上半区：原始淡抖动线 + 平滑主折线 */}
          {model.rendered.map((r) => (
            <g key={`lat-s-${r.strip.task_id}`}>
              {r.rawPath && (
                <path
                  d={r.rawPath}
                  fill="none"
                  stroke={r.color}
                  strokeOpacity="0.26"
                  strokeWidth="0.9"
                />
              )}
              {r.smoothPath && (
                <path
                  d={r.smoothPath}
                  fill="none"
                  stroke={r.color}
                  strokeWidth="1.85"
                  strokeLinecap="round"
                  strokeLinejoin="round"
                />
              )}
            </g>
          ))}

          {/* 底部 X 轴时间刻度 */}
          {model.xTicks.map((t, i) => (
            <text
              key={`${t.label}-${i}`}
              x={t.x}
              y={model.botY + 17}
              textAnchor={i === 0 ? 'start' : i === model.xTicks.length - 1 ? 'end' : 'middle'}
              className="th-axis-text"
            >
              {t.label}
            </text>
          ))}

          {/* 贯通上下两区的联动虚线准星 */}
          {hoverInfo && (
            <g pointerEvents="none">
              <line
                x1={hoverInfo.x}
                x2={hoverInfo.x}
                y1={model.padT}
                y2={model.botY}
                stroke="var(--muted)"
                strokeDasharray="3 3"
                strokeWidth="1"
              />
              {hoverInfo.rows.map((row) => (
                <g key={`dot-${row.id}`}>
                  {row.latCoord && (
                    <circle
                      cx={row.latCoord.x}
                      cy={row.latCoord.y}
                      r="3.2"
                      fill={row.color}
                      stroke="var(--panel-solid)"
                      strokeWidth="1.5"
                    />
                  )}
                  {row.lossCoord && row.loss !== null && row.loss > 0 && (
                    <circle
                      cx={row.lossCoord.x}
                      cy={row.lossCoord.y}
                      r="2.6"
                      fill={row.color}
                      stroke="var(--panel-solid)"
                      strokeWidth="1.2"
                    />
                  )}
                </g>
              ))}
            </g>
          )}
        </svg>

        {/* 三列浮动提示卡（线路名 | 延迟 ms | 丢包 %） */}
        {hoverInfo && (
          <div
            className={`ping-mirror-tip${hoverInfo.placeLeft ? ' is-left' : ''}`}
            style={{
              left: hoverInfo.placeLeft
                ? undefined
                : `${Math.min(72, (hoverInfo.x / model.W) * 100 + 2)}%`,
              right: hoverInfo.placeLeft
                ? `${Math.min(72, ((model.W - hoverInfo.x) / model.W) * 100 + 2)}%`
                : undefined,
            }}
          >
            <div className="ping-mirror-tip-time tnum">{monthDayTimeText(hoverInfo.ts)}</div>
            <div className="ping-mirror-tip-grid">
              {hoverInfo.rows.map((r) => (
                <div className="ping-mirror-tip-row" key={r.id}>
                  <span style={{ color: r.color }}>{r.name}</span>
                  <span className="tnum">{r.ms === null ? '超时' : formatMs(r.ms)}</span>
                  <span className={`tnum ${lossClass(r.loss)}`}>
                    {r.loss === null
                      ? '—'
                      : `${r.loss === 0 ? '0' : Number.isInteger(r.loss) ? r.loss : r.loss.toFixed(1)}%`}
                  </span>
                </div>
              ))}
            </div>
          </div>
        )}
      </div>

      {/* 居中图例胶囊栏：点击可开关单条线路（如：— 电信 丢 16 % | — 联通 丢 0 % | — 移动 丢 0 %） */}
      <div className="ping-legend-bar">
        {strips.map((strip, idx) => {
          const isOff = hidden.has(strip.task_id)
          const color = carrierColor(strip.name, idx)
          const lossTxt =
            strip.loss_pct > 0 && strip.loss_pct < 1
              ? '<1'
              : String(Math.round(strip.loss_pct))
          return (
            <button
              key={strip.task_id}
              type="button"
              className={`ping-legend-pill${isOff ? ' is-off' : ''}`}
              onClick={() => toggleLine(strip.task_id)}
              title="点击显示/隐藏该线路"
            >
              <i style={{ background: color }} />
              <span>{strip.name}</span>
              <em className="tnum">丢 {lossTxt} %</em>
            </button>
          )
        })}
      </div>
    </div>
  )
}

/** 轻量历史资源曲线卡（CPU / 内存 / 实时网速） */
function ResourceMiniChart({
  title,
  peakText,
  points,
  series,
  maxY,
  formatY,
  legend,
}: {
  title: string
  peakText: string
  points: { ts: number }[]
  series: { key: string; values: number[]; color: string; fill?: boolean; dashed?: boolean }[]
  maxY: number
  formatY: (v: number) => string
  legend?: { label: string; color: string; dashed?: boolean }[]
}) {
  const W = 310
  const H = 104
  const padL = 42
  const padR = 8
  const padT = 10
  const padB = 20
  const innerW = W - padL - padR
  const innerH = H - padT - padB
  const baseY = padT + innerH
  const safeMax = Math.max(1e-3, maxY)

  const xAt = (i: number) => padL + (points.length <= 1 ? 0 : (i / (points.length - 1)) * innerW)
  const yAt = (v: number) => baseY - Math.min(1, Math.max(0, v) / safeMax) * innerH
  const ticksY = [0, safeMax * 0.5, safeMax]
  const tickXIdx = points.length >= 3 ? [0, Math.floor(points.length / 2), points.length - 1] : [0]

  return (
    <div className="pr-mini-card">
      <div className="pr-mini-head">
        <span className="pr-mini-title">
          {title}
          <em className="tnum"> · {peakText}</em>
        </span>
        {legend && (
          <span className="pr-mini-legend">
            {legend.map((it) => (
              <span key={it.label}>
                <i
                  style={{
                    borderTopColor: it.color,
                    borderTopStyle: it.dashed ? 'dashed' : 'solid',
                  }}
                />
                {it.label}
              </span>
            ))}
          </span>
        )}
      </div>
      <svg className="pr-mini-svg" viewBox={`0 0 ${W} ${H}`}>
        {ticksY.map((v, i) => {
          const y = yAt(v)
          return (
            <g key={i}>
              <line
                x1={padL}
                x2={W - padR}
                y1={y}
                y2={y}
                stroke="var(--line)"
                strokeDasharray={i === 0 ? undefined : '2.5 2.5'}
                strokeWidth="0.9"
              />
              <text x={padL - 5} y={y + 3} textAnchor="end" className="pr-mini-axis">
                {formatY(v)}
              </text>
            </g>
          )
        })}
        {series.map((s) => {
          const coords = s.values.map((v, i) => ({ x: xAt(i), y: yAt(v) }))
          const line = segmentedPath(coords)
          const area = s.fill ? segmentedArea(coords, baseY) : ''
          return (
            <g key={s.key}>
              {area && <path d={area} fill={s.color} fillOpacity="0.14" />}
              <path
                d={line}
                fill="none"
                stroke={s.color}
                strokeWidth="1.5"
                strokeDasharray={s.dashed ? '3 3' : undefined}
                strokeLinejoin="round"
              />
            </g>
          )
        })}
        {tickXIdx.map((idx, i) => (
          <text
            key={`${idx}-${i}`}
            x={xAt(idx)}
            y={H - 5}
            textAnchor={i === 0 ? 'start' : i === tickXIdx.length - 1 ? 'end' : 'middle'}
            className="pr-mini-axis"
          >
            {points[idx] ? clockText(points[idx].ts) : ''}
          </text>
        ))}
      </svg>
    </div>
  )
}

export default function ProbeLatencyPanel({
  probe,
  history,
  hours,
  loading,
  error,
  onChangeHours,
}: {
  probe: ServerProbe | null | undefined
  history: ProbeHistoryResponse | null
  hours: number
  loading: boolean
  error: string
  onChangeHours: (hours: number) => void
}) {
  const [trimPeaks, setTrimPeaks] = useState(false)
  const live = history?.probe ?? probe ?? null
  const metrics = history?.metrics ?? []
  const pings = history?.pings ?? []

  const peakStats = useMemo(() => {
    let cpu = 0
    let mem = 0
    let rx = 0
    let tx = 0
    for (const m of metrics) {
      if (m.cpu > cpu) cpu = m.cpu
      if (m.mem_pct > mem) mem = m.mem_pct
      if (m.rx_bps > rx) rx = m.rx_bps
      if (m.tx_bps > tx) tx = m.tx_bps
    }
    return { cpu, mem, rx, tx, netTop: Math.max(rx, tx, 1024) * 1.15 }
  }, [metrics])

  const hwParts = useMemo(() => {
    if (!live) return []
    const items: string[] = []
    if (live.os) items.push(live.os)
    if (live.virt || live.arch) items.push([live.virt, live.arch].filter(Boolean).join(' · '))
    if (live.kernel) items.push(`Kernel ${live.kernel}`)
    if (live.cpu_name) items.push(live.cpu_name)
    if (live.agent_version) items.push(`Agent ${live.agent_version}`)
    return items
  }, [live])

  return (
    <div className="pr-panel">
      {/* 工具条：时间窗口（1h / 6h / 24h）+ 削峰 + 绑定状态 */}
      <div className="pr-toolbar">
        <div className="pr-toolbar-left">
          <Segmented
            value={String(hours)}
            onChange={(v) => onChangeHours(Number(v))}
            options={PING_WINDOWS}
          />
          <button
            type="button"
            className={`pr-trim-btn${trimPeaks ? ' on' : ''}`}
            onClick={() => setTrimPeaks((v) => !v)}
            title="开启平方根纵轴缩放，压低偶发毛刺以便观察常态波动"
          >
            <i />
            削峰
          </button>
        </div>
        {live && (
          <div className="pr-node-badge tnum">
            <i className={`pr-dot${live.online ? ' is-on' : ''}`} />
            <span>{live.node_name}</span>
            <span className="pr-match-tag">{MATCH_LABEL[live.match_mode] ?? live.match_mode}</span>
          </div>
        )}
      </div>

      {error && (
        <div className="auth-error">
          <AlertTriangle size={14} />
          <span>{error}</span>
        </div>
      )}

      {/* 1) 实时系统资源 4 格卡（对齐 Monitor 卡片视觉密度） */}
      {live && (
        <>
          <div className="pr-stat-grid">
            <div className="pr-stat-card">
              <div className="pr-stat-top">
                <span>
                  <Cpu size={12} /> CPU{live.cpu_cores > 0 ? ` ${live.cpu_cores} 核` : ''}
                </span>
                <strong className="tnum">{live.online ? `${live.cpu.toFixed(1)} %` : '—'}</strong>
              </div>
              <div className="pr-bar-track">
                <div
                  className={`pr-bar-fill${live.cpu >= 85 ? ' is-hot' : live.cpu >= 65 ? ' is-warn' : ''}`}
                  style={{ width: `${live.online ? Math.min(100, live.cpu) : 0}%` }}
                />
              </div>
              <span className="pr-stat-sub tnum">
                负载 {live.online ? live.load.map((v) => v.toFixed(2)).join(' ') : '—'}
              </span>
            </div>

            <div className="pr-stat-card">
              <div className="pr-stat-top">
                <span>
                  <MemoryStick size={12} /> 内存
                </span>
                <strong className="tnum">{live.online ? `${Math.round(live.mem_pct)} %` : '—'}</strong>
              </div>
              <div className="pr-bar-track">
                <div
                  className={`pr-bar-fill is-blue${live.mem_pct >= 90 ? ' is-hot' : live.mem_pct >= 75 ? ' is-warn' : ''}`}
                  style={{ width: `${live.online ? Math.min(100, live.mem_pct) : 0}%` }}
                />
              </div>
              <span className="pr-stat-sub tnum">
                {live.mem_total > 0
                  ? live.online
                    ? `${formatBytes(live.mem_used)} / ${formatBytes(live.mem_total)}`
                    : formatBytes(live.mem_total)
                  : '—'}
                {live.swap_total > 0 && live.online ? ` · Swap ${Math.round(live.swap_pct)}%` : ''}
              </span>
            </div>

            <div className="pr-stat-card">
              <div className="pr-stat-top">
                <span>
                  <HardDrive size={12} /> 硬盘
                </span>
                <strong className="tnum">{live.online ? `${Math.round(live.disk_pct)} %` : '—'}</strong>
              </div>
              <div className="pr-bar-track">
                <div
                  className={`pr-bar-fill is-sage${live.disk_pct >= 90 ? ' is-hot' : live.disk_pct >= 80 ? ' is-warn' : ''}`}
                  style={{ width: `${live.online ? Math.min(100, live.disk_pct) : 0}%` }}
                />
              </div>
              <span className="pr-stat-sub tnum">
                {live.disk_total > 0
                  ? live.online
                    ? `${formatBytes(live.disk_used)} / ${formatBytes(live.disk_total)}`
                    : formatBytes(live.disk_total)
                  : '—'}
              </span>
            </div>

            <div className="pr-stat-card">
              <div className="pr-stat-top">
                <span>
                  <Network size={12} /> 实时速率
                </span>
                <strong className="tnum">{live.online ? `在线 ${formatUptime(live.uptime)}` : '离线'}</strong>
              </div>
              <div className="pr-rate-line tnum">
                <span className="is-rx">
                  <ArrowDown size={11} /> {live.online ? formatRate(live.net_rx_bps) : '—'}
                </span>
                <span className="is-tx">
                  <ArrowUp size={11} /> {live.online ? formatRate(live.net_tx_bps) : '—'}
                </span>
              </div>
              <span className="pr-stat-sub tnum">
                TCP {live.tcp} · UDP {live.udp} · 进程 {live.procs}
              </span>
            </div>
          </div>

          {/* 硬件与系统规格条 + 探针口径月/日流量 */}
          <div className="pr-spec-bar tnum">
            <span>
              <ServerIcon size={11} /> {hwParts.length > 0 ? hwParts.join(' · ') : 'Monitor 节点'}
            </span>
            <span>
              今日 ↓{formatGb(live.day_rx_gb)} ↑{formatGb(live.day_tx_gb)} · 本月 ↓
              {formatGb(live.month_rx_gb)} ↑{formatGb(live.month_tx_gb)}
            </span>
          </div>
        </>
      )}

      {loading && !history ? (
        <div className="th-loading">
          <LoaderCircle size={18} className="spin" />
          <span>正在从 Monitor Hub 拉取延迟与历史资源曲线…</span>
        </div>
      ) : (
        <>
          {/* 2) 三网延迟 & 丢包双列 20 格色块条 */}
          {pings.length > 0 ? (
            <>
              <DualPingStrips strips={pings} hours={hours} />
              {/* 3) 镜像双轴：↑ 延迟 (ms) / ↓ 丢包率 (%) 联动曲线 */}
              <MirroredLatencyLossChart strips={pings} hours={hours} trimPeaks={trimPeaks} />
            </>
          ) : (
            <div className="th-chart-card">
              <div className="th-empty">
                <Radio size={17} />
                <span>Monitor Hub 尚未为该节点上报 Ping 延迟探测数据（可在 Hub 后台配置电信/联通/移动探测任务）。</span>
              </div>
            </div>
          )}

          {/* 4) 资源历史迷你双栏曲线（网络上下行 + CPU + 内存） */}
          {metrics.length >= 2 && (
            <div className="pr-mini-grid">
              <ResourceMiniChart
                title="网络速率"
                peakText={`峰值 ↓${formatRate(peakStats.rx)} ↑${formatRate(peakStats.tx)}`}
                points={metrics}
                maxY={peakStats.netTop}
                formatY={(v) => (v === 0 ? '0' : formatRate(v).replace(' ', ''))}
                series={[
                  {
                    key: 'rx',
                    values: metrics.map((m) => m.rx_bps),
                    color: '#4a739c',
                    fill: true,
                  },
                  {
                    key: 'tx',
                    values: metrics.map((m) => m.tx_bps),
                    color: '#c45c3e',
                  },
                ]}
                legend={[
                  { label: '下行', color: '#4a739c' },
                  { label: '上行', color: '#c45c3e' },
                ]}
              />
              <ResourceMiniChart
                title="CPU & 内存"
                peakText={`峰值 CPU ${peakStats.cpu.toFixed(1)}% · 内存 ${peakStats.mem.toFixed(0)}%`}
                points={metrics}
                maxY={Math.max(30, Math.ceil(Math.max(peakStats.cpu, peakStats.mem) / 20) * 20)}
                formatY={(v) => `${Math.round(v)}%`}
                series={[
                  {
                    key: 'mem',
                    values: metrics.map((m) => m.mem_pct),
                    color: '#4a739c',
                    fill: true,
                  },
                  {
                    key: 'cpu',
                    values: metrics.map((m) => m.cpu),
                    color: 'var(--ink)',
                  },
                ]}
                legend={[
                  { label: 'CPU', color: 'var(--ink)' },
                  { label: '内存', color: '#4a739c' },
                ]}
              />
            </div>
          )}

          {!live && !error && (
            <div className="th-chart-card">
              <div className="th-empty">
                <Activity size={17} />
                <span>当前实例未匹配到 Monitor 探针节点，可在「实例管理 → 编辑」中手动绑定。</span>
              </div>
            </div>
          )}
        </>
      )}
    </div>
  )
}
