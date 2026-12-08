import { useEffect, useLayoutEffect, useRef, useState } from 'react'
import { createPortal } from 'react-dom'
import { Clock3 } from 'lucide-react'

const HOURS = Array.from({ length: 24 }, (_, i) => String(i).padStart(2, '0'))
const QUICK_MINUTES = ['00', '10', '15', '20', '30', '45']

/** 将用户输入归一化为合法的 24 小时制 HH:MM（允许 24:00 仅当 allow24 为 true） */
export function normalizeHHMM(raw: string, allow24 = false): string {
  const clean = raw.trim().replace('：', ':')
  if (!clean) return ''
  let h = -1
  let m = 0
  if (clean.includes(':')) {
    const [hs, ms] = clean.split(':')
    if (!/^\d{1,2}$/.test(hs || '') || (ms !== '' && !/^\d{1,2}$/.test(ms || ''))) return ''
    h = Number(hs)
    m = ms ? Number(ms) : 0
  } else if (/^\d{1,4}$/.test(clean)) {
    if (clean.length <= 2) {
      h = Number(clean)
      m = 0
    } else if (clean.length === 3) {
      h = Number(clean.slice(0, 1))
      m = Number(clean.slice(1))
    } else {
      h = Number(clean.slice(0, 2))
      m = Number(clean.slice(2))
    }
  } else {
    return ''
  }

  if (h === 24 && m === 0 && allow24) return '24:00'
  if (h < 0 || h > 23 || m < 0 || m > 59) return ''
  return `${String(h).padStart(2, '0')}:${String(m).padStart(2, '0')}`
}

type Props = {
  value: string
  onChange: (value: string) => void
  /** 是否允许选择 24:00（表示当天午夜结束） */
  allow24?: boolean
  placeholder?: string
  readOnly?: boolean
  disabled?: boolean
  title?: string
  id?: string
}

/**
 * 纯 24 小时制时间选择器（HH:MM）：
 * 彻底告别浏览器原生 <input type="time"> 的 12 小时 AM/PM 混乱与 68px 截断，
 * 支持直接键盘输入 + 弹出式 24 小时网格点选，Portal 渲染防止被弹窗滚动条裁剪。
 */
