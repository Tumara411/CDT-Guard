import { useEffect, useRef } from 'react'

export type SceneMode = 'koi' | 'off'

interface KoiFish {
  x: number
  y: number
  angle: number
  speed: number
  turnRate: number
  turnTarget: number
  turnTimer: number
  length: number
  width: number
  phase: number
  /** 锦鲤红斑（陶土橙）在鱼身上的分布位置 [0..1] */
  spots: { t: number; side: number; r: number }[]
}

interface Ripple {
  x: number
  y: number
  r: number
  maxR: number
  alpha: number
}

const CELL = 10
const SHADE_CHARS = [' ', '.', ':', '-', '=', '+', '*', '%', '#']

function makeFish(w: number, h: number, index: number): KoiFish {
  const presets = [
    {
      x: w * 0.24,
      y: h * 0.22,
      angle: 0.14,
      speed: 26,
      length: 138,
      width: 24,
      spots: [
        { t: 0.16, side: 0, r: 0.13 },
        { t: 0.42, side: -0.25, r: 0.14 },
        { t: 0.68, side: 0.2, r: 0.1 },
      ],
    },
    {
      x: w * 0.66,
      y: h * 0.72,
      angle: Math.PI - 0.18,
      speed: 22,
      length: 154,
      width: 26,
      spots: [
        { t: 0.14, side: 0.1, r: 0.15 },
        { t: 0.36, side: 0.18, r: 0.12 },
        { t: 0.6, side: -0.22, r: 0.12 },
      ],
    },
    {
      x: w * 0.82,
      y: h * 0.28,
      angle: Math.PI + 0.35,
      speed: 19,
      length: 112,
      width: 19,
      spots: [
        { t: 0.18, side: 0, r: 0.15 },
        { t: 0.52, side: -0.15, r: 0.13 },
      ],
    },
  ]
  const p = presets[index % presets.length]
  return {
    x: p.x,
    y: p.y,
    angle: p.angle,
    speed: p.speed,
    turnRate: 0,
    turnTarget: 0,
    turnTimer: 2 + index * 1.4,
    length: p.length,
    width: p.width,
    phase: index * 2.1,
    spots: p.spots,
  }
}

/**
 * 墨池锦鲤（Inkpond Koi）像素 ASCII 背景画布：
 * 用克制的等宽像素方格与陶土橙斑点绘出缓慢游动的锦鲤，
 * 自动读取当前浅色/深色主题的 CSS 变量，不阻塞交互、后台自动暂停。
 */
