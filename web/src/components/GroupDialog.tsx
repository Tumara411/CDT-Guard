import { useEffect, useState } from 'react'
import {
  ArrowDown,
  ArrowUp,
  Clock3,
  Divide,
  GripVertical,
  Plus,
  Repeat,
  Trash2,
  TriangleAlert,
} from 'lucide-react'
import { api, post, SLOW_TIMEOUT_MS } from '../api'
import type { Managed, Server, ShiftGroup } from '../types'
import { Modal, Segmented, Switch } from './ui'
import ServerPicker from './ServerPicker'
import Time24Input from './Time24Input'

/** 三种清晰的排班模式：
 *  - duration: 按时长轮换（每台自由设 6h / 12h / 24h / 48h / 72h / 7天 / 任意时长，最灵活）
 *  - timetable: 每日 24 小时固定时刻表（00:00–24:00 首尾自动咬合）
 *  - month: 按月日期排班（1 号起到月末，自动适应 28/29/30/31 天）
 */
type ScheduleMode = 'duration' | 'timetable' | 'month'

type Row = {
  /** 0 = 还没选实例 */
  server_id: number
  /** 按时长轮换：单班小时数（0.5–720） */
  hours: number
  /** 时长输入界面的显示单位，保存时统一折算为小时 */
  unit: 'hour' | 'day'
  /** 按月排班：本月连上多少天 */
  days: number
  enabled: boolean
  slot_name: string
  /** 每日时刻表：24 小时制 HH:MM（结束支持 24:00） */
  start_time: string
  end_time: string
}

const DURATION_QUICK: { hours: number; label: string }[] = [
  { hours: 6, label: '6h' },
  { hours: 12, label: '12h' },
  { hours: 24, label: '24h' },
  { hours: 48, label: '48h' },
  { hours: 72, label: '72h' },
  { hours: 168, label: '7天' },
]

function emptyRow(defaultHours = 24): Row {
  return {
    server_id: 0,
    hours: defaultHours,
    unit: defaultHours >= 24 && defaultHours % 24 === 0 ? 'hour' : 'hour',
    days: 0,
    enabled: true,
    slot_name: '',
    start_time: '',
    end_time: '',
  }
}

/** 将「分钟数」转成 24 小时制 HH:MM；allow24 时 1440 显示为 24:00 */
function minuteToHHMM(total: number, allow24 = false): string {
  if (allow24 && total >= 1440) return '24:00'
  const clamped = Math.max(0, Math.min(1439, Math.round(total)))
  const h = Math.floor(clamped / 60)
  const m = clamped % 60
  return `${String(h).padStart(2, '0')}:${String(m).padStart(2, '0')}`
}

function hhmmToMinutes(value: string, asEnd = false): number {
  const s = (value || '').trim()
  if (!s) return -1
  if (s === '24:00') return 1440
  const [hs, ms] = s.split(':').map(Number)
  if (Number.isNaN(hs) || Number.isNaN(ms)) return -1
  const mins = hs * 60 + ms
  if (asEnd && mins === 0) return 1440
  return mins
}

function slotDurationHours(start: string, end: string): number {
  const s = hhmmToMinutes(start, false)
  const e = hhmmToMinutes(end, true)
  if (s < 0 || e < 0 || e <= s) return 0
  return Math.round(((e - s) / 60) * 100) / 100
}

function formatHoursHuman(hours: number): string {
  if (!Number.isFinite(hours) || hours <= 0) return '0 小时'
  const clean = Number.isInteger(hours) ? String(hours) : hours.toFixed(1)
  if (hours >= 24 && hours % 24 === 0) {
    return `${clean} 小时（${hours / 24} 天）`
  }
  if (hours > 24) {
    const d = Math.floor(hours / 24)
    const rem = Math.round((hours - d * 24) * 10) / 10
    return `${clean} 小时（${d} 天 ${rem} 小时）`
  }
  return `${clean} 小时`
}

/** 均分 24 小时（00:00 → 24:00），首尾严格无缝咬合 */
function evenTimetable(rows: Row[]): Row[] {
  const liveIndices = rows.map((r, i) => (r.enabled ? i : -1)).filter((i) => i >= 0)
  const count = liveIndices.length
  if (count === 0) return rows
  const base = Math.floor(1440 / count)
  const remainder = 1440 - base * count
  let cursor = 0
  const map = new Map<number, { start: string; end: string; hours: number }>()
  liveIndices.forEach((rowIdx, pos) => {
    const start = minuteToHHMM(cursor, false)
    const span = pos === count - 1 ? 1440 - cursor : base + (pos < remainder ? 1 : 0)
    cursor += span
    const end = minuteToHHMM(cursor, true)
    map.set(rowIdx, { start, end, hours: Math.round((span / 60) * 100) / 100 })
  })
  return rows.map((row, idx) => {
    const hit = map.get(idx)
    if (!hit) return { ...row, start_time: '', end_time: '' }
    return { ...row, start_time: hit.start, end_time: hit.end }
  })
}

/** 把 total 天分给 count 个人，除不尽的余数全给最后一位 */
function spreadDays(count: number, total: number): number[] {
  if (count <= 0) return []
  const base = Math.max(1, Math.floor(total / count))
  return Array.from({ length: count }, (_, index) =>
    index < count - 1 ? base : Math.max(1, total - base * (count - 1)),
  )
}

