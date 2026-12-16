import { useEffect, useLayoutEffect, useMemo, useRef, useState } from 'react'
import { regionLabel } from '../regions'
import { LAND_BITS, LAND_H, LAND_W } from '../lib/land'
import { cruiseLat, type Region, regionsOf, shortestArc, springStep, wrapLon } from '../lib/globe'
import { isResolvedDark } from '../theme'

/** 阿里云地域经纬度映射 [lat, lon] */
const REGION_COORDS: Record<string, [number, number]> = {
  'cn-hangzhou': [30.27, 120.15],
  'cn-shanghai': [31.23, 121.47],
  'cn-beijing': [39.9, 116.4],
  'cn-zhangjiakou': [40.82, 114.88],
  'cn-qingdao': [36.07, 120.38],
  'cn-huhehaote': [40.84, 111.75],
  'cn-wulanchabu': [41.0, 113.11],
  'cn-shenzhen': [22.54, 114.06],
  'cn-heyuan': [23.74, 114.7],
  'cn-guangzhou': [23.13, 113.26],
  'cn-chengdu': [30.57, 104.07],
  'cn-hongkong': [22.32, 114.17],
  'ap-southeast-1': [1.35, 103.82],
  'ap-southeast-2': [-33.87, 151.21],
  'ap-southeast-3': [3.14, 101.69],
  'ap-southeast-5': [-6.21, 106.85],
  'ap-southeast-6': [14.6, 120.98],
  'ap-southeast-7': [13.76, 100.5],
  'ap-southeast-8': [1.49, 103.74],
  'ap-northeast-1': [35.68, 139.69],
  'ap-northeast-2': [37.57, 126.98],
  'ap-south-1': [19.08, 72.88],
  'us-west-1': [37.39, -122.08],
  'us-east-1': [38.9, -77.04],
  'na-south-1': [19.43, -99.13],
  'sa-east-1': [-23.55, -46.63],
  'eu-west-1': [51.51, -0.13],
  'eu-central-1': [50.11, 8.68],
  'me-east-1': [25.2, 55.27],
  'me-central-1': [24.71, 46.68],
}

const RAD = Math.PI / 180
const DEG = 180 / Math.PI
const clamp = (v: number, lo: number, hi: number) => (v < lo ? lo : v > hi ? hi : v)

/** 懒解码 Natural Earth 1:110m 1° 海岸线位图（公有领域数据） */
let landMask: Uint8Array | null = null
function isLand(lat: number, lon: number): number {
  landMask ??= Uint8Array.from(atob(LAND_BITS), (c) => c.charCodeAt(0))
  const i = Math.floor(((((lon + 180) % 360) + 360) % 360) * (LAND_W / 360))
  const j = clamp(Math.floor((90 - lat) * (LAND_H / 180)), 0, LAND_H - 1)
  const k = j * LAND_W + i
  return (landMask[k >> 3] >> (7 - (k & 7))) & 1
}

/** 六角交错点阵间距（度）：高密度清晰海岸线，不拥挤不稀疏 */
const SPACING = 2.3
let cachedDots: Float32Array | null = null
function landDots(): Float32Array {
  if (cachedDots) return cachedDots
  const out: number[] = []
  let row = 0
  for (let lat = -82; lat <= 82; lat += SPACING, row++) {
    const count = Math.max(1, Math.round((360 * Math.cos(lat * RAD)) / SPACING))
    for (let i = 0; i < count; i++) {
      const lon = -180 + ((i + (row % 2) * 0.5) * 360) / count
      if (!isLand(lat, lon)) continue
      out.push(
        Math.cos(lat * RAD) * Math.sin(lon * RAD),
        Math.sin(lat * RAD),
        Math.cos(lat * RAD) * Math.cos(lon * RAD),
      )
    }
  }
  return (cachedDots = new Float32Array(out))
}

/** 左上方主光源方向（符合纸面阅读受光习惯） */
const LIGHT = (() => {
  const v = [-0.45, 0.5, 0.74]
  const n = Math.hypot(...v)
  return v.map((c) => c / n)
})()

const PAD = 14
const CRUISE_SPEED = 11
const REST_MS = 1500
const AIM_OMEGA = 7.5
const COAST_DRAG = 2.4

function phaseOf(code: string): number {
  let h = 0
  for (const c of code) h = (h * 31 + c.charCodeAt(0)) % 997
  return h / 997
}

