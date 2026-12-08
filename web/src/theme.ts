/**
 * 外观主题：存在后端设置里（light / dark / system），默认跟随系统。
 *
 * 这里只负责「把某个模式的最终结果写到 <html> 上」：
 * 样式表那边靠 `:root[data-theme='dark']` 整套换变量，不再用 media query，
 * 所以后端说浅色就是浅色，哪怕系统是深色。
 *
 * system 是唯一会跟着客户端走的值：前端把 prefers-color-scheme 解析成
 * light / dark 再写上去，切系统主题时由 App 里的监听重新算一次。
 */
import type { SkinMode, ThemeMode } from './types'
import classicSkinUrl from './skins/classic.css?url'
import glassSkinUrl from './skins/glass.css?url'

export type ResolvedTheme = 'light' | 'dark'

const SKIN_URL: Record<SkinMode, string> = {
  classic: classicSkinUrl,
  glass: glassSkinUrl,
}

const SKIN_FAVICON: Record<SkinMode, string> = {
  classic:
    "data:image/svg+xml,%3Csvg xmlns='http://www.w3.org/2000/svg' viewBox='0 0 32 32'%3E%3Crect width='32' height='32' rx='9' fill='%231a1917'/%3E%3Cg fill='%23f2ece5'%3E%3Crect x='7' y='13' width='4' height='4' rx='1' opacity='.65'/%3E%3Crect x='12' y='9' width='4' height='4' rx='1'/%3E%3Crect x='12' y='14' width='4' height='4' rx='1'/%3E%3Crect x='12' y='19' width='4' height='4' rx='1' opacity='.75'/%3E%3Crect x='17' y='9' width='4' height='4' rx='1' fill='%23e08b6e'/%3E%3Crect x='17' y='14' width='4' height='4' rx='1' fill='%23e08b6e'/%3E%3Crect x='17' y='19' width='4' height='4' rx='1'/%3E%3Crect x='22' y='14' width='4' height='4' rx='1' fill='%23e08b6e'/%3E%3C/g%3E%3C/svg%3E",
  glass:
    "data:image/svg+xml,%3Csvg xmlns='http://www.w3.org/2000/svg' viewBox='0 0 32 32'%3E%3Crect width='32' height='32' rx='9' fill='%232589c2'/%3E%3Cg transform='translate(4 4) scale(1)' fill='none' stroke='%23ffffff' stroke-width='2' stroke-linecap='round' stroke-linejoin='round'%3E%3Cpath d='m17 2 4 4-4 4'/%3E%3Cpath d='M3 11v-1a4 4 0 0 1 4-4h14'/%3E%3Cpath d='m7 22-4-4 4-4'/%3E%3Cpath d='M21 13v1a4 4 0 0 1-4 4H3'/%3E%3C/g%3E%3C/svg%3E",
}

export function resolveSkin(mode?: string | null): SkinMode {
  if (mode === 'glass') return 'glass'
  if (mode === 'classic') return 'classic'
  try {
    const saved = localStorage.getItem('cdt_skin')
    if (saved === 'glass') return 'glass'
  } catch {
    /* ignore */
  }
  return 'classic'
}

/** 统一单包皮肤切换：动态替换样式表链接与 favicon，无需维护两套前端工程 */
export function applySkin(mode?: SkinMode | string | null): SkinMode {
  const skin = resolveSkin(mode)
  document.documentElement.dataset.skin = skin
  const href = SKIN_URL[skin]
  let link = document.getElementById('cdt-skin-css') as HTMLLinkElement | null
  if (!link) {
    link = document.createElement('link')
    link.id = 'cdt-skin-css'
    link.rel = 'stylesheet'
    document.head.appendChild(link)
  }
  if (link.getAttribute('href') !== href) {
    link.setAttribute('href', href)
  }
  const icon = document.querySelector('link[rel="icon"]') as HTMLLinkElement | null
  if (icon) icon.href = SKIN_FAVICON[skin]
  try {
    localStorage.setItem('cdt_skin', skin)
  } catch {
    /* ignore */
  }
  return skin
}

const THEME_COLOR: Record<ResolvedTheme, string> = {
  light: '#f5f4f1',
  dark: '#1a1917',
}

const MQ = '(prefers-color-scheme: dark)'

function systemTheme(): ResolvedTheme {
  return window.matchMedia?.(MQ).matches ? 'dark' : 'light'
}

export function resolveTheme(mode: ThemeMode | undefined): ResolvedTheme {
  if (mode === 'dark') return 'dark'
  if (mode === 'light') return 'light'
  // 默认跟随系统：没配过、字段缺失、老版本后端都落到这里
  return systemTheme()
}

/** 把主题落到 DOM。会同步 <meta> 的 color-scheme / theme-color，滚动条才不会打架 */
export function applyTheme(mode: ThemeMode | undefined): ResolvedTheme {
  const resolved = resolveTheme(mode)
  const root = document.documentElement
  if (resolved === 'dark') {
    root.dataset.theme = 'dark'
  } else {
    delete root.dataset.theme
  }
  document
    .querySelector('meta[name="color-scheme"]')
    ?.setAttribute('content', resolved)
  document
    .querySelector('meta[name="theme-color"]')
    ?.setAttribute('content', THEME_COLOR[resolved])
  // 记下上次真正呈现的主题：index.html 里的内联脚本靠它在本轮请求返回前
  // 就把 data-theme 写上，深色用户刷新时不会先白一屏。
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
