import { useEffect, useMemo, useRef } from 'react'
import { regionLabel } from '../regions'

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

/** 轻量级全球陆地轮廓多边形（[lon, lat] 环），用于生成点阵世界地图 */
const LAND_POLYGONS: [number, number][][] = [
  // 北美
  [
    [-168, 66], [-152, 71], [-130, 70], [-110, 68], [-94, 62], [-82, 62],
    [-64, 58], [-55, 50], [-65, 44], [-75, 36], [-81, 25], [-84, 30],
    [-97, 26], [-96, 19], [-88, 21], [-83, 10], [-78, 8], [-86, 12],
    [-105, 20], [-112, 29], [-118, 34], [-124, 42], [-125, 50], [-138, 59],
    [-154, 58], [-164, 56], [-168, 66],
  ],
  // 格陵兰
  [
    [-52, 60], [-42, 61], [-32, 68], [-20, 76], [-28, 82], [-50, 82],
    [-68, 76], [-56, 68], [-52, 60],
  ],
  // 南美
  [
    [-78, 9], [-70, 11], [-60, 8], [-50, 1], [-35, -6], [-38, -14],
    [-42, -23], [-52, -33], [-64, -42], [-68, -54], [-74, -50], [-72, -36],
    [-71, -18], [-81, -5], [-78, 9],
  ],
  // 欧亚大陆主体
  [
    [-9, 37], [-9, 43], [-2, 44], [-4, 48], [4, 52], [9, 55], [5, 61],
    [16, 69], [30, 71], [44, 68], [60, 70], [76, 73], [105, 77], [134, 72],
    [162, 70], [178, 66], [164, 59], [156, 51], [142, 54], [136, 44],
    [129, 36], [126, 39], [122, 40], [120, 35], [122, 30], [119, 24],
    [114, 22], [108, 20], [109, 12], [103, 10], [100, 13], [104, 1],
    [100, 5], [97, 16], [90, 22], [84, 18], [78, 8], [72, 20], [67, 25],
    [56, 26], [59, 22], [52, 16], [44, 13], [39, 22], [35, 30], [36, 36],
    [27, 37], [24, 41], [15, 40], [12, 45], [5, 43], [-1, 38], [-9, 37],
  ],
  // 英国/爱尔兰
  [
    [-6, 50], [2, 51], [1, 55], [-3, 58], [-7, 57], [-6, 50],
  ],
  // 日本
  [
    [130, 31], [136, 34], [141, 36], [142, 41], [145, 44], [140, 44],
    [139, 39], [133, 35], [130, 31],
  ],
  // 台湾/菲律宾/印尼群岛块
  [
    [120, 22], [122, 25], [122, 22], [120, 22],
  ],
  [
    [120, 14], [123, 18], [126, 12], [124, 7], [120, 10], [120, 14],
  ],
  [
    [96, 5], [105, -2], [116, -8], [128, -7], [120, -4], [115, 4], [109, 2], [96, 5],
  ],
  // 非洲
  [
    [-17, 15], [-13, 28], [-6, 36], [10, 37], [24, 32], [33, 31],
    [40, 20], [43, 12], [51, 11], [41, -2], [40, -16], [34, -26],
    [26, -34], [18, -34], [14, -22], [12, -6], [8, 4], [-5, 5],
    [-16, 11], [-17, 15],
  ],
  // 马达加斯加
  [
    [44, -25], [47, -25], [50, -13], [47, -14], [44, -25],
  ],
  // 澳大利亚
  [
    [114, -22], [122, -17], [131, -12], [136, -15], [142, -11], [146, -19],
    [153, -27], [150, -37], [140, -38], [132, -32], [122, -34], [115, -34],
    [113, -26], [114, -22],
  ],
  // 新西兰
  [
    [167, -46], [174, -41], [178, -36], [173, -35], [167, -46],
  ],
]

function pointInPoly(lon: number, lat: number, poly: [number, number][]): boolean {
  let inside = false
  for (let i = 0, j = poly.length - 1; i < poly.length; j = i++) {
    const xi = poly[i][0]
    const yi = poly[i][1]
    const xj = poly[j][0]
    const yj = poly[j][1]
    const intersect = yi > lat !== yj > lat && lon < ((xj - xi) * (lat - yi)) / (yj - yi + 1e-9) + xi
    if (intersect) inside = !inside
  }
  return inside
}

function isLand(lon: number, lat: number): boolean {
  for (const poly of LAND_POLYGONS) {
    if (pointInPoly(lon, lat, poly)) return true
  }
  return false
}

