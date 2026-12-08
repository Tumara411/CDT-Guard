import { useEffect, useRef } from 'react'
import type { SceneMode } from '../types'
import type { Box, PondInstance } from '../vendor/ascii-pond/pond.js'
import type { Sky } from '../vendor/ascii-ghost/scene.js'

export type { SceneMode }

const SCENE_FPS = 30
const COARSE_MQ = '(pointer: coarse), (max-width: 639px)'
const sceneDpr = () => (window.matchMedia?.(COARSE_MQ).matches ? 1 : 2)

function isDarkTheme(): boolean {
  return document.documentElement.dataset.theme === 'dark'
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
  const soon = () => {
    if (!frame) {
      frame = requestAnimationFrame(() => {
        frame = 0
        measure()
      })
    }
  }
  const sized = new ResizeObserver(soon)
  sized.observe(host)
  const changed = new MutationObserver(soon)
  changed.observe(host, { childList: true, subtree: true, characterData: true })
  return () => {
    sized.disconnect()
    changed.disconnect()
    if (frame) cancelAnimationFrame(frame)
  }
}

/**
 * 墨池互动字符场景画布（直接集成两个 MIT 原版开源引擎）：
 * - 锦鲤（stqfdyr/ascii-pond）：点击留白投食泛起水波，锦鲤争相游来啄食；鼠标悬停拨水吸引游鱼。
 * - 幽灵（Ethan2258/ascii-ghost）：点击留白激起涟漪引来好奇幽灵探查；静置鼠标吸引幽灵靠拢。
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
        themeObserver = new MutationObserver(() => {
          const nextDark = isDarkTheme()
          if (nextDark === lastDark) return
          lastDark = nextDark
          pond.setTheme(!nextDark)
        })
        themeObserver.observe(document.documentElement, {
          attributes: true,
          attributeFilter: ['data-theme'],
        })

        cleanup = () => {
          themeObserver?.disconnect()
          unfollow()
          pond.destroy()
        }
      })
    } else if (scene === 'wraith') {
      void import('../vendor/ascii-ghost/scene.js').then(({ mount }) => {
        if (disposed || !canvas.isConnected) return
        const sky: Sky = mount(canvas, {
          theme: isDarkTheme() ? 'dark' : 'light',
          leftTree: false,
          fps: SCENE_FPS,
          maxDpr: sceneDpr,
        })
        const unfollow = followHostLayout(canvas.parentElement, () => sky.measure())

        let lastDark = isDarkTheme()
        themeObserver = new MutationObserver(() => {
          const nextDark = isDarkTheme()
          if (nextDark === lastDark) return
          lastDark = nextDark
          void sky.setTheme(!nextDark, { duration: 420 })
        })
        themeObserver.observe(document.documentElement, {
          attributes: true,
          attributeFilter: ['data-theme'],
        })

        cleanup = () => {
          themeObserver?.disconnect()
          unfollow()
          sky.destroy()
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