export default function KoiPondCanvas({ scene }: { scene: SceneMode }) {
  const canvasRef = useRef<HTMLCanvasElement>(null)

  useEffect(() => {
    if (scene === 'off') return
    const canvas = canvasRef.current
    if (!canvas) return
    const ctx = canvas.getContext('2d')
    if (!ctx) return

    const reduced = window.matchMedia?.('(prefers-reduced-motion: reduce)').matches ?? false
    let width = 0
    let height = 0
    let dpr = 1
    let fishes: KoiFish[] = []
    let ripples: Ripple[] = []

    const resize = () => {
      const rect = canvas.getBoundingClientRect()
      width = Math.max(320, Math.floor(rect.width))
      height = Math.max(260, Math.floor(rect.height))
      dpr = Math.min(window.devicePixelRatio || 1, 2)
      canvas.width = Math.floor(width * dpr)
      canvas.height = Math.floor(height * dpr)
      ctx.setTransform(dpr, 0, 0, dpr, 0, 0)
      if (fishes.length === 0) {
        const count = width < 700 ? 2 : 3
        fishes = Array.from({ length: count }, (_, i) => makeFish(width, height, i))
      }
    }

    resize()
    const ro = new ResizeObserver(resize)
    ro.observe(canvas)

    const readPalette = () => {
      const dark = document.documentElement.dataset.theme === 'dark'
      return dark
        ? {
            inkRgb: '222, 215, 208',
            spotRgb: '224, 139, 110',
            eyeRgb: '26, 25, 23',
            cellAlpha: 0.16,
            spotAlpha: 0.46,
            charAlpha: 0.22,
            rippleAlpha: 0.12,
          }
        : {
            inkRgb: '59, 57, 54',
            spotRgb: '200, 98, 63',
            eyeRgb: '253, 252, 250',
            cellAlpha: 0.14,
            spotAlpha: 0.48,
            charAlpha: 0.22,
            rippleAlpha: 0.11,
          }
    }

    const drawFrame = (dt: number) => {
      const pal = readPalette()
      ctx.clearRect(0, 0, width, height)

      // 更新水波纹
      for (let i = ripples.length - 1; i >= 0; i--) {
        const rp = ripples[i]
        rp.r += dt * 26
        rp.alpha = Math.max(0, 1 - rp.r / rp.maxR)
        if (rp.r >= rp.maxR) {
          ripples.splice(i, 1)
          continue
        }
        const steps = Math.max(12, Math.floor((2 * Math.PI * rp.r) / (CELL * 1.4)))
        ctx.fillStyle = `rgba(${pal.inkRgb}, ${(rp.alpha * pal.rippleAlpha).toFixed(3)})`
        ctx.font = `500 9px ui-monospace, SFMono-Regular, Menlo, Consolas, monospace`
        ctx.textAlign = 'center'
        ctx.textBaseline = 'middle'
        for (let s = 0; s < steps; s++) {
          const a = (s / steps) * Math.PI * 2
          const gx = Math.round((rp.x + Math.cos(a) * rp.r) / CELL) * CELL + CELL * 0.5
          const gy = Math.round((rp.y + Math.sin(a) * rp.r) / CELL) * CELL + CELL * 0.5
          ctx.fillText(rp.alpha > 0.45 ? ':' : '·', gx, gy)
        }
      }

      // 细胞网格缓存：避免同格重叠过深
      const cells = new Map<string, { intensity: number; spot: boolean; eye: boolean; glyph?: string }>()

      for (const fish of fishes) {
        if (!reduced) {
          fish.turnTimer -= dt
          if (fish.turnTimer <= 0) {
            fish.turnTimer = 2.4 + Math.random() * 3.8
            fish.turnTarget = (Math.random() - 0.5) * 0.42
          }
          // 柔和边界回转，让锦鲤停留在视野池塘内
          const margin = 76
          let steer = fish.turnTarget
          if (fish.x < margin || fish.x > width - margin || fish.y < margin || fish.y > height - margin) {
            const toCenter = Math.atan2(height * 0.5 - fish.y, width * 0.5 - fish.x)
            let diff = toCenter - fish.angle
            while (diff > Math.PI) diff -= Math.PI * 2
            while (diff < -Math.PI) diff += Math.PI * 2
            steer = Math.max(-0.75, Math.min(0.75, diff * 0.9))
          }
          fish.turnRate += (steer - fish.turnRate) * Math.min(1, dt * 1.8)
          fish.angle += fish.turnRate * dt
          fish.phase += dt * (2.6 + fish.speed * 0.04)
          fish.x += Math.cos(fish.angle) * fish.speed * dt
          fish.y += Math.sin(fish.angle) * fish.speed * dt

          // 偶尔在鱼头附近激起一圈极淡的水纹
          if (Math.random() < dt * 0.25 && ripples.length < 4) {
            ripples.push({ x: fish.x, y: fish.y, r: 12, maxR: 86, alpha: 1 })
          }
        }

        const cosA = Math.cos(fish.angle)
        const sinA = Math.sin(fish.angle)
        const nx = -sinA
        const ny = cosA

        // 采样鱼脊柱 24 段 + 鱼鳍与鱼须
        const segments = 26
        for (let i = 0; i <= segments; i++) {
          const t = i / segments // 0 = 吻部, 1 = 尾尖
          const sway = Math.sin(fish.phase - t * 4.4) * (3 + t * t * 14)
          const along = -t * fish.length
          const cx = fish.x + cosA * along + nx * sway
          const cy = fish.y + sinA * along + ny * sway

          // 锦鲤流线轮廓：头部饱满，中段丰润，尾柄收细，尾鳍优雅分叉
          let halfW: number
          if (t < 0.22) {
            halfW = fish.width * Math.sin((t / 0.22) * (Math.PI * 0.5)) * 0.88
          } else if (t < 0.78) {
            const u = (t - 0.22) / 0.56
            halfW = fish.width * (0.88 * Math.pow(1 - u, 1.35) + 0.14)
          } else {
            const u = (t - 0.78) / 0.22
            halfW = fish.width * (0.16 + u * 0.62)
          }

          const latSteps = Math.max(1, Math.ceil((halfW * 2) / (CELL * 0.75)))
          for (let j = -latSteps; j <= latSteps; j++) {
            const frac = latSteps === 0 ? 0 : j / latSteps // -1..1
            // 尾鳍中间留出优雅的燕尾分叉
            if (t > 0.82 && Math.abs(frac) < (t - 0.82) * 2.4) continue

            const px = cx + nx * frac * halfW
            const py = cy + ny * frac * halfW
            const gx = Math.floor(px / CELL)
            const gy = Math.floor(py / CELL)
            if (gx < -1 || gy < -1 || gx * CELL > width + CELL || gy * CELL > height + CELL) continue

            const edgeFade = 1 - Math.abs(frac) * 0.55
            const tailFade = t > 0.78 ? 0.58 : 1
            const intensity = Math.max(0.22, edgeFade * tailFade)

            let isSpot = false
            for (const sp of fish.spots) {
              const dtS = t - sp.t
              const dfS = (frac - sp.side) * 0.42
              if (dtS * dtS + dfS * dfS < sp.r * sp.r) {
                isSpot = true
                break
              }
            }

            const isEye = t > 0.08 && t < 0.17 && Math.abs(frac) > 0.52 && Math.abs(frac) < 0.88

            const key = `${gx},${gy}`
            const prev = cells.get(key)
            if (!prev || intensity > prev.intensity || isEye || isSpot) {
              cells.set(key, {
                intensity: Math.max(prev?.intensity ?? 0, intensity),
                spot: (prev?.spot ?? false) || isSpot,
                eye: (prev?.eye ?? false) || isEye,
              })
            }
          }

          // 左右胸鳍（在 t ≈ 0.26..0.38 处柔和展开）
          if (t > 0.24 && t < 0.4) {
            const finT = (t - 0.24) / 0.16
            const finSpan = fish.width * (0.7 + Math.sin(finT * Math.PI) * 0.95)
            for (const side of [-1, 1]) {
              for (let f = 1; f <= 3; f++) {
                const px = cx + nx * side * (halfW + (finSpan * f) / 3.4) - cosA * f * 4.5
                const py = cy + ny * side * (halfW + (finSpan * f) / 3.4) - sinA * f * 4.5
                const gx = Math.floor(px / CELL)
                const gy = Math.floor(py / CELL)
                const key = `${gx},${gy}`
                if (!cells.has(key)) {
                  cells.set(key, { intensity: 0.34 - f * 0.06, spot: false, eye: false })
                }
              }
            }
          }
        }

        // 鱼须（吻部两侧细斜杠 //）
        for (const side of [-1, 1]) {
          for (let b = 1; b <= 2; b++) {
            const bx = fish.x + cosA * (6 + b * 7) + nx * side * (7 + b * 6)
            const by = fish.y + sinA * (6 + b * 7) + ny * side * (7 + b * 6)
            const gx = Math.floor(bx / CELL)
            const gy = Math.floor(by / CELL)
            const key = `${gx},${gy}`
            if (!cells.has(key)) {
              cells.set(key, { intensity: 0.42, spot: false, eye: false, glyph: side > 0 ? '/' : '\\' })
            }
          }
        }
      }

      // 渲染像素方格 + ASCII 字符
      ctx.font = `500 8px ui-monospace, SFMono-Regular, Menlo, Consolas, monospace`
      ctx.textAlign = 'center'
      ctx.textBaseline = 'middle'

      cells.forEach((cell, key) => {
        const [gx, gy] = key.split(',').map(Number)
        const x = gx * CELL
        const y = gy * CELL

        if (cell.glyph) {
          ctx.fillStyle = `rgba(${pal.inkRgb}, ${(pal.charAlpha * 1.4).toFixed(3)})`
          ctx.fillText(cell.glyph, x + CELL * 0.5, y + CELL * 0.5)
          return
        }

        const rgb = cell.spot ? pal.spotRgb : pal.inkRgb
        const bgA = cell.spot
          ? Math.min(0.82, cell.intensity * pal.spotAlpha)
          : Math.min(0.45, cell.intensity * pal.cellAlpha)

        ctx.fillStyle = `rgba(${rgb}, ${bgA.toFixed(3)})`
        ctx.fillRect(x + 1, y + 1, CELL - 2, CELL - 2)

        if (cell.eye) {
          ctx.fillStyle = `rgba(${pal.inkRgb}, 0.72)`
          ctx.fillText('o', x + CELL * 0.5, y + CELL * 0.52)
        } else {
          const idx = Math.min(
            SHADE_CHARS.length - 1,
            Math.max(1, Math.floor(cell.intensity * (SHADE_CHARS.length - 1))),
          )
          ctx.fillStyle = cell.spot
            ? `rgba(${pal.eyeRgb}, 0.42)`
            : `rgba(${pal.inkRgb}, ${(cell.intensity * pal.charAlpha).toFixed(3)})`
          ctx.fillText(SHADE_CHARS[idx], x + CELL * 0.5, y + CELL * 0.52)
        }
      })
    }

    let raf = 0
    let last = performance.now()
    const FRAME_MS = 1000 / 24

    // 首帧立即绘制（含减少动效时的静态雅致画面）
    drawFrame(0)

    const tick = (now: number) => {
      raf = window.requestAnimationFrame(tick)
      if (document.hidden) {
        last = now
        return
      }
      const delta = now - last
      if (delta < FRAME_MS) return
      last = now
      drawFrame(Math.min(delta / 1000, 0.08))
    }

    if (!reduced) {
      raf = window.requestAnimationFrame(tick)
    }

    // 监听主题切换，减少动效模式下也能立即重绘
    const mo = new MutationObserver(() => {
      if (reduced) drawFrame(0)
    })
    mo.observe(document.documentElement, { attributes: true, attributeFilter: ['data-theme'] })

    return () => {
      if (raf) window.cancelAnimationFrame(raf)
      ro.disconnect()
      mo.disconnect()
    }
  }, [scene])

  if (scene === 'off') return null
  return <canvas ref={canvasRef} className="koi-canvas" aria-hidden="true" />
}
