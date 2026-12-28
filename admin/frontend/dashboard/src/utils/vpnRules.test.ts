import assert from 'node:assert/strict'
import test from 'node:test'
import type { AccessRule } from '../types/vpn.ts'
import { isIncomplete, ruleName, ruleSummary } from './vpnRules.ts'

const rule = (...values: string[]): AccessRule => ({
  name: '',
  access: 'everyone',
  enabled: true,
  conditions: values.map((value, index) =>
    index
      ? { field: 'method', operator: 'is', value }
      : { field: 'path', operator: 'is_or_under', value },
  ),
})

test('a summary names every condition, because all of them must match', () => {
  assert.equal(
    ruleSummary(rule('/shop', 'POST')),
    'Path is or is under /shop, and HTTP method is POST',
  )
})

test('a rule without a value is incomplete', () => {
  assert.equal(isIncomplete(rule('/shop')), false)
  assert.equal(isIncomplete(rule('  ')), true)
})

test('an unnamed rule goes by its summary', () => {
  assert.equal(ruleName(rule('/shop')), 'Path is or is under /shop')
})