type MonthSpan = {
  startDay: number
  endDay: number
  span: number
  filled: boolean
}

function monthSpans(rows: Row[], monthDays: number): MonthSpan[] {
  const live = rows.filter((row) => row.enabled)
  let cursor = 1
  let liveIndex = 0
  return rows.map((row) => {
    if (!row.enabled) {
      return { startDay: 0, endDay: 0, span: 0, filled: false }
    }
    const last = liveIndex === live.length - 1
    const reserve = live.length - 1 - liveIndex
    const remain = Math.max(monthDays - cursor + 1, 0)
    const want = Math.max(0, Math.round(row.days || 0))
    const span = last ? remain : Math.min(want, Math.max(remain - reserve, 0))
    const startDay = cursor
    cursor += span
    liveIndex += 1
    return {
      startDay,
      endDay: span > 0 ? startDay + span - 1 : 0,
      span,
      filled: span > 0,
    }
  })
}

function detectInitialMode(group: ShiftGroup | null): ScheduleMode {
  if (!group) return 'duration'
  if (group.cycle === 'month') return 'month'
  const enabled = (group.members ?? []).filter((m) => m.enabled)
  if (enabled.length >= 2 && enabled.every((m) => m.start_time && m.end_time)) {
    return 'timetable'
  }
  return 'duration'
}

type Props = {
  group: ShiftGroup | null
  servers: Server[]
  owners?: ReadonlyMap<number, Managed>
  monthDays: number
  onClose: () => void
  onSaved: (message: string) => void
  onKeepaliveCleared?: () => void
}

