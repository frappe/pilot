import type { AccessRule } from '../types/vpn.ts'

export const FIELD_LABELS: Record<string, string> = { path: 'Path', method: 'HTTP method' }

export const OPERATOR_LABELS: Record<string, string> = {
  is: 'is',
  is_or_under: 'is or is under',
  matches: 'matches regex',
  is_not: 'is not',
}

export const ACCESS_LABELS: Record<string, string> = { everyone: 'Everyone', vpn: 'Only the VPN' }

/** Whether a rule still misses a value. The server checks everything else. */
export const isIncomplete = (rule: AccessRule) =>
  rule.conditions.some((condition) => !condition.value.trim())

export const ruleSummary = (rule: AccessRule) =>
  rule.conditions
    .map(({ field, operator, value }) => {
      const label = FIELD_LABELS[field] ?? field
      return `${label} ${OPERATOR_LABELS[operator] ?? operator} ${value || '…'}`
    })
    .join(', and ')

export const ruleName = (rule: AccessRule) => rule.name || ruleSummary(rule)