type GlobeColors = {
  fg: string
  globe: string
  land: string
  marker: string
  offline: string
  dark: boolean
}

function readColors(): GlobeColors {
  const dark = isResolvedDark()
  return dark
    ? {
        fg: '#f2ece5',
        globe: '#141312',
        land: '#d8cfc5',
        marker: '#e8906f',
        offline: '#7d776f',
        dark: true,
      }
    : {
        fg: '#262523',
        globe: '#ece8e1',
        land: '#3b3936',
        marker: '#c8623f',
        offline: '#8f8a83',
        dark: false,
      }
}

export interface RegionCluster {
  regionId: string
  label: string
  count: number
  running: number
  lat: number
  lon: number
}

function normalizeRegion(regionId: string): string {
  const raw = (regionId || '').trim()
  if (!raw) return 'cn-hongkong'
  if (REGION_COORDS[raw]) return raw
  for (const key of Object.keys(REGION_COORDS)) {
    if (raw.startsWith(key)) return key
  }
  return raw
}

/**
 * 墨池 3D 点阵地球（基于 Natural Earth 1:110m 海岸线位图与 Glyphscape 球面渲染）：
 * - 六角点阵 + 左上定向受光 + 边缘渐隐 + 实时脉动光环；
 * - 拖拽惯性滑行、悬停气泡显示地域与在线数、点击节点或下方胶囊自动弹簧转向并联动筛选列表。
 */
