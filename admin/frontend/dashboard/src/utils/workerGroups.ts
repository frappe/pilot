import type { WorkerGroupSettings } from '../types/settings'

export interface WorkerGroupForm {
  id: number
  queues: string[]
  count: number | string
  timeout: number | string
}

const QUEUE_NAME = /^[A-Za-z0-9_-]{1,64}$/

export const isBlank = (value: number | string) => String(value ?? '').trim() === ''

export const isPositiveInteger = (value: number | string) => {
  return !isBlank(value) && Number.isInteger(Number(value)) && Number(value) >= 1
}

// Mirrors WorkerConfig.collapse: a blank timeout counts as Frappe's default.
const frappeDefaultTimeout = (queue: string) => (queue === 'long' ? 1500 : 300)

const effectiveTimeout = (group: WorkerGroupSettings) => {
  return group.timeout || Math.max(0, ...(group.queues || []).map(frappeDefaultTimeout))
}

// Lite mode runs one pool, so its groups fold into one.
export const collapse = (groups: WorkerGroupSettings[]): WorkerGroupSettings[] => {
  const hasTimeout = groups.some((group) => group.timeout)
  return [
    {
      queues: [...new Set(groups.flatMap((group) => group.queues || []))],
      count: groups.reduce((total, group) => total + group.count, 0),
      timeout: hasTimeout ? Math.max(...groups.map(effectiveTimeout)) : null,
    },
  ]
}

export const toSettings = (group: WorkerGroupForm): WorkerGroupSettings => ({
  queues: group.queues,
  count: Number(group.count),
  timeout: isBlank(group.timeout) ? null : Number(group.timeout),
})

// One string per set of groups, to tell whether the form differs from what is saved.
export const snapshot = (groups: WorkerGroupSettings[]) => {
  return JSON.stringify(
    groups.map((group) => [group.queues || [], group.count, group.timeout ?? null]),
  )
}

export const queuesError = (queues: string[]) => {
  if (!queues.length) return 'Add at least one queue'
  if (!queues.every((queue) => QUEUE_NAME.test(queue))) {
    return 'Use up to 64 letters, numbers, - or _ in a queue name'
  }
  return ''
}

export const validateGroup = (group: WorkerGroupForm) => ({
  count: isPositiveInteger(group.count) ? '' : 'Enter at least 1',
  queues: queuesError(group.queues),
  timeout: isBlank(group.timeout) || isPositiveInteger(group.timeout) ? '' : 'Enter at least 1',
})

// Frappe holds one timeout per queue; the server rejects the first group that gives a second one.
const conflictingGroup = (groups: WorkerGroupForm[], queue: string) => {
  const sharing = groups.filter((group) => group.queues.includes(queue) && !isBlank(group.timeout))
  return sharing.find((group) => Number(group.timeout) !== Number(sharing[0].timeout))
}

// The group a save error from the server is about, if it names one.
export const rejectedGroup = (groups: WorkerGroupForm[], message: string) => {
  const index = message.match(/^workers\[(\d+)\]/)
  if (index) return groups[Number(index[1])]
  const queue = message.match(/^Queue '(.+)' has two timeouts/)
  return queue ? conflictingGroup(groups, queue[1]) : undefined
}
