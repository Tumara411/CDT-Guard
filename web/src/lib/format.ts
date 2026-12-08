import { useEffect, useRef, useState } from 'react'

/** 拆分速率（Bytes/s）为数值与单位，方便 Hero 大字与单位小字排版 */
export function splitRate(bps: number): { num: string; unit: string } {
  const safe = Number.isFinite(bps) && bps > 0 ? bps : 0
  if (safe < 1024) return { num: safe.toFixed(0), unit: 'B/s' }
  const kb = safe / 1024
  if (kb < 1024) return { num: kb < 100 ? kb.toFixed(1) : kb.toFixed(0), unit: 'KB/s' }
  const mb = kb / 1024
  if (mb < 1024) return { num: mb < 100 ? mb.toFixed(1) : mb.toFixed(0), unit: 'MB/s' }
  const gb = mb / 1024
  return { num: gb.toFixed(2), unit: 'GB/s' }
}

/** 格式化单行速率（如 12.4 MB/s） */
export function formatRate(bps: number): string {
  const { num, unit } = splitRate(bps)
  return `${num} ${unit}`
}

/** 格式化字节量（内存 / Swap / 磁盘） */
export function formatBytes(bytes: number): string {
  const safe = Number.isFinite(bytes) && bytes > 0 ? bytes : 0
  if (safe < 1024 ** 2) return `${(safe / 1024).toFixed(0)} KB`
  if (safe < 1024 ** 3) return `${(safe / 1024 ** 2).toFixed(0)} MB`
  const gb = safe / 1024 ** 3
  if (gb < 1024) return `${gb < 10 ? gb.toFixed(2) : gb < 100 ? gb.toFixed(1) : gb.toFixed(0)} GB`
  return `${(gb / 1024).toFixed(2)} TB`
}

/** 格式化 GB / TB 累计流量 */
export function formatGb(gb: number): string {
  const safe = Number.isFinite(gb) && gb > 0 ? gb : 0
  if (safe < 0.01) return '0 GB'
  if (safe < 1) return `${(safe * 1024).toFixed(0)} MB`
  if (safe < 1024) return `${safe < 100 ? safe.toFixed(1) : safe.toFixed(0)} GB`
  return `${(safe / 1024).toFixed(2)} TB`
}

/** 格式化系统在线时长（秒） */
export function formatUptime(sec: number): string {
  const s = Math.max(0, Math.floor(Number.isFinite(sec) ? sec : 0))
  if (s === 0) return '—'
  const days = Math.floor(s / 86400)
  const hours = Math.floor((s % 86400) / 3600)
  const mins = Math.floor((s % 3600) / 60)
  if (days >= 1) return hours > 0 ? `${days} 天 ${hours} 小时` : `${days} 天`
  if (hours >= 1) return mins > 0 ? `${hours} 小时 ${mins} 分` : `${hours} 小时`
  return `${Math.max(1, mins)} 分钟`
}

/** 格式化毫秒延迟（对齐 Glyphscape：`<1 ms` / 整数 `ms` / `超时`） */
export function formatMs(ms: number | null | undefined): string {
  if (ms === undefined) return '—'
  if (ms === null) return '超时'
  if (ms < 1) return '<1 ms'
  return `${Math.round(ms)} ms`
}

/** 延迟数值语义色 */
export function latencyClass(ms: number | null | undefined): string {
  if (ms === undefined) return 'is-muted'
  if (ms === null || ms >= 250) return 'is-hot'
  if (ms >= 100) return 'is-warn'
  return 'is-ok'
}

/** 丢包率语义色（参考用户 dual6 定制：0% 绿、>0% 黄、≥10% 红） */
export function lossClass(lossPct: number | null | undefined): string {
  if (lossPct === undefined || lossPct === null) return 'is-muted'
  if (lossPct >= 10) return 'is-hot'
  if (lossPct > 0) return 'is-warn'
  return 'is-ok'
}

/** 平滑滚动数字 Hook（用于 Hero 实时下行 / 上行速率，尊重 prefers-reduced-motion） */
export function useRoll(target: number, durationMs = 480): number {
  const [val, setVal] = useState(target)
  const curRef = useRef(target)

  useEffect(() => {
    const safe = Number.isFinite(target) ? target : 0
    const reduced =
      typeof window !== 'undefined' &&
      window.matchMedia &&
      window.matchMedia('(prefers-reduced-motion: reduce)').matches
    if (reduced || Math.abs(safe - curRef.current) < 1e-3) {
      curRef.current = safe
      setVal(safe)
      return
    }
    const from = curRef.current
    const start = performance.now()
    let raf = 0
    const tick = (now: number) => {
      const p = Math.min(1, (now - start) / durationMs)
      // easeOutCubic
      const eased = 1 - Math.pow(1 - p, 3)
      const next = from + (safe - from) * eased
      curRef.current = next
      setVal(next)
      if (p < 1) raf = requestAnimationFrame(tick)
    }
    raf = requestAnimationFrame(tick)
    return () => cancelAnimationFrame(raf)
  }, [target, durationMs])

  return val
}