export default function RegionGlobe({
  regions,
  selectedRegion,
  onSelectRegion,
}: {
  regions: { regionId: string; running: boolean }[]
  selectedRegion: string
  onSelectRegion: (regionId: string) => void
}) {
  const canvasRef = useRef<HTMLCanvasElement>(null)
  const [tip, setTip] = useState<{ code: string; x: number; y: number; width: number } | null>(null)

  const clusters = useMemo<RegionCluster[]>(() => {
    const map = new Map<string, RegionCluster>()
    for (const item of regions) {
      const id = normalizeRegion(item.regionId)
      const coords = REGION_COORDS[id] ?? [22.32, 114.17]
      const existing = map.get(id)
      if (existing) {
        existing.count += 1
        if (item.running) existing.running += 1
      } else {
        map.set(id, {
          regionId: id,
          label: regionLabel(id),
          count: 1,
          running: item.running ? 1 : 0,
          lat: coords[0],
          lon: coords[1],
        })
      }
    }
    return Array.from(map.values()).sort((a, b) => b.count - a.count)
  }, [regions])

  const liveRef = useRef({ clusters, selectedRegion, onSelectRegion })
  useEffect(() => {
    liveRef.current = { clusters, selectedRegion, onSelectRegion }
  })

  useLayoutEffect(() => {
    const canvas = canvasRef.current
    if (!canvas) return
    const ctx = canvas.getContext('2d')
    if (!ctx) return

    const reduced = window.matchMedia?.('(prefers-reduced-motion: reduce)')
    const points = landDots()

    const initClusters = liveRef.current.clusters
    const initSelected = liveRef.current.selectedRegion
    let fleetRegions: Region[] = initClusters.length ? regionsOf(initClusters) : []
    const view = { lon: 112, lat: 20, size: 0, fleet: '' }
    if (initClusters.length) {
      const pick = initSelected ? initClusters.find((m) => m.regionId === initSelected) : undefined
      const center = pick ? { lon: wrapLon(pick.lon), lat: clamp(pick.lat, -50, 50) } : fleetRegions[0]
      if (center) {
        view.lon = center.lon
        view.lat = center.lat
      }
      view.fleet = initClusters.map((m) => `${m.regionId}${m.count}`).join()
    }

    let goal: { lon: number; lat: number; omega: number } | null = null
    let aimed = initSelected
    let spin = { lon: 0, lat: 0 }
    let coasting = false
    let drag: { x: number; y: number; moved: number; lastAt: number } | null = null
    let hover: string | null = null
    let lastTip = { code: null as string | null, x: 0, y: 0 }
    let pointerInside = false
    let cursor: { x: number; y: number } | null = null
    let restUntil = 0
    let colors = readColors()
    let hits: { code: string; x: number; y: number; reach: number }[] = []
    let raf = 0
    let last = performance.now()
    let inView = true

    const BUCKETS = 16
    const maxDots = points.length / 3
    const bucketBuf = Array.from({ length: BUCKETS }, () => new Float32Array(maxDots * 3))
    const bucketLen = new Int32Array(BUCKETS)
    let cachedGrad: { key: string; halo: CanvasGradient; shade: CanvasGradient } | null = null

    const resize = () => {
      const size = Math.floor(canvas.clientWidth) || 244
      const dpr = Math.min(window.devicePixelRatio || 1, 2)
      const w = Math.round(size * dpr)
      if (view.size === size && canvas.width === w && canvas.height === w) return
      view.size = size
      canvas.width = w
      canvas.height = w
      ctx.setTransform(dpr, 0, 0, dpr, 0, 0)
      cachedGrad = null
      draw(performance.now())
    }

    const project = (lat: number, lon: number) => {
      const p = lat * RAD
      const l = (lon - view.lon) * RAD
      const x = Math.cos(p) * Math.sin(l)
      const y0 = Math.sin(p)
      const z0 = Math.cos(p) * Math.cos(l)
      const s = Math.sin(view.lat * RAD)
      const c = Math.cos(view.lat * RAD)
      return { x, y: y0 * c - z0 * s, z: y0 * s + z0 * c }
    }

    const hitTest = (x: number, y: number) => {
      let best: (typeof hits)[number] | null = null
      for (const h of hits) {
        const d = Math.hypot(h.x - x, h.y - y)
        if (d <= h.reach && (!best || d < Math.hypot(best.x - x, best.y - y))) best = h
      }
      return best
    }

    const setPointed = (code: string | null, x = 0, y = 0) => {
      const moved = code !== null && (Math.abs(x - lastTip.x) > 0.5 || Math.abs(y - lastTip.y) > 0.5)
      if (code === hover && !moved) return
      hover = code
      lastTip = { code, x, y }
      canvas.style.cursor = drag ? 'grabbing' : code ? 'pointer' : 'grab'
      setTip(code ? { code, x, y, width: view.size } : null)
    }

    const drawCounts = (
      list: { count: number; x: number; y: number; bead: number; near: number }[],
      cx: number,
      cy: number,
    ) => {
      if (!list.length) return
      const px = Math.round(10 + Math.min(2, view.size / 200))
      ctx.font = `600 ${px}px ui-monospace, SFMono-Regular, Menlo, Consolas, monospace`
      ctx.textBaseline = 'middle'
      ctx.textAlign = 'left'
      ctx.lineWidth = 3
      type Box = { l: number; t: number; r: number; b: number }
      const taken: Box[] = list.map((m) => ({
        l: m.x - m.bead - 1,
        t: m.y - m.bead - 1,
        r: m.x + m.bead + 1,
        b: m.y + m.bead + 1,
      }))
      const clear = (a: Box) => taken.every((b) => a.r <= b.l || a.l >= b.r || a.b <= b.t || a.t >= b.b)
      for (const m of [...list].sort((a, b) => b.count - a.count)) {
        const text = String(m.count)
        const w = ctx.measureText(text).width
        const h = px
        const gap = m.bead + 3
        const sides = m.x >= cx ? ['right', 'left'] : ['left', 'right']
        const vertical = m.y >= cy ? ['below', 'above'] : ['above', 'below']
        let placed: { box: Box; x: number; y: number } | null = null
        for (const side of [...sides, ...vertical]) {
          const x = side === 'right' ? m.x + gap : side === 'left' ? m.x - gap - w : m.x - w / 2
          const y = side === 'above' ? m.y - gap - h / 2 : side === 'below' ? m.y + gap + h / 2 : m.y
          const box = { l: x - 1, t: y - h / 2, r: x + w + 1, b: y + h / 2 }
          const mx = (box.l + box.r) / 2
          const my = (box.t + box.b) / 2
          const own = Math.hypot(mx - m.x, my - m.y)
          const mine = list.every((o) => o === m || Math.hypot(mx - o.x, my - o.y) > own)
          if (mine && clear(box)) {
            placed = { box, x, y }
            break
          }
        }
        if (!placed) continue
        taken.push(placed.box)
        ctx.globalAlpha = m.near
        ctx.strokeStyle = colors.globe
        ctx.strokeText(text, placed.x, placed.y)
        ctx.fillStyle = colors.fg
        ctx.fillText(text, placed.x, placed.y)
      }
    }

    const draw = (now: number) => {
      const size = view.size
      if (size < 40) return
      const r = size / 2 - PAD
      const cx = size / 2
      const cy = size / 2
      ctx.clearRect(0, 0, size, size)

      const gradKey = `${size}:${colors.dark ? 1 : 0}`
      if (!cachedGrad || cachedGrad.key !== gradKey) {
        const haloColor = colors.dark ? 'rgba(255,247,240,0.04)' : 'rgba(38,37,35,0.06)'
        const halo = ctx.createRadialGradient(cx, cy, r * 0.96, cx, cy, r + PAD)
        halo.addColorStop(0, haloColor)
        halo.addColorStop(1, 'rgba(0,0,0,0)')

        const shadeColor = colors.dark ? 'rgba(0,0,0,0.42)' : 'rgba(38,37,35,0.08)'
        const shade = ctx.createRadialGradient(cx, cy, r * 0.78, cx, cy, r)
        shade.addColorStop(0, 'rgba(0,0,0,0)')
        shade.addColorStop(1, shadeColor)
        cachedGrad = { key: gradKey, halo, shade }
      }
      ctx.fillStyle = cachedGrad.halo
      ctx.fillRect(0, 0, size, size)

      ctx.beginPath()
      ctx.arc(cx, cy, r, 0, Math.PI * 2)
      ctx.fillStyle = colors.globe
      ctx.fill()
      ctx.fillStyle = cachedGrad.shade
      ctx.fill()

      // 分桶批量绘制六角陆地点阵（~2500 个点仅 16 次 fill）
      const cl = Math.cos(view.lon * RAD)
      const sl = Math.sin(view.lon * RAD)
      const st = Math.sin(view.lat * RAD)
      const ct = Math.cos(view.lat * RAD)
      const dot = Math.max(0.9, r * SPACING * RAD * 0.34)
      bucketLen.fill(0)
      const baseAlpha = colors.dark ? 0.22 : 0.2
      const litScale = colors.dark ? 0.6 : 0.55

      for (let i = 0; i < points.length; i += 3) {
        const px = points[i]
        const py = points[i + 1]
        const pz = points[i + 2]
        const x = px * cl - pz * sl
        const z1 = px * sl + pz * cl
        const z = py * st + z1 * ct
        if (z <= 0.02) continue
        const y = py * ct - z1 * st
        const lit = Math.max(0, x * LIGHT[0] + y * LIGHT[1] + z * LIGHT[2])
        const rim = z < 0.35 ? (z / 0.35) ** 1.3 : 1
        const alpha = clamp((baseAlpha + litScale * lit) * rim, 0, 0.999)
        const b = (alpha * BUCKETS) | 0
        const idx = bucketLen[b]
        const buf = bucketBuf[b]
        buf[idx] = cx + x * r
        buf[idx + 1] = cy - y * r
        buf[idx + 2] = dot * (0.45 + 0.55 * z)
        bucketLen[b] = idx + 3
      }

      ctx.fillStyle = colors.land
      for (let b = 0; b < BUCKETS; b++) {
        const len = bucketLen[b]
        if (!len) continue
        const buf = bucketBuf[b]
        ctx.globalAlpha = (b + 0.5) / BUCKETS
        ctx.beginPath()
        for (let k = 0; k < len; k += 3) {
          const px = buf[k]
          const py = buf[k + 1]
          const pr = buf[k + 2]
          ctx.moveTo(px + pr, py)
          ctx.arc(px, py, pr, 0, Math.PI * 2)
        }
        ctx.fill()
      }
      ctx.globalAlpha = 1

      // 球体发丝外圈
      ctx.beginPath()
      ctx.arc(cx, cy, r, 0, Math.PI * 2)
      ctx.strokeStyle = colors.fg
      ctx.globalAlpha = colors.dark ? 0.16 : 0.12
      ctx.lineWidth = 1
      ctx.stroke()

      // 节点标点 + 脉动环 + 防重叠计数
      const { clusters: list, selectedRegion: sel } = liveRef.current
      const rank = (m: RegionCluster) => Number(m.regionId === sel) * 2 + Number(m.regionId === hover)
      hits = []
      const counts: { count: number; x: number; y: number; bead: number; near: number }[] = []

      for (const m of [...list].sort((a, b) => rank(a) - rank(b))) {
        const p = project(m.lat, m.lon)
        if (p.z < 0.08) continue
        const x = cx + p.x * r
        const y = cy - p.y * r
        const active = m.regionId === sel || m.regionId === hover
        const bead = 3.2 + Math.min(2.2, (m.count - 1) * 0.55) + (active ? 1 : 0)
        const near = Math.min(1, p.z * 3.5)
        const color = m.running > 0 ? colors.marker : colors.offline

        if (m.running > 0 && !reduced?.matches) {
          const t = (now / 2800 + phaseOf(m.regionId)) % 1
          ctx.globalAlpha = (1 - t) * (1 - t) * 0.65 * near
          ctx.strokeStyle = color
          ctx.lineWidth = 1.25
          ctx.beginPath()
          ctx.arc(x, y, bead + 1 + t * 14, 0, Math.PI * 2)
          ctx.stroke()
        }
        ctx.globalAlpha = near
        ctx.fillStyle = colors.globe
        ctx.beginPath()
        ctx.arc(x, y, bead + 1.6, 0, Math.PI * 2)
        ctx.fill()
        ctx.fillStyle = color
        ctx.beginPath()
        ctx.arc(x, y, bead, 0, Math.PI * 2)
        ctx.fill()

        if (m.count > 1) counts.push({ count: m.count, x, y, bead, near })
        if (active) {
          ctx.strokeStyle = colors.fg
          ctx.lineWidth = 1.25
          ctx.beginPath()
          ctx.arc(x, y, bead + 4.5, 0, Math.PI * 2)
          ctx.stroke()
        }
        hits.push({ code: m.regionId, x, y, reach: Math.max(13, bead + 6) })
      }
      drawCounts(counts, cx, cy)
      ctx.globalAlpha = 1

      if (cursor && !drag && pointerInside) {
        const h = hitTest(cursor.x, cursor.y)
        setPointed(h?.code ?? null, h?.x, h?.y)
      }
    }

    const tick = (now: number) => {
      if (!inView || !view.size || document.hidden) {
        raf = 0
        return
      }
      raf = requestAnimationFrame(tick)
      const dt = Math.min(0.05, Math.max(0, (now - last) / 1000))
      last = now

      const { clusters: list, selectedRegion: sel } = liveRef.current
      const fleet = list.map((m) => `${m.regionId}${m.count}`).join()
      if (fleet !== view.fleet && list.length) {
        fleetRegions = regionsOf(list)
        const pick = sel ? list.find((m) => m.regionId === sel) : undefined
        const center = pick ? { lon: wrapLon(pick.lon), lat: clamp(pick.lat, -50, 50) } : fleetRegions[0]
        if (!view.fleet) {
          view.lon = center.lon
          view.lat = center.lat
          aimed = sel
          goal = null
          coasting = false
        } else if (!sel && fleetRegions[0]) {
          goal = { lon: fleetRegions[0].lon, lat: fleetRegions[0].lat, omega: AIM_OMEGA }
          coasting = false
        }
        view.fleet = fleet
      }

      if (sel !== aimed) {
        aimed = sel
        const target = sel ? list.find((m) => m.regionId === sel) : undefined
        if (target) {
          goal = { lon: wrapLon(target.lon), lat: clamp(target.lat, -50, 50), omega: AIM_OMEGA }
          coasting = false
        }
      }

      if (drag) {
        goal = null
        coasting = false
      } else if (goal) {
        const nextLon = springStep(view.lon, spin.lon, goal.lon, goal.omega, dt, true)
        const nextLat = springStep(view.lat, spin.lat, goal.lat, goal.omega, dt, false)
        view.lon = nextLon.value
        view.lat = clamp(nextLat.value, -70, 70)
        spin = { lon: nextLon.velocity, lat: nextLat.velocity }
        if (
          Math.abs(shortestArc(view.lon, goal.lon)) < 0.15 &&
          Math.abs(goal.lat - view.lat) < 0.15 &&
          Math.hypot(spin.lon, spin.lat) < 0.35
        ) {
          view.lon = goal.lon
          view.lat = goal.lat
          spin = { lon: 0, lat: 0 }
          goal = null
        }
      } else if (coasting) {
        const decay = Math.exp(-dt * COAST_DRAG)
        const avg = (1 - decay) / (COAST_DRAG * Math.max(dt, 1e-6))
        view.lon = wrapLon(view.lon + spin.lon * dt * avg)
        view.lat = clamp(view.lat + spin.lat * dt * avg, -70, 70)
        spin = { lon: spin.lon * decay, lat: spin.lat * decay }
        if (
          (!sel && !pointerInside && !reduced?.matches && now >= restUntil && spin.lon > 0 && spin.lon <= CRUISE_SPEED && Math.abs(spin.lat) < 4) ||
          Math.hypot(spin.lon, spin.lat) <= 1.5
        ) {
          coasting = false
        }
      } else if (pointerInside || now < restUntil || reduced?.matches || sel !== '') {
        const brake = Math.exp(-dt * 9)
        view.lon = wrapLon(view.lon + spin.lon * dt)
        view.lat = clamp(view.lat + spin.lat * dt, -70, 70)
        spin = {
          lon: Math.abs(spin.lon * brake) < 0.05 ? 0 : spin.lon * brake,
          lat: Math.abs(spin.lat * brake) < 0.05 ? 0 : spin.lat * brake,
        }
      } else {
        spin.lon += (CRUISE_SPEED - spin.lon) * (1 - Math.exp(-dt * 2.4))
        view.lon = wrapLon(view.lon + spin.lon * dt)
        const targetLat = cruiseLat(fleetRegions, view.lon)
        const nextLat = springStep(view.lat, spin.lat, targetLat, 1.5, dt, false)
        view.lat = clamp(nextLat.value, -70, 70)
        spin.lat = nextLat.velocity
      }

      if (colors.dark !== isResolvedDark()) {
        colors = readColors()
        cachedGrad = null
      }
      draw(now)
    }

    const at = (e: PointerEvent) => {
      const box = canvas.getBoundingClientRect()
      return { x: e.clientX - box.left, y: e.clientY - box.top }
    }

    const onDown = (e: PointerEvent) => {
      const p = at(e)
      drag = { ...p, moved: 0, lastAt: performance.now() }
      spin = { lon: 0, lat: 0 }
      goal = null
      coasting = false
      restUntil = Infinity
      if (e.pointerType !== 'touch') cursor = p
      canvas.setPointerCapture(e.pointerId)
      canvas.style.cursor = 'grabbing'
    }

    const onMove = (e: PointerEvent) => {
      const p = at(e)
      if (e.pointerType !== 'touch') cursor = p
      if (!drag) {
        if (e.pointerType !== 'touch') pointerInside = true
        const h = hitTest(p.x, p.y)
        setPointed(h?.code ?? null, h?.x, h?.y)
        return
      }
      const now = performance.now()
      const radius = Math.max(20, view.size / 2 - PAD)
      const dx = p.x - drag.x
      const dy = p.y - drag.y
      const dtMove = Math.max(0.002, (now - drag.lastAt) / 1000)
      const lonScale = 1 / Math.max(0.45, Math.cos(view.lat * RAD))
      const dLon = (-dx / radius) * DEG * lonScale
      const dLat = (dy / radius) * DEG
      view.lon = wrapLon(view.lon + dLon)
      view.lat = clamp(view.lat + dLat, -70, 70)
      if (dtMove < 0.08) {
        const alpha = 1 - Math.exp(-dtMove / 0.03)
        const instLon = clamp(dLon / dtMove, -360, 360)
        const instLat = clamp(dLat / dtMove, -240, 240)
        spin = {
          lon: spin.lon + (instLon - spin.lon) * alpha,
          lat: spin.lat + (instLat - spin.lat) * alpha,
        }
      } else {
        spin = { lon: 0, lat: 0 }
      }
      drag = { ...p, moved: drag.moved + Math.hypot(dx, dy), lastAt: now }
      if (drag.moved > 4) setPointed(null)
    }

    const onUp = (e: PointerEvent) => {
      if (!drag) return
      const p = at(e)
      const age = (performance.now() - drag.lastAt) / 1000
      if (e.type !== 'pointercancel' && drag.moved <= 4) {
        const h = hitTest(p.x, p.y)
        const { selectedRegion: sel, onSelectRegion: pick } = liveRef.current
        if (h) pick(h.code === sel ? '' : h.code)
        else if (sel) pick('')
        spin = { lon: 0, lat: 0 }
        coasting = false
      } else {
        const holdDecay = age > 0.09 ? 0 : Math.exp(-Math.max(0, age - 0.016) / 0.03)
        spin = { lon: spin.lon * holdDecay, lat: spin.lat * holdDecay }
        coasting = Math.hypot(spin.lon, spin.lat) > 1.5
      }
      drag = null
      restUntil = performance.now() + REST_MS
      canvas.style.cursor = hover ? 'pointer' : 'grab'
    }

    const onEnter = (e: PointerEvent) => {
      if (e.pointerType !== 'touch') pointerInside = true
    }
    const onLeave = () => {
      pointerInside = false
      cursor = null
      if (!drag) setPointed(null)
    }

    const syncTheme = () => {
      const next = readColors()
      if (next.dark !== colors.dark) {
        colors = next
        cachedGrad = null
        draw(performance.now())
      }
    }
    const themeObs = new MutationObserver(syncTheme)
    themeObs.observe(document.documentElement, {
      attributes: true,
      attributeFilter: ['data-theme'],
    })
    const darkMq = window.matchMedia?.('(prefers-color-scheme: dark)')
    darkMq?.addEventListener?.('change', syncTheme)

    const sized = new ResizeObserver(resize)
    sized.observe(canvas)
    const seen = new IntersectionObserver(([entry]) => {
      const was = inView
      inView = entry.isIntersecting
      if (inView && !was) {
        syncTheme()
        last = performance.now()
        if (!raf) raf = requestAnimationFrame(tick)
      } else if (!inView && raf) {
        cancelAnimationFrame(raf)
        raf = 0
      }
    })
    seen.observe(canvas)

    const onVisibility = () => {
      if (document.hidden) {
        if (raf) {
          cancelAnimationFrame(raf)
          raf = 0
        }
      } else if (inView && !raf) {
        syncTheme()
        last = performance.now()
        raf = requestAnimationFrame(tick)
      }
    }
    document.addEventListener('visibilitychange', onVisibility)

    canvas.addEventListener('pointerdown', onDown)
    canvas.addEventListener('pointermove', onMove)
    canvas.addEventListener('pointerup', onUp)
    canvas.addEventListener('pointercancel', onUp)
    canvas.addEventListener('pointerenter', onEnter)
    canvas.addEventListener('pointerleave', onLeave)
    resize()
    if (!document.hidden) raf = requestAnimationFrame(tick)

    return () => {
      cancelAnimationFrame(raf)
      document.removeEventListener('visibilitychange', onVisibility)
      themeObs.disconnect()
      darkMq?.removeEventListener?.('change', syncTheme)
      sized.disconnect()
      seen.disconnect()
      canvas.removeEventListener('pointerdown', onDown)
      canvas.removeEventListener('pointermove', onMove)
      canvas.removeEventListener('pointerup', onUp)
      canvas.removeEventListener('pointercancel', onUp)
      canvas.removeEventListener('pointerenter', onEnter)
      canvas.removeEventListener('pointerleave', onLeave)
    }
  }, [])

  const pointed = tip && clusters.find((m) => m.regionId === tip.code)

  return (
    <div className="ink-globe-wrap" data-pond-ignore="" data-sky-ignore="">
      <div className="ink-globe-stage">
        <canvas
          ref={canvasRef}
          className="ink-globe-canvas"
          role="img"
          aria-label={`节点分布：${clusters.map((m) => `${m.label} ${m.count} 台`).join('，') || '暂无节点'}`}
          title="拖拽旋转地球，点击节点筛选地域"
        />
        {pointed && tip && (
          <div
            className="ink-globe-tip"
            style={{
              left: clamp(tip.x, 56, Math.max(56, tip.width - 56)),
              top: tip.y,
            }}
          >
            <strong>{pointed.label}</strong>
            <span className="tnum">
              {pointed.count} 台{pointed.running < pointed.count ? ` · ${pointed.running} 运行` : ''}
            </span>
          </div>
        )}
      </div>

      {clusters.length > 0 && (
        <div className="ink-region-pills" role="group" aria-label="按地域筛选实例">
          <button
            type="button"
            className={`ink-pill${selectedRegion === '' ? ' is-active' : ''}`}
            onClick={() => onSelectRegion('')}
          >
            <span>全部地域</span>
            <em className="tnum">{regions.length}</em>
          </button>
          {clusters.map((c) => (
            <button
              key={c.regionId}
              type="button"
              className={`ink-pill${selectedRegion === c.regionId ? ' is-active' : ''}`}
              onClick={() => onSelectRegion(selectedRegion === c.regionId ? '' : c.regionId)}
              title={`${c.label}（${c.running}/${c.count} 运行中）`}
            >
              <i className={`ink-pill-dot${c.running > 0 ? ' is-live' : ''}`} />
              <span>{c.label}</span>
              <em className="tnum">{c.count}</em>
            </button>
          ))}
        </div>
      )}
    </div>
  )
}
