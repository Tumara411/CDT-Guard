/**
 * 外观与锦鲤背景场景：
 * - 深浅主题存在后端设置里（light / dark / system），默认跟随系统；
 * - 锦鲤场景开关（koi / off）存在本地 localStorage。
 */
import type { SceneMode, ThemeMode } from './types'

export type ResolvedTheme = 'light' | 'dark'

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
    if (saved === 'off' || saved === 'koi') return saved
  } catch {
    /* ignore */
  }
  return 'koi'
}

export function isResolvedDark(): boolean {
  const attr = document.documentElement.dataset.theme
  if (attr === 'dark') return true
  if (attr === 'light') return false
  return systemTheme() === 'dark'
}

function syncMetaThemeColor() {
  const dark = isResolvedDark()
  document
    .querySelector('meta[name="theme-color"]')
    ?.setAttribute('content', dark ? '#1a1917' : '#f5f4f1')
}

export function applyScene(scene: SceneMode): SceneMode {
  delete document.documentElement.dataset.scene
  syncMetaThemeColor()
  try {
    localStorage.setItem('cdt_scene', scene)
  } catch {
    /* ignore */
  }
  return scene
}

/** 把主题落到 DOM。显式写 dark / light 并持久化用户选择的模式（避免白天把 system 冻结成 light） */
export function applyTheme(mode: ThemeMode | undefined): ResolvedTheme {
  const normalized: ThemeMode = mode === 'dark' || mode === 'light' ? mode : 'system'
  const resolved = resolveTheme(normalized)
  const root = document.documentElement
  root.dataset.theme = resolved
  document.querySelector('meta[name="color-scheme"]')?.setAttribute('content', resolved)
  syncMetaThemeColor()
  try {
    localStorage.setItem('cdt_theme_mode', normalized)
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
