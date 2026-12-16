import type { Server } from '../types'

export type DrawerTab = 'cdt' | 'probe'

/**
 * 通用「流量分析」入口默认选中的实例：
 * 1. 优先当前列表里「运行中且当班」的实例
 * 2. 其次当前列表里第一台「运行中」实例（多台在线时优先探针在线）
 * 3. 若当前筛选列表无运行中实例，再从全量列表按同规则回退
 * 4. 全部停机时回退至列表首台
 */
export function pickDefaultAnalysisServer(
  primary: Server[],
  fallback: Server[] = primary,
  isDuty?: (server: Server) => boolean,
): Server | null {
  const findRunning = (list: Server[]): Server | undefined => {
    const running = list.filter((s) => s.instance_status === 'Running')
    if (running.length === 0) return undefined
    if (isDuty) {
      const duty = running.find(isDuty)
      if (duty) return duty
    }
    const managedDuty = running.find((s) => Boolean(s.managed?.duty))
    if (managedDuty) return managedDuty
    const probeOnline = running.find((s) => Boolean(s.probe?.online))
    return probeOnline ?? running[0]
  }
  const findFallbackDuty = (list: Server[]): Server | undefined => {
    if (isDuty) {
      const duty = list.find(isDuty)
      if (duty) return duty
    }
    return list.find((s) => Boolean(s.managed?.duty))
  }
  return (
    findRunning(primary) ??
    findRunning(fallback) ??
    findFallbackDuty(primary) ??
    findFallbackDuty(fallback) ??
    primary[0] ??
    fallback[0] ??
    null
  )
}