export default function Time24Input({
  value,
  onChange,
  allow24 = false,
  placeholder = '00:00',
  readOnly = false,
  disabled = false,
  title,
  id,
}: Props) {
  const [open, setOpen] = useState(false)
  const [draft, setDraft] = useState(value)
  const [pos, setPos] = useState<{ top: number; left: number }>({ top: 0, left: 0 })
  const wrapRef = useRef<HTMLDivElement>(null)
  const popRef = useRef<HTMLDivElement>(null)

  useEffect(() => {
    setDraft(value)
  }, [value])

  const parsed = (() => {
    const norm = normalizeHHMM(value, allow24)
    if (!norm) return { h: '', m: '00' }
    const [h, m] = norm.split(':')
    return { h, m }
  })()

  useLayoutEffect(() => {
    if (!open || !wrapRef.current) return
    const updatePos = () => {
      const rect = wrapRef.current?.getBoundingClientRect()
      if (!rect) return
      const popW = 256
      const popH = allow24 ? 276 : 244
      const spaceBelow = window.innerHeight - rect.bottom
      const top =
        spaceBelow >= popH + 12 || spaceBelow >= rect.top
          ? Math.min(window.innerHeight - popH - 8, rect.bottom + 6)
          : Math.max(8, rect.top - popH - 6)
      const left = Math.max(8, Math.min(window.innerWidth - popW - 8, rect.left))
      setPos({ top, left })
    }
    updatePos()
    window.addEventListener('resize', updatePos)
    window.addEventListener('scroll', updatePos, true)
    return () => {
      window.removeEventListener('resize', updatePos)
      window.removeEventListener('scroll', updatePos, true)
    }
  }, [open, allow24])

  useEffect(() => {
    if (!open) return
    const onDown = (event: MouseEvent) => {
      const target = event.target as Node
      if (wrapRef.current?.contains(target) || popRef.current?.contains(target)) return
      setOpen(false)
    }
    const onKey = (event: KeyboardEvent) => {
      if (event.key === 'Escape') {
        event.preventDefault()
        event.stopImmediatePropagation()
        setOpen(false)
      }
    }
    document.addEventListener('mousedown', onDown)
    document.addEventListener('keydown', onKey, true)
    return () => {
      document.removeEventListener('mousedown', onDown)
      document.removeEventListener('keydown', onKey, true)
    }
  }, [open])

  function commitText(raw: string) {
    if (!raw.trim()) {
      onChange('')
      setDraft('')
      return
    }
    const norm = normalizeHHMM(raw, allow24)
    if (norm) {
      onChange(norm)
      setDraft(norm)
    } else {
      // 非法输入回退到上一次有效值
      setDraft(value)
    }
  }

  function pickHour(hh: string) {
    if (hh === '24') {
      onChange('24:00')
      setDraft('24:00')
      setOpen(false)
      return
    }
    const mm = parsed.h === '24' ? '00' : parsed.m || '00'
    const next = `${hh}:${mm}`
    onChange(next)
    setDraft(next)
  }

  function pickMinute(mm: string) {
    const hh = parsed.h && parsed.h !== '24' ? parsed.h : '00'
    const next = `${hh}:${mm}`
    onChange(next)
    setDraft(next)
    setOpen(false)
  }

  const locked = readOnly || disabled

  return (
    <div
      ref={wrapRef}
      className={`time24-wrap${open ? ' is-open' : ''}${locked ? ' is-locked' : ''}`}
      title={title}
    >
      <input
        id={id}
        type="text"
        inputMode="numeric"
        className="input time24-input tnum"
        value={draft}
        placeholder={placeholder}
        readOnly={readOnly}
        disabled={disabled}
        maxLength={5}
        onFocus={() => {
          if (!locked) setOpen(true)
        }}
        onChange={(event) => {
          const v = event.target.value.replace(/[^0-9:：]/g, '').slice(0, 5)
          setDraft(v)
          const norm = normalizeHHMM(v, allow24)
          if (norm && v.includes(':') && v.length === 5) {
            onChange(norm)
          }
        }}
        onBlur={() => commitText(draft)}
        onKeyDown={(event) => {
          if (event.key === 'Enter') {
            commitText(draft)
            setOpen(false)
          }
        }}
      />
      <button
        type="button"
        className="time24-btn"
        tabIndex={-1}
        disabled={locked}
        aria-label="选择 24 小时制时间"
        onClick={() => !locked && setOpen((cur) => !cur)}
      >
        <Clock3 size={13} />
      </button>

      {open &&
        !locked &&
        createPortal(
          <div
            ref={popRef}
            className="time24-popover"
            style={{ top: pos.top, left: pos.left }}
            onMouseDown={(event) => event.preventDefault()}
          >
            <div className="time24-pop-head">
              <span>24 小时制</span>
              <strong className="tnum">{value || placeholder}</strong>
              {allow24 && (
                <button
                  type="button"
                  className={`time24-chip${parsed.h === '24' ? ' is-active' : ''}`}
                  onClick={() => pickHour('24')}
                >
                  24:00 午夜
                </button>
              )}
            </div>

            <div className="time24-section-label">小时（00–23）</div>
            <div className="time24-hour-grid">
              {HOURS.map((hh) => (
                <button
                  key={hh}
                  type="button"
                  className={`time24-cell tnum${parsed.h === hh ? ' is-active' : ''}`}
                  onClick={() => pickHour(hh)}
                >
                  {hh}
                </button>
              ))}
            </div>

            <div className="time24-section-label">分钟</div>
            <div className="time24-min-row">
              {QUICK_MINUTES.map((mm) => (
                <button
                  key={mm}
                  type="button"
                  className={`time24-cell tnum${parsed.h !== '24' && parsed.m === mm ? ' is-active' : ''}`}
                  onClick={() => pickMinute(mm)}
                >
                  :{mm}
                </button>
              ))}
            </div>
          </div>,
          document.body,
        )}
    </div>
  )
}