export default function GroupDialog({
  group,
  servers,
  owners,
  monthDays,
  onClose,
  onSaved,
  onKeepaliveCleared,
}: Props) {
  const editing = Boolean(group && group.id)
  const initialMode = detectInitialMode(group)

  const [name, setName] = useState(group?.name ?? '联合换班')
  const [enabled, setEnabled] = useState(group?.enabled ?? true)
  const [failover, setFailover] = useState(group?.failover_enabled ?? true)
  const [mode, setMode] = useState<ScheduleMode>(initialMode)
  // 新建组默认开启无损换班；老组保留原模式（可一键开启灰度体验）
  const [zeroDowntime, setZeroDowntime] = useState<boolean>(
    editing ? group?.pipeline_mode === 'zero_downtime' : true,
  )
  const [prewarmSec, setPrewarmSec] = useState<number>(group?.prewarm_sec ?? 180)
  const [drainSec, setDrainSec] = useState<number>(group?.drain_sec ?? 120)
  const [probeType, setProbeType] = useState<'none' | 'tcp' | 'tls' | 'http' | 'https'>(
    group?.health_check?.type ?? 'none',
  )
  const [probePort, setProbePort] = useState<number>(group?.health_check?.port || 443)
  const [probePath, setProbePath] = useState<string>(group?.health_check?.path || '/healthz')
  const [probeInsecure, setProbeInsecure] = useState<boolean>(
    Boolean(group?.health_check?.insecure),
  )
  const [canaryDomain, setCanaryDomain] = useState<string>(group?.canary_domain ?? '')

  // 按时长轮换的切班基准：now = 立即从当前时间起算 / align = 对齐每日固定 24h 整点（如 00:00）
  const [anchorMode, setAnchorMode] = useState<'keep' | 'now' | 'align'>(
    editing && initialMode === 'duration' ? 'keep' : 'align',
  )
  const [anchorTime, setAnchorTime] = useState('00:00')

  const [rows, setRows] = useState<Row[]>(() => {
    if (group?.members?.length) {
      return group.members.map((member) => {
        const endDisplay =
          member.end_time === '00:00' && member.start_time && member.start_time !== '00:00'
            ? '24:00'
            : member.end_time ?? ''
        const hrs = member.hours || 24
        return {
          server_id: member.server_id,
          hours: hrs,
          unit: hrs >= 24 && hrs % 24 === 0 && hrs >= 72 ? 'day' : 'hour',
          days: member.days ?? 0,
          enabled: member.enabled,
          slot_name: member.slot_name ?? '',
          start_time: member.start_time ?? '',
          end_time: endDisplay,
        }
      })
    }
    return [emptyRow(24), emptyRow(24)]
  })

  const [durationDrafts, setDurationDrafts] = useState<Record<number, string>>({})
  const [picking, setPicking] = useState<number | null>(null)
  const [record, setRecord] = useState(group?.ddns_record?.split('、')[0] ?? '')
  const [recordOptions, setRecordOptions] = useState<string[]>([])
  const [error, setError] = useState('')
  const [busy, setBusy] = useState(false)
  const [dayDraft, setDayDraft] = useState<{ index: number; field: 'start' | 'end'; text: string } | null>(
    null,
  )

  const liveIndices = rows.map((row, idx) => (row.enabled ? idx : -1)).filter((idx) => idx >= 0)
  const firstLiveIndex = liveIndices[0] ?? 0
  const lastLiveIndex = liveIndices[liveIndices.length - 1] ?? rows.length - 1

  const totalDurationHours = rows
    .filter((row) => row.enabled)
    .reduce((sum, row) => sum + (row.hours || 0), 0)

  const spans = monthSpans(rows, monthDays)
  const isLastRow = (index: number) => !rows.slice(index + 1).some((row) => row.enabled)
  const firstLive = (index: number) =>
    Boolean(rows[index]?.enabled) && !rows.slice(0, index).some((row) => row.enabled)
  const anyDayFilled = rows.some((row) => row.enabled && (row.days || 0) > 0)

  function labelOf(serverId: number): string {
    return servers.find((server) => server.id === serverId)?.label ?? '（实例已删除）'
  }

  /** 切换排班模式时自动补全该模式的合理默认值，绝不留空框让人无从下手 */
  function changeMode(next: ScheduleMode) {
    setMode(next)
    setError('')
    if (next === 'timetable') {
      const hasValid = rows
        .filter((r) => r.enabled)
        .every((r) => hhmmToMinutes(r.start_time, false) >= 0 && hhmmToMinutes(r.end_time, true) > 0)
      if (!hasValid) {
        setRows((current) => evenTimetable(current))
      }
    } else if (next === 'month') {
      if (!anyDayFilled) {
        const live = rows.filter((r) => r.enabled)
        const spread = spreadDays(live.length, monthDays)
        let cursor = 0
        setRows((current) =>
          current.map((row) => {
            if (!row.enabled) return { ...row, days: 0 }
            const d = spread[cursor] ?? 1
            cursor += 1
            return { ...row, days: d }
          }),
        )
      }
    } else if (next === 'duration') {
      setRows((current) =>
        current.map((row) => ({
          ...row,
          hours: row.hours > 0 ? row.hours : 24,
        })),
      )
    }
  }

  function update(index: number, patch: Partial<Row>) {
    setRows((current) => current.map((row, i) => (i === index ? { ...row, ...patch } : row)))
  }

  function move(index: number, direction: -1 | 1) {
    setRows((current) => {
      const next = [...current]
      const target = index + direction
      if (target < 0 || target >= next.length) return current
      ;[next[index], next[target]] = [next[target], next[index]]
      // 时刻表模式下移动顺序后自动重新对齐起止衔接
      if (mode === 'timetable') return evenTimetable(next)
      return next
    })
  }

  function remove(index: number) {
    setRows((current) => {
      const next = current.filter((_, i) => i !== index)
      if (mode === 'timetable') return evenTimetable(next)
      return next
    })
  }

  function add() {
    const used = new Set(rows.map((row) => row.server_id))
    if (!servers.some((server) => !used.has(server.id))) {
      setError('所有实例都已经在这个组里了')
      return
    }
    setRows((current) => {
      const next = [...current, emptyRow(mode === 'duration' ? 24 : 8)]
      if (mode === 'timetable') return evenTimetable(next)
      if (mode === 'month') {
        const live = next.filter((r) => r.enabled)
        const spread = spreadDays(live.length, monthDays)
        let cursor = 0
        return next.map((r) => {
          if (!r.enabled) return { ...r, days: 0 }
          const d = spread[cursor] ?? 1
          cursor += 1
          return { ...r, days: d }
        })
      }
      return next
    })
    setError('')
  }

  /** 一键给所有成员设同一个轮换时长（例如每台 24h = 每天换班、每台 48h = 两天一换） */
  function applyGroupDuration(hours: number, unit: 'hour' | 'day' = 'hour') {
    setRows((current) => current.map((row) => ({ ...row, hours, unit })))
    setError('')
  }

  /** 每日时刻表：均分 24 小时 */
  function splitEvenly24h() {
    setRows((current) => evenTimetable(current))
    setError('')
  }

  /** 每日时刻表：首尾无缝联动 —— 改某行结束时刻自动同步给下一行起始时刻 */
  function updateTimetableBoundary(index: number, field: 'start_time' | 'end_time', nextVal: string) {
    setRows((current) => {
      const next = current.map((r) => ({ ...r }))
      const enabledIds = next.map((r, i) => (r.enabled ? i : -1)).filter((i) => i >= 0)
      const pos = enabledIds.indexOf(index)
      if (pos < 0) return current

      next[index][field] = nextVal

      if (field === 'end_time' && pos < enabledIds.length - 1) {
        const nextRowIdx = enabledIds[pos + 1]
        next[nextRowIdx].start_time = nextVal === '24:00' ? '00:00' : nextVal
      } else if (field === 'start_time' && pos > 0) {
        const prevRowIdx = enabledIds[pos - 1]
        next[prevRowIdx].end_time = nextVal === '00:00' ? '24:00' : nextVal
      }

      return next
    })
    setError('')
  }

  /** 平摊天数（按月模式） */
  function splitDays() {
    const live = rows.filter((row) => row.enabled)
    const spread = spreadDays(live.length, monthDays)
    let cursor = 0
    setRows((current) =>
      current.map((row) => {
        if (!row.enabled) return { ...row, days: 0 }
        const days = spread[cursor] ?? 0
        cursor += 1
        return { ...row, days }
      }),
    )
    setError('')
  }

  function setEndDay(index: number, value: number) {
    if (!rows[index]?.enabled) return
    const start = spans[index].startDay || 1
    const reserve = rows.slice(index + 1).filter((row) => row.enabled).length
    const max = Math.max(monthDays - reserve, start)
    const day = Math.min(Math.max(Math.round(value) || start, start), max)
    update(index, { days: day - start + 1 })
  }

  function setStartDay(index: number, value: number) {
    if (index <= 0 || !rows[index]?.enabled) return
    const prevIndex = rows
      .slice(0, index)
      .map((row, i) => (row.enabled ? i : -1))
      .filter((i) => i >= 0)
      .pop()
    if (prevIndex === undefined) return
    const prev = spans[prevIndex]
    const reserve = rows.slice(index + 1).filter((row) => row.enabled).length
    const endDay = isLastRow(index)
      ? monthDays
      : spans[index].filled
        ? spans[index].endDay
        : monthDays - reserve
    const lower = prev.startDay + 1
    const day = Math.min(Math.max(Math.round(value) || lower, lower), Math.max(endDay, lower))
    setRows((current) =>
      current.map((row, i) => {
        if (i === prevIndex) return { ...row, days: day - prev.startDay }
        if (i === index) return { ...row, days: endDay - day + 1 }
        return row
      }),
    )
  }

  function dayValue(index: number, field: 'start' | 'end'): string {
    if (dayDraft && dayDraft.index === index && dayDraft.field === field) return dayDraft.text
    const span = spans[index]
    if (!anyDayFilled || !span.filled) return ''
    return String(field === 'start' ? span.startDay : span.endDay)
  }

  function typeDay(index: number, field: 'start' | 'end', raw: string) {
    const text = raw.replace(/[^0-9]/g, '').slice(0, 2)
    setDayDraft({ index, field, text })
    if (!text) return
    if (field === 'end') setEndDay(index, Number(text))
    else setStartDay(index, Number(text))
  }

  useEffect(() => {
    let alive = true
    api<{ items: string[] }>(`/api/v1/dns/options?kind=group&target_id=${group?.id ?? 0}`)
      .then((result) => {
        if (alive) setRecordOptions(result.items ?? [])
      })
      .catch(() => {
        if (alive) setRecordOptions(record ? [record] : [])
      })
    return () => {
      alive = false
    }
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [group?.id])

  async function save() {
    setError('')
    const blank = rows.findIndex((row) => !row.server_id)
    if (blank >= 0) {
      setError(`第 ${blank + 1} 行还没选实例`)
      return
    }
    if (rows.length < 2) {
      setError('至少需要两台实例')
      return
    }
    const ids = rows.map((row) => row.server_id)
    if (new Set(ids).size !== ids.length) {
      setError('同一台实例不能重复添加')
      return
    }

    if (mode === 'month') {
      const hole = spans.findIndex((span, index) => rows[index].enabled && span.span < 1)
      if (hole >= 0) {
        setError(
          isLastRow(hole)
            ? '最后一位没有可排的日期了，先把前面成员的天数缩短一点'
            : `第 ${hole + 1} 行还没排到日期，请填止日或点「平摊本月天数」`,
        )
        return
      }
    } else if (mode === 'duration') {
      for (let i = 0; i < rows.length; i++) {
        if (!rows[i].enabled) continue
        if (!Number.isFinite(rows[i].hours) || rows[i].hours <= 0 || rows[i].hours > 720) {
          setError(`第 ${i + 1} 行的运行时长需在 0.5–720 小时（30 天）之间`)
          return
        }
      }
      if (anchorMode === 'align' && !anchorTime) {
        setError('请填写 24 小时制整点对齐时刻（例如 00:00）')
        return
      }
    } else if (mode === 'timetable') {
      for (let i = 0; i < rows.length; i++) {
        if (!rows[i].enabled) continue
        const s = hhmmToMinutes(rows[i].start_time, false)
        const e = hhmmToMinutes(rows[i].end_time, true)
        if (s < 0 || e < 0) {
          setError(`第 ${i + 1} 行的 24 小时起止时刻未填写完整`)
          return
        }
        if (e <= s) {
          setError(`第 ${i + 1} 行的结束时刻必须晚于开始时刻（午夜结束选 24:00）`)
          return
        }
      }
    }

    const cycle = mode === 'month' ? 'month' : 'day'
    const healthCheck =
      probeType === 'none'
        ? { type: 'none', port: 0 }
        : {
            type: probeType,
            port: Math.max(1, Math.min(65535, Math.round(probePort || 443))),
            path: probePath.trim() || '/',
            consecutive: 3,
            timeout: 3,
            insecure: probeInsecure,
          }
    const payload: Record<string, unknown> = {
      id: group?.id ?? 0,
      name,
      enabled,
      failover_enabled: failover,
      cycle,
      pipeline_mode: zeroDowntime ? 'zero_downtime' : 'legacy',
      prewarm_sec: Math.max(0, Math.min(600, Math.round(prewarmSec || 0))),
      drain_sec: Math.max(0, Math.min(600, Math.round(drainSec || 0))),
      health_check: healthCheck,
      canary_domain: canaryDomain.trim(),
      ddns_record: record,
      members: rows.map((row, index) => ({
        server_id: row.server_id,
        hours:
          mode === 'timetable'
            ? slotDurationHours(row.start_time, row.end_time) || 1
            : row.hours,
        days: mode === 'month' ? spans[index].span : 0,
        enabled: row.enabled,
        slot_name: row.slot_name,
        start_time: mode === 'timetable' ? row.start_time : '',
        end_time: mode === 'timetable' ? (row.end_time === '24:00' ? '00:00' : row.end_time) : '',
      })),
    }

    if (mode === 'duration' && anchorMode === 'align' && anchorTime) {
      payload.anchor_time = anchorTime
    } else if (mode === 'duration' && anchorMode === 'now' && editing) {
      payload.anchor_at = Math.floor(Date.now() / 1000)
    }

    setBusy(true)
    try {
      const result = await post<{ id: number; bootstrap?: { error?: string } }>(
        '/api/v1/groups',
        payload,
        SLOW_TIMEOUT_MS,
      )
      if (editing) {
        onSaved('换班组已更新')
      } else if (result?.bootstrap?.error) {
        onSaved('换班组已创建，但校正组员状态失败，详情见最近事件')
      } else {
        onSaved('换班组已创建，正在按排班表校正组员状态')
      }
    } catch (err) {
      setError(err instanceof Error ? err.message : '保存失败')
    } finally {
      setBusy(false)
    }
  }

  function footerSummary(): string {
    if (mode === 'month') {
      return `按月循环 · 本月共 ${monthDays} 天`
    }
    if (mode === 'timetable') {
      return '每日固定 24 小时循环（00:00–24:00）'
    }
    return totalDurationHours > 0
      ? `完整周期 ${formatHoursHuman(totalDurationHours)}，按序循环`
      : '请设置每台实例的当班时长'
  }

  return (
    <Modal
      title={editing ? '编辑换班组' : '新建换班组'}
      icon={<Repeat size={16} style={{ color: 'var(--accent)' }} />}
      onClose={onClose}
      wide
      footer={
        <>
          <span className="tnum" style={{ fontSize: 12, color: 'var(--muted)' }}>
            {footerSummary()}
          </span>
          <span className="spacer" />
          <button className="btn" onClick={onClose}>
            取消
          </button>
          <button className="btn primary" onClick={save} disabled={busy}>
            保存
          </button>
        </>
      }
    >
      {servers.length < 2 && (
        <div className="auth-error">
          <TriangleAlert size={14} />
          先去「实例管理」页添加至少两台实例
        </div>
      )}

      <div className="field">
        <label htmlFor="gname">组名称</label>
        <input
          id="gname"
          className="input"
          value={name}
          onChange={(event) => setName(event.target.value)}
          placeholder="例如：港新 48 小时轮换组"
        />
      </div>

      <div className="field">
        <label>轮班模式</label>
        <Segmented
          value={mode}
          options={[
            { value: 'duration', label: '按时长轮换（推荐）' },
            { value: 'timetable', label: '每日时刻表（24h）' },
            { value: 'month', label: '按月日期排班' },
          ]}
          onChange={changeMode}
        />
        <div className="hint">
          {mode === 'duration'
            ? '最灵活：每台自由设定连续当班小时或天数（如 12h / 24h / 48h / 72h / 7天），依次循环无缝交接。'
            : mode === 'timetable'
              ? '按 24 小时制固定时钟切分全天（00:00–24:00），改相邻节点时刻会自动无缝咬合，杜绝空档或重叠。'
              : '按自然月 1 号到月末排日号，最后一位自动伸缩匹配 28 / 29 / 30 / 31 天，跨月自动重置。'}
        </div>
      </div>

      {/* 模式一专属：全员快捷时长预设 + 24h 整点对齐基准 */}
      {mode === 'duration' && (
        <div className="field">
          <label>
            <Clock3 size={12} /> 切班整点对齐（24 小时制）
          </label>
          <div className="shift-anchor-bar">
            <Segmented
              value={anchorMode}
              options={
                editing && initialMode === 'duration'
                  ? [
                      { value: 'keep', label: '保持原基准' },
                      { value: 'align', label: '按整点对齐' },
                      { value: 'now', label: '立即重新起算' },
                    ]
                  : [
                      { value: 'align', label: '按整点对齐' },
                      { value: 'now', label: '立即从现在起算' },
                    ]
              }
              onChange={setAnchorMode}
            />
            {anchorMode === 'align' && (
              <div style={{ display: 'inline-flex', alignItems: 'center', gap: 8 }}>
                <span className="shift-ctrl-label">每天切班时刻</span>
                <Time24Input
                  value={anchorTime}
                  onChange={setAnchorTime}
                  placeholder="00:00"
                  title="24 小时制切班基准（例如每 24h / 48h 在 00:00 或 04:00 准时切换）"
                />
              </div>
            )}
          </div>
          <div className="hint">
            {anchorMode === 'align'
              ? `例如每台设 24h 或 48h、基准设 ${anchorTime || '00:00'}，则每隔 1 天 / 2 天都会精准在 ${anchorTime || '00:00'} 自动切班。`
              : anchorMode === 'keep'
                ? '保持当前排班进度与既有倒计时不变，不打断正在当班的实例。'
                : '从点击保存的当前时刻立刻开始计第 1 位当班。'}
          </div>
        </div>
      )}

      <div className="field">
        <label>
          {mode === 'duration'
            ? '成员顺序与单班时长（支持 0.5–720 小时）'
            : mode === 'timetable'
              ? '成员顺序与 24 小时固定时段（首尾自动衔接）'
              : '成员顺序与当月日期段（1 号起顺延至月末）'}
        </label>

        <div className="member-editor">
          {rows.map((row, index) => {
            const displayDurationVal =
              row.unit === 'day'
                ? Math.round((row.hours / 24) * 10) / 10
                : row.hours
            const slotHours =
              mode === 'timetable' ? slotDurationHours(row.start_time, row.end_time) : row.hours
            return (
              <div className="shift-row-card" key={`${row.server_id}-${index}`}>
                {/* 第一行：排序号 + 实例选择 + 班次备注 + 排序删除 */}
                <div className="shift-row-top">
                  <GripVertical size={14} style={{ color: 'var(--muted-soft)', flexShrink: 0 }} />
                  <span className="member-order">{index + 1}</span>
                  <button
                    type="button"
                    className={`select member-pick${row.server_id ? '' : ' is-empty'}`}
                    title="点击选择实例"
                    onClick={() => setPicking(index)}
                  >
                    <span className="member-pick-text">
                      {row.server_id ? labelOf(row.server_id) : '选择实例'}
                    </span>
                  </button>
                  <input
                    className="input member-slot"
                    value={row.slot_name}
                    placeholder="备注（选填）"
                    onChange={(event) => update(index, { slot_name: event.target.value })}
                  />
                  <button
                    type="button"
                    className="btn ghost icon sm"
                    title="上移"
                    disabled={index === 0}
                    onClick={() => move(index, -1)}
                  >
                    <ArrowUp size={13} />
                  </button>
                  <button
                    type="button"
                    className="btn ghost icon sm"
                    title="下移"
                    disabled={index === rows.length - 1}
                    onClick={() => move(index, 1)}
                  >
                    <ArrowDown size={13} />
                  </button>
                  <button
                    type="button"
                    className="btn ghost icon sm"
                    title="移除"
                    disabled={rows.length <= 2}
                    onClick={() => remove(index)}
                  >
                    <Trash2 size={13} style={{ color: 'var(--red)' }} />
                  </button>
                </div>

                {/* 第二行：舒展的时间 / 时长 / 日期配置区，绝不挤扁截断 */}
                <div className="shift-row-controls">
                  {mode === 'duration' && (
                    <>
                      <span className="shift-ctrl-label">当班时长</span>
                      <div className="shift-duration-box">
                        <input
                          className="input shift-duration-input"
                          type="number"
                          min={row.unit === 'day' ? 1 : 0.5}
                          max={row.unit === 'day' ? 30 : 720}
                          step={row.unit === 'day' ? 1 : 1}
                          value={
                            durationDrafts[index] !== undefined
                              ? durationDrafts[index]
                              : String(displayDurationVal || '')
                          }
                          onChange={(event) => {
                            const valStr = event.target.value
                            setDurationDrafts((prev) => ({ ...prev, [index]: valStr }))
                            if (valStr === '') return
                            const raw = Number(valStr)
                            if (Number.isNaN(raw) || raw <= 0) return
                            const hrs = row.unit === 'day' ? raw * 24 : raw
                            update(index, { hours: Math.max(0.5, Math.min(720, hrs)) })
                          }}
                          onBlur={() => {
                            const draft = durationDrafts[index]
                            if (draft !== undefined) {
                              const raw = Number(draft)
                              const hrs = Number.isFinite(raw) && raw > 0 ? (row.unit === 'day' ? raw * 24 : raw) : 0.5
                              update(index, { hours: Math.max(0.5, Math.min(720, hrs)) })
                              setDurationDrafts((prev) => {
                                const next = { ...prev }
                                delete next[index]
                                return next
                              })
                            }
                          }}
                        />
                        <div className="shift-unit-toggle" role="group" aria-label="时长单位">
                          <button
                            type="button"
                            className={row.unit === 'hour' ? 'is-active' : ''}
                            onClick={() => update(index, { unit: 'hour' })}
                          >
                            小时
                          </button>
                          <button
                            type="button"
                            className={row.unit === 'day' ? 'is-active' : ''}
                            onClick={() =>
                              update(index, {
                                unit: 'day',
                                hours: Math.min(720, Math.max(24, Math.round(row.hours / 24) * 24)),
                              })
                            }
                          >
                            天
                          </button>
                        </div>
                      </div>
                      <div className="shift-quick-chips">
                        {DURATION_QUICK.map((preset) => (
                          <button
                            key={preset.hours}
                            type="button"
                            className={`shift-chip${row.hours === preset.hours ? ' is-active' : ''}`}
                            onClick={() =>
                              update(index, {
                                hours: preset.hours,
                                unit: preset.hours >= 168 ? 'day' : 'hour',
                              })
                            }
                          >
                            {preset.label}
                          </button>
                        ))}
                      </div>
                      <span className="shift-span-badge">{formatHoursHuman(row.hours)}</span>
                    </>
                  )}

                  {mode === 'timetable' && (
                    <>
                      <span className="shift-ctrl-label">24h 时段</span>
                      <Time24Input
                        value={row.start_time}
                        readOnly={(index === firstLiveIndex && row.start_time === '00:00') || !row.enabled}
                        title={
                          index === firstLiveIndex && row.start_time === '00:00'
                            ? '每日时刻表固定从 00:00 起算'
                            : '起始时刻（修改后将自动同步上一台的结束时刻）'
                        }
                        onChange={(val) => updateTimetableBoundary(index, 'start_time', val)}
                      />
                      <span className="member-time-sep">至</span>
                      <Time24Input
                        value={row.end_time}
                        allow24
                        readOnly={(index === lastLiveIndex && row.end_time === '24:00') || !row.enabled}
                        title={
                          index === lastLiveIndex && row.end_time === '24:00'
                            ? '最后一位固定排至 24:00 午夜，保证全天无空档'
                            : '结束时刻（修改后将自动衔接下一台的开始时刻）'
                        }
                        onChange={(val) => updateTimetableBoundary(index, 'end_time', val)}
                      />
                      <span className="shift-span-badge">
                        {slotHours > 0 ? `共 ${slotHours} 小时` : '需早于结束'}
                      </span>
                    </>
                  )}

                  {mode === 'month' && (
                    <>
                      <span className="shift-ctrl-label">当月日期</span>
                      <div className="member-days">
                        <input
                          className="input"
                          type="text"
                          inputMode="numeric"
                          value={dayValue(index, 'start')}
                          placeholder={firstLive(index) ? '1' : ''}
                          readOnly={firstLive(index) || !row.enabled}
                          title={
                            firstLive(index)
                              ? '每月从 1 号 0 点起算'
                              : '起始日：修改将同步调整上一台收工日'
                          }
                          onChange={(event) => typeDay(index, 'start', event.target.value)}
                          onBlur={() => setDayDraft(null)}
                        />
                        <span className="member-time-sep">至</span>
                        <input
                          className="input"
                          type="text"
                          inputMode="numeric"
                          value={dayValue(index, 'end')}
                          placeholder={isLastRow(index) ? String(monthDays) : ''}
                          readOnly={isLastRow(index) || !row.enabled}
                          title={
                            !row.enabled
                              ? '该成员已停用'
                              : isLastRow(index)
                                ? `最后一位自动排至月末（本月 ${monthDays} 天）`
                                : '结束日：后面的成员自动顺延'
                          }
                          onChange={(event) => typeDay(index, 'end', event.target.value)}
                          onBlur={() => setDayDraft(null)}
                        />
                        <span>日</span>
                      </div>
                      <span className="shift-span-badge">
                        {spans[index]?.span ? `共 ${spans[index].span} 天` : '未排班'}
                      </span>
                    </>
                  )}
                </div>
              </div>
            )
          })}
        </div>

        {/* 快捷操作栏 */}
        <div className="member-toolbar" style={{ flexWrap: 'wrap', marginTop: 8 }}>
          <button type="button" className="btn sm" onClick={add}>
            <Plus size={13} /> 添加成员
          </button>

          {mode === 'duration' && (
            <>
              <button type="button" className="btn sm" onClick={() => applyGroupDuration(12, 'hour')}>
                全员 12h
              </button>
              <button type="button" className="btn sm" onClick={() => applyGroupDuration(24, 'hour')}>
                全员 24h（每天一换）
              </button>
              <button type="button" className="btn sm" onClick={() => applyGroupDuration(48, 'hour')}>
                全员 48h（两天一换）
              </button>
              <button type="button" className="btn sm" onClick={() => applyGroupDuration(168, 'day')}>
                全员 7 天
              </button>
            </>
          )}

          {mode === 'timetable' && (
            <button type="button" className="btn sm" onClick={splitEvenly24h}>
              <Divide size={13} /> 均分 24 小时
            </button>
          )}

          {mode === 'month' && (
            <button type="button" className="btn sm" onClick={splitDays}>
              <Divide size={13} /> 平摊本月 {monthDays} 天
            </button>
          )}
        </div>

        {/* 实时可视化排班时间轴预览 */}
        <div className="shift-preview-box">
          <div className="shift-preview-head">
            <strong>排班预览</strong>
            <span className="tnum">{footerSummary()}</span>
          </div>
          <div className="shift-preview-bar">
            {rows.map((row, idx) => {
              if (!row.enabled) return null
              const weight =
                mode === 'month'
                  ? Math.max(1, spans[idx]?.span || 1)
                  : mode === 'timetable'
                    ? Math.max(0.5, slotDurationHours(row.start_time, row.end_time) || 1)
                    : Math.max(0.5, row.hours || 1)
              const nameText = row.server_id ? labelOf(row.server_id) : `实例 ${idx + 1}`
              const spanText =
                mode === 'month'
                  ? spans[idx]?.filled
                    ? `${spans[idx].startDay}–${spans[idx].endDay}日`
                    : ''
                  : mode === 'timetable'
                    ? `${row.start_time || '00:00'}–${row.end_time || '24:00'}`
                    : `${row.hours}h`
              return (
                <div
                  key={`${row.server_id}-${idx}`}
                  className={`shift-preview-seg tone-${idx % 4}`}
                  style={{ flexGrow: weight }}
                  title={`${nameText} · ${spanText}`}
                >
                  {nameText} · {spanText}
                </div>
              )
            })}
          </div>
          {mode === 'timetable' && (
            <div className="shift-preview-ticks">
              <span>00:00</span>
              <span>06:00</span>
              <span>12:00</span>
              <span>18:00</span>
              <span>24:00</span>
            </div>
          )}
        </div>
      </div>

      <div className="field">
        <label htmlFor="gdns">DDNS 记录</label>
        <select
          id="gdns"
          className="select"
          value={record}
          onChange={(event) => setRecord(event.target.value)}
        >
          <option value="">不绑定 —— 换班时不改任何域名</option>
          {recordOptions.map((item) => (
            <option key={item} value={item}>
              {item}
            </option>
          ))}
        </select>
        <div className="hint">
          只列出还没被其他组占用的记录；一条域名只归一个组。要先在 DNS 页登记，这里才选得到。
        </div>
      </div>

      <div>
        <Switch label="启用该换班组" checked={enabled} onChange={setEnabled} />
        <Switch
          label="允许故障转移"
          hint="当班流量达标，或当班被抢占后一直起不来，自动切到另一台成员；流量全超且无人可接时全局熔断停机。"
          checked={failover}
          onChange={setFailover}
        />
        <Switch
          label="无损换班（提前预热 + 端口探活 + 延迟停旧机）"
          hint="先预热新机并通过就绪门禁 → 先切域名解析 → 旧机排空连接（前 60 秒异常自动热回滚）→ 优雅软停旧机。"
          checked={zeroDowntime}
          onChange={setZeroDowntime}
        />
        {zeroDowntime && (
          <div
            style={{
              marginTop: 10,
              padding: '12px 14px',
              borderRadius: 'var(--r-md, 10px)',
              background: 'var(--surface-2, rgba(127,127,127,0.06))',
              border: '1px solid var(--line)',
              display: 'flex',
              flexDirection: 'column',
              gap: 10,
            }}
          >
            <div style={{ display: 'grid', gridTemplateColumns: '1fr 1fr', gap: 10 }}>
              <div className="field" style={{ margin: 0 }}>
                <label htmlFor="zdt-prewarm">提前预热（秒）</label>
                <input
                  id="zdt-prewarm"
                  className="input tnum"
                  type="number"
                  min={0}
                  max={600}
                  value={prewarmSec}
                  onChange={(e) => setPrewarmSec(Number(e.target.value))}
                />
              </div>
              <div className="field" style={{ margin: 0 }}>
                <label htmlFor="zdt-drain">旧机排空等待（秒）</label>
                <input
                  id="zdt-drain"
                  className="input tnum"
                  type="number"
                  min={0}
                  max={600}
                  value={drainSec}
                  onChange={(e) => setDrainSec(Number(e.target.value))}
                />
              </div>
            </div>
            <div style={{ display: 'grid', gridTemplateColumns: probeType === 'none' ? '1fr' : '1fr 110px', gap: 10 }}>
              <div className="field" style={{ margin: 0 }}>
                <label htmlFor="zdt-probe">业务就绪探活（代理推荐 TCP 端口）</label>
                <select
                  id="zdt-probe"
                  className="select"
                  value={probeType}
                  onChange={(e) =>
                    setProbeType(e.target.value as 'none' | 'tcp' | 'tls' | 'http' | 'https')
                  }
                >
                  <option value="none">不探测端口（仅确认开机与公网 IP）</option>
                  <option value="tcp">TCP 端口建连（Reality / VLESS / Trojan / sing-box）</option>
                  <option value="tls">TLS 握手校验（带 SNI）</option>
                  <option value="https">HTTPS 状态码校验</option>
                  <option value="http">HTTP 状态码校验</option>
                </select>
              </div>
              {probeType !== 'none' && (
                <div className="field" style={{ margin: 0 }}>
                  <label htmlFor="zdt-port">端口</label>
                  <input
                    id="zdt-port"
                    className="input tnum"
                    type="number"
                    min={1}
                    max={65535}
                    value={probePort}
                    onChange={(e) => setProbePort(Number(e.target.value))}
                  />
                </div>
              )}
            </div>
            {(probeType === 'http' || probeType === 'https') && (
              <div className="field" style={{ margin: 0 }}>
                <label htmlFor="zdt-path">健康检查路径</label>
                <input
                  id="zdt-path"
                  className="input"
                  value={probePath}
                  placeholder="/healthz"
                  onChange={(e) => setProbePath(e.target.value)}
                />
              </div>
            )}
            {(probeType === 'tls' || probeType === 'https') && (
              <Switch
                label="忽略自签名证书校验"
                checked={probeInsecure}
                onChange={setProbeInsecure}
              />
            )}
            <details style={{ fontSize: 12, color: 'var(--muted)' }}>
              <summary style={{ cursor: 'pointer', userSelect: 'none' }}>灰度影子域名（可选）</summary>
              <div className="field" style={{ marginTop: 8, marginBottom: 0 }}>
                <input
                  className="input"
                  value={canaryDomain}
                  placeholder="留空切主域名；填写已登记域名可先灰度验证"
                  onChange={(e) => setCanaryDomain(e.target.value)}
                />
              </div>
            </details>
          </div>
        )}
      </div>

      {error && (
        <div className="auth-error">
          <TriangleAlert size={14} />
          {error}
        </div>
      )}

      {picking !== null && (
        <ServerPicker
          servers={servers}
          owners={owners}
          currentKind="group"
          currentGroupId={group?.id || undefined}
          taken={
            new Set(
              rows
                .filter((row, index) => index !== picking && row.server_id)
                .map((row) => row.server_id),
            )
          }
          onClose={() => setPicking(null)}
          onKeepaliveCleared={onKeepaliveCleared}
          onPick={(server) => {
            const index = picking
            setRows((current) =>
              current.map((row, i) => (i === index ? { ...row, server_id: server.id } : row)),
            )
            setPicking(null)
            setError('')
          }}
        />
      )}
    </Modal>
  )
}