/** 预生成球面陆地点阵（~1100 个点，渲染极轻） */
const LAND_DOTS: { x: number; y: number; z: number }[] = (() => {
  const dots: { x: number; y: number; z: number }[] = []
  for (let lat = -72; lat <= 80; lat += 4.5) {
    const radLat = (lat * Math.PI) / 180
    const cosLat = Math.cos(radLat)
    const stepLon = Math.max(4.5, 4.8 / Math.max(0.24, cosLat))
    for (let lon = -180; lon < 180; lon += stepLon) {
      if (!isLand(lon, lat)) continue
      const radLon = (lon * Math.PI) / 180
      dots.push({
        x: cosLat * Math.sin(radLon),
        y: Math.sin(radLat),
        z: cosLat * Math.cos(radLon),
      })
    }
  }
  return dots
})()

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
  // 兼容带可用区后缀的地域代码（例如 cn-hongkong-b -> cn-hongkong）
  for (const key of Object.keys(REGION_COORDS)) {
    if (raw.startsWith(key)) return key
  }
  return raw
}

/**
 * 墨池点阵地球（Inkpond Dot-Matrix Globe）：
 * 展示所有阿里云 ECS 实例的全球地域分布，高亮陶土橙节点标记与台数，
 * 下方地域胶囊点击即可直接联动筛选实例状态表。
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
  const rotRef = useRef({ lon: 110, lat: 20, dragging: false, lastX: 0, lastY: 0, velocity: 0 })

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

  // 选中某个地域时，地球平滑转向该地域
  const targetLonRef = useRef<number | null>(null)
  useEffect(() => {
    if (!selectedRegion) {
      targetLonRef.current = null
      return
    }
    const found = clusters.find((c) => c.regionId === selectedRegion)
    if (found) targetLonRef.current = found.lon
  }, [selectedRegion, clusters])

  useEffect(() => {
    const canvas = canvasRef.current
    if (!canvas) return
    const ctx = canvas.getContext('2d')
    if (!ctx) return

    const reduced = window.matchMedia?.('(prefers-reduced-motion: reduce)').matches ?? false
    const SIZE = 236
    const dpr = Math.min(window.devicePixelRatio || 1, 2)
    canvas.width = SIZE * dpr
    canvas.height = SIZE * dpr
    ctx.setTransform(dpr, 0, 0, dpr, 0, 0)

    const cx = SIZE / 2
    const cy = SIZE / 2
    const R = SIZE * 0.445

    const draw = () => {
      const dark = document.documentElement.dataset.theme === 'dark'
      const globeBg = dark ? '#24221f' : '#ece8e1'
      const globeRim = dark ? 'rgba(255, 247, 240, 0.12)' : 'rgba(38, 37, 35, 0.14)'
      const landRgb = dark ? '230, 222, 212' : '59, 57, 54'
      const markerColor = dark ? '#e8906f' : '#c8623f'
      const markerMuted = dark ? '#8d8780' : '#8f8a83'
      const badgeText = dark ? '#f2ece5' : '#262523'
      const haloStroke = dark ? 'rgba(232, 144, 111, 0.34)' : 'rgba(200, 98, 63, 0.32)'

      ctx.clearRect(0, 0, SIZE, SIZE)

      // 球体底色 + 细腻经纬氛围
      const grad = ctx.createRadialGradient(cx - R * 0.25, cy - R * 0.28, R * 0.1, cx, cy, R)
      if (dark) {
        grad.addColorStop(0, '#2c2926')
        grad.addColorStop(1, '#1f1d1b')
      } else {
        grad.addColorStop(0, '#f3efe9')
        grad.addColorStop(1, globeBg)
      }
      ctx.beginPath()
      ctx.arc(cx, cy, R, 0, Math.PI * 2)
      ctx.fillStyle = grad
      ctx.fill()
      ctx.strokeStyle = globeRim
      ctx.lineWidth = 1
      ctx.stroke()

      const radLon = (rotRef.current.lon * Math.PI) / 180
      const radLat = (rotRef.current.lat * Math.PI) / 180
      const cosLon = Math.cos(radLon)
      const sinLon = Math.sin(radLon)
      const cosLat = Math.cos(radLat)
      const sinLat = Math.sin(radLat)

      // 投影陆地点阵
      for (const dot of LAND_DOTS) {
        const x1 = dot.x * cosLon - dot.z * sinLon
        const z1 = dot.x * sinLon + dot.z * cosLon
        const y2 = dot.y * cosLat - z1 * sinLat
        const z2 = dot.y * sinLat + z1 * cosLat
        if (z2 < -0.04) continue

        const px = cx + x1 * R
        const py = cy - y2 * R
        const alpha = Math.max(0.08, Math.min(0.85, (z2 + 0.06) * 0.86))
        const radius = z2 > 0.45 ? 1.18 : 0.92
        ctx.fillStyle = `rgba(${landRgb}, ${alpha.toFixed(3)})`
        ctx.beginPath()
        ctx.arc(px, py, radius, 0, Math.PI * 2)
        ctx.fill()
      }

      // 投影阿里云实例地域标记
      const projectedMarkers: {
        px: number
        py: number
        z: number
        cluster: RegionCluster
      }[] = []

      for (const cluster of clusters) {
        const latR = (cluster.lat * Math.PI) / 180
        const lonR = (cluster.lon * Math.PI) / 180
        const dx = Math.cos(latR) * Math.sin(lonR)
        const dy = Math.sin(latR)
        const dz = Math.cos(latR) * Math.cos(lonR)

        const x1 = dx * cosLon - dz * sinLon
        const z1 = dx * sinLon + dz * cosLon
        const y2 = dy * cosLat - z1 * sinLat
        const z2 = dy * sinLat + z1 * cosLat
        if (z2 < 0.02) continue

        projectedMarkers.push({
          px: cx + x1 * R,
          py: cy - y2 * R,
          z: z2,
          cluster,
        })
      }

      projectedMarkers.sort((a, b) => a.z - b.z)

      ctx.font = `600 10px ui-monospace, SFMono-Regular, Menlo, Consolas, monospace`
      ctx.textAlign = 'left'
      ctx.textBaseline = 'middle'

      for (const m of projectedMarkers) {
        const active = !selectedRegion || selectedRegion === m.cluster.regionId
        const isLive = m.cluster.running > 0
        const dotColor = isLive ? markerColor : markerMuted
        const r = selectedRegion === m.cluster.regionId ? 4.4 : 3.5

        // 外圈光环
        ctx.beginPath()
        ctx.arc(m.px, m.py, r + 4.2, 0, Math.PI * 2)
        ctx.strokeStyle = active ? haloStroke : 'transparent'
        ctx.lineWidth = 1
        ctx.stroke()

        // 中心圆点
        ctx.beginPath()
        ctx.arc(m.px, m.py, r, 0, Math.PI * 2)
        ctx.fillStyle = dotColor
        ctx.globalAlpha = active ? 1 : 0.45
        ctx.fill()
        ctx.globalAlpha = 1

        // 数量数字（紧靠圆点右侧，带微弱底色描边防压点阵）
        const text = String(m.cluster.count)
        ctx.lineWidth = 3
        ctx.strokeStyle = dark ? 'rgba(26, 25, 23, 0.85)' : 'rgba(245, 244, 241, 0.9)'
        ctx.strokeText(text, m.px + r + 3.5, m.py)
        ctx.fillStyle = badgeText
        ctx.fillText(text, m.px + r + 3.5, m.py)
      }
    }

    let raf = 0
    let last = performance.now()
    const FRAME_MS = 1000 / 30

    draw()

    const tick = (now: number) => {
      raf = window.requestAnimationFrame(tick)
      if (document.hidden) {
        last = now
        return
      }
      const delta = now - last
      if (delta < FRAME_MS) return
      last = now
      const dt = Math.min(delta / 1000, 0.06)

      if (!rotRef.current.dragging) {
        if (targetLonRef.current !== null) {
          let diff = targetLonRef.current - rotRef.current.lon
          while (diff > 180) diff -= 360
          while (diff < -180) diff += 360
          rotRef.current.lon += diff * Math.min(1, dt * 4.5)
        } else if (!reduced) {
          rotRef.current.lon = (rotRef.current.lon + dt * 5.2 + rotRef.current.velocity) % 360
          rotRef.current.velocity *= 0.92
        }
      }
      draw()
    }

    raf = window.requestAnimationFrame(tick)

    return () => {
      if (raf) window.cancelAnimationFrame(raf)
    }
  }, [clusters, selectedRegion])

  return (
    <div className="ink-globe-wrap">
      <div className="ink-globe-stage">
        <canvas
          ref={canvasRef}
          className="ink-globe-canvas"
          title="拖拽旋转地球查看节点分布"
          onPointerDown={(e) => {
            e.currentTarget.setPointerCapture(e.pointerId)
            rotRef.current.dragging = true
            rotRef.current.lastX = e.clientX
            rotRef.current.lastY = e.clientY
            targetLonRef.current = null
          }}
          onPointerMove={(e) => {
            if (!rotRef.current.dragging) return
            const dx = e.clientX - rotRef.current.lastX
            const dy = e.clientY - rotRef.current.lastY
            rotRef.current.lastX = e.clientX
            rotRef.current.lastY = e.clientY
            rotRef.current.lon -= dx * 0.45
            rotRef.current.lat = Math.max(-45, Math.min(55, rotRef.current.lat + dy * 0.35))
          }}
          onPointerUp={(e) => {
            e.currentTarget.releasePointerCapture(e.pointerId)
            rotRef.current.dragging = false
          }}
          onPointerCancel={() => {
            rotRef.current.dragging = false
          }}
        />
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
