/**
 * 外观与背景场景：
 * - 深浅主题存在后端设置里（light / dark / system），默认跟随系统；
 * - 场景氛围（锦鲤 / 幽灵 / 收起）存在本地 localStorage，切换为「幽灵」时
 *   同步将页面切换至与 ascii-ghost 浑然一体的雾青/暗夜配色与图标。
 */
import type { SceneMode, ThemeMode } from './types'

export type ResolvedTheme = 'light' | 'dark'

const KOI_FAVICON =
  "data:image/svg+xml,%3Csvg xmlns='http://www.w3.org/2000/svg' viewBox='0 0 32 32'%3E%3Crect width='32' height='32' rx='9' fill='%231a1917'/%3E%3Cg fill='%23f2ece5'%3E%3Crect x='7' y='13' width='4' height='4' rx='1' opacity='.65'/%3E%3Crect x='12' y='9' width='4' height='4' rx='1'/%3E%3Crect x='12' y='14' width='4' height='4' rx='1'/%3E%3Crect x='12' y='19' width='4' height='4' rx='1' opacity='.75'/%3E%3Crect x='17' y='9' width='4' height='4' rx='1' fill='%23e08b6e'/%3E%3Crect x='17' y='14' width='4' height='4' rx='1' fill='%23e08b6e'/%3E%3Crect x='17' y='19' width='4' height='4' rx='1'/%3E%3Crect x='22' y='14' width='4' height='4' rx='1' fill='%23e08b6e'/%3E%3C/g%3E%3C/svg%3E"

const WRAITH_FAVICON =
  "data:image/svg+xml,%3Csvg xmlns='http://www.w3.org/2000/svg' viewBox='0 0 32 32'%3E%3Crect width='32' height='32' rx='8' fill='%23101114'/%3E%3Cpath d='M7.5 14.5a8.5 8.5 0 0 1 17 0V27l-2.83-2.1-2.84 2.1-2.83-2.1-2.83 2.1-2.84-2.1L7.5 27Z' fill='%23e9ebf0'/%3E%3Cellipse cx='12.8' cy='14' rx='1.9' ry='2.7' fill='%23101114'/%3E%3Cellipse cx='19.2' cy='14' rx='1.9' ry='2.7' fill='%23101114'/%3E%3Cellipse cx='16' cy='19.6' rx='1.3' ry='2' fill='%23101114'/%3E%3C/svg%3E"

const MQ = '(prefers-color-scheme: dark)'

function systemTheme(): ResolvedTheme {
  return window.matchMedia?.(MQ).matches ? 'dark' : 'light'
}

export function resolveTheme(mode: ThemeMode | undefined): ResolvedTheme {
  if (mode === 'dark') return 'dark'
  if (mode === 'light') return 'light'
  return systemTheme()
}

export function readStoredScene(): SceneMode {
  try {
    const saved = localStorage.getItem('cdt_scene')
    if (saved === 'wraith' || saved === 'off' || saved === 'koi') return saved
  } catch {
    /* ignore */
  }
  return 'koi'
}

function syncMetaThemeColor() {
  const root = document.documentElement
  const dark = root.dataset.theme === 'dark'
  const wraith = root.dataset.scene === 'wraith'
  const color = wraith
    ? dark
      ? '#060808'
      : '#b8bfbd'
    : dark
      ? '#1a1917'
      : '#f5f4f1'
  document.querySelector('meta[name="theme-color"]')?.setAttribute('content', color)
}

/** 同步背景场景到 DOM：幽灵场景启用雾青/暗夜一体化调色盘与专属图标 */
export function applyScene(scene: SceneMode): SceneMode {
  const root = document.documentElement
  if (scene === 'wraith') {
    root.dataset.scene = 'wraith'
  } else {
    delete root.dataset.scene
  }
  const icon = document.querySelector('link[rel="icon"]') as HTMLLinkElement | null
  if (icon) icon.href = scene === 'wraith' ? WRAITH_FAVICON : KOI_FAVICON
  syncMetaThemeColor()
  try {
    localStorage.setItem('cdt_scene', scene)
  } catch {
    /* ignore */
  }
  return scene
}

/** 把主题落到 DOM。同步 <meta> 的 color-scheme / theme-color */
export function applyTheme(mode: ThemeMode | undefined): ResolvedTheme {
  const resolved = resolveTheme(mode)
  const root = document.documentElement
  if (resolved === 'dark') {
    root.dataset.theme = 'dark'
  } else {
    delete root.dataset.theme
  }
  document.querySelector('meta[name="color-scheme"]')?.setAttribute('content', resolved)
  syncMetaThemeColor()
  try {
    localStorage.setItem('cdt_theme', resolved)
  } catch {
    /* 隐私模式下 localStorage 可能不可写，忽略 */
  }
  return resolved
}

/** 订阅系统深浅变化；返回取消订阅函数 */
export function watchSystemTheme(handler: (theme: ResolvedTheme) => void): () => void {
  const mq = window.matchMedia?.(MQ)
  if (!mq) return () => {}
  const listener = (event: MediaQueryListEvent) => handler(event.matches ? 'dark' : 'light')
  mq.addEventListener('change', listener)
  return () => mq.removeEventListener('change', listener)
}
