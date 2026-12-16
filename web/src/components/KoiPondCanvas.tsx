import { useEffect, useRef } from 'react'
import type { SceneMode } from '../types'
import type { Box, PondInstance } from '../vendor/ascii-pond/pond.js'
import { isResolvedDark } from '../theme'

export type { SceneMode }

const SCENE_FPS = 30
const COARSE_MQ = '(pointer: coarse), (max-width: 639px)'
const sceneDpr = () => (window.matchMedia?.(COARSE_MQ).matches ? 1 : 2)

function isDarkTheme(): boolean {
  return isResolvedDark()
}

/** 收集页面中标记了 data-pond-dim 的文本行矩形，让锦鲤游过文字下方时柔和变淡 */
function collectDimBoxes(canvas: HTMLCanvasElement): Box[] {
  const origin = canvas.getBoundingClientRect()
  const boxes: Box[] = []
  let range: Range | null = null
  for (const el of document.querySelectorAll('[data-pond-dim]')) {
    if (el.getAttribute('data-pond-dim') === 'box') {
      const r = el.getBoundingClientRect()
      if (r.width > 1 && r.height > 1) {
        boxes.push({
          left: r.left - origin.left,
          top: r.top - origin.top,
          right: r.right - origin.left,
          bottom: r.bottom - origin.top,
        })
      }
      continue
    }
    range ??= document.createRange()
    const walk = document.createTreeWalker(el, NodeFilter.SHOW_TEXT)
    for (let node = walk.nextNode(); node; node = walk.nextNode()) {
      if (!node.nodeValue?.trim()) continue
      range.selectNodeContents(node)
      for (const r of range.getClientRects()) {
        if (r.width > 1 && r.height > 1) {
          boxes.push({
            left: r.left - origin.left,
            top: r.top - origin.top,
            right: r.right - origin.left,
            bottom: r.bottom - origin.top,
          })
        }
      }
    }
  }
  return boxes
}

/** 监听父容器布局与内容变化，按需重测避让与压暗区域 */
function followHostLayout(host: Element | null, measure: () => void): () => void {
  if (!host) return () => {}
  let frame = 0
  let mutTimer = 0
  const soon = () => {
    if (!frame) {
      frame = requestAnimationFrame(() => {
        frame = 0
        measure()
      })
    }
  }
  const soonThrottled = () => {
    if (!mutTimer) {
      mutTimer = window.setTimeout(() => {
        mutTimer = 0
        soon()
      }, 250)
    }
  }
  const sized = new ResizeObserver(soon)
  sized.observe(host)
  // 不监听 characterData：数字滚动动画每帧改文本，无需重建字符避让距离场
  const changed = new MutationObserver(soonThrottled)
  changed.observe(host, { childList: true, subtree: true })
  return () => {
    sized.disconnect()
    changed.disconnect()
    if (frame) cancelAnimationFrame(frame)
    if (mutTimer) window.clearTimeout(mutTimer)
  }
}

/**
 * 墨池锦鲤字符场景画布（集成 MIT 原版开源引擎 stqfdyr/ascii-pond）：
 * - 锦鲤（koi）：点击留白投食泛起水波，锦鲤争相游来啄食；鼠标悬停拨水吸引游鱼。
 * - 收起（off）：不挂载任何画布与动画循环，零性能开销。
 */
export default function KoiPondCanvas({ scene }: { scene: SceneMode }) {
  const canvasRef = useRef<HTMLCanvasElement>(null)

  useEffect(() => {
    if (scene === 'off') return
    const canvas = canvasRef.current
    if (!canvas) return
    if (window.matchMedia?.('(forced-colors: active)').matches) return

    let disposed = false
    let cleanup = () => {}
    let themeObserver: MutationObserver | null = null

    if (scene === 'koi') {
      void import('../vendor/ascii-pond/pond.js').then(({ mount }) => {
        if (disposed || !canvas.isConnected) return
        const mobile = window.matchMedia?.(COARSE_MQ).matches ?? false
        const pond: PondInstance = mount(canvas, {
          theme: isDarkTheme() ? 'dark' : 'light',
          species: [{ type: 'koi', count: mobile ? 2 : 4, young: mobile ? 0 : 1 }],
          feed: true,
          avoid: '[data-pond-avoid]',
          ignore:
            'a, button, input, textarea, select, label, [role="button"], [data-pond-ignore], .drawer-panel, .modal, .ink-popover',
          fps: SCENE_FPS,
          maxDpr: sceneDpr,
          autoMeasure: false,
        })
        const origDim = pond.renderer.setDimBoxes.bind(pond.renderer)
        pond.renderer.setDimBoxes = (boxes) => origDim([...boxes, ...collectDimBoxes(canvas)])
        pond.measure()
        pond.renderer.render(pond.pond)

        const unfollow = followHostLayout(canvas.parentElement, () => pond.measure())

        let lastDark = isDarkTheme()
        const onThemeChange = () => {
          const nextDark = isDarkTheme()
          if (nextDark === lastDark) return
          lastDark = nextDark
          pond.setTheme(!nextDark)
        }
        themeObserver = new MutationObserver(onThemeChange)
        themeObserver.observe(document.documentElement, {
          attributes: true,
          attributeFilter: ['data-theme'],
        })
        const darkMq = window.matchMedia?.('(prefers-color-scheme: dark)')
        darkMq?.addEventListener?.('change', onThemeChange)

        cleanup = () => {
          themeObserver?.disconnect()
          darkMq?.removeEventListener?.('change', onThemeChange)
          unfollow()
          pond.destroy()
        }
      })
    }

    return () => {
      disposed = true
      themeObserver?.disconnect()
      cleanup()
    }
  }, [scene])

  if (scene === 'off') return null

  return (
    <canvas
      key={scene}
      ref={canvasRef}
      className={`koi-canvas is-${scene}`}
      aria-hidden="true"
    />
  )
}
