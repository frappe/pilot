import assert from 'node:assert/strict'
import test from 'node:test'

import {
  collapse,
  rejectedGroup,
  snapshot,
  toSettings,
  validateGroup,
  type WorkerGroupForm,
} from './workerGroups.ts'

const group = (id: number, queues: string[], count: number | string, timeout: number | string = '') => {
  return { id, queues, count, timeout } satisfies WorkerGroupForm
}

test('lite mode folds the groups into one pool', () => {
  const folded = collapse([
    { queues: ['default', 'short'], count: 2, timeout: null },
    { queues: ['long', 'short'], count: 1, timeout: 900 },
  ])

  // The first group has no timeout, so it counts as Frappe's 300 seconds.
  assert.deepEqual(folded, [{ queues: ['default', 'short', 'long'], count: 3, timeout: 900 }])
})

test('a folded pool has no timeout when no group sets one', () => {
  const folded = collapse([
    { queues: ['default'], count: 1, timeout: null },
    { queues: ['long'], count: 1, timeout: null },
  ])

  assert.equal(folded[0].timeout, null)
})

test('a folded pool keeps the default of the long queue over a shorter timeout', () => {
  const folded = collapse([
    { queues: ['long'], count: 1, timeout: null },
    { queues: ['short'], count: 1, timeout: 600 },
  ])

  assert.equal(folded[0].timeout, 1500)
})

test('a form group becomes the settings the API takes', () => {
  assert.deepEqual(toSettings(group(1, ['default'], '3', '')), {
    queues: ['default'],
    count: 3,
    timeout: null,
  })
  assert.equal(toSettings(group(1, ['long'], 1, '900')).timeout, 900)
})

test('the snapshot changes only when the saved values would', () => {
  const saved = [{ queues: ['default'], count: 2, timeout: null }]

  assert.equal(snapshot([toSettings(group(7, ['default'], '2'))]), snapshot(saved))
  assert.notEqual(snapshot([toSettings(group(7, ['default'], 3))]), snapshot(saved))
  assert.notEqual(snapshot([toSettings(group(7, ['default', 'short'], 2))]), snapshot(saved))
})

test('a group needs a worker count, a queue and a whole timeout', () => {
  assert.deepEqual(validateGroup(group(1, ['default'], 1)), { count: '', queues: '', timeout: '' })
  assert.equal(validateGroup(group(1, ['default'], 0)).count, 'Enter at least 1')
  assert.equal(validateGroup(group(1, ['default'], '')).count, 'Enter at least 1')
  assert.equal(validateGroup(group(1, [], 1)).queues, 'Add at least one queue')
  assert.equal(validateGroup(group(1, ['default'], 1, 1.5)).timeout, 'Enter at least 1')
})

test('a queue name the server would refuse is caught in the form', () => {
  assert.match(validateGroup(group(1, ['my queue'], 1)).queues, /letters, numbers/)
  assert.match(validateGroup(group(1, ['x'.repeat(65)], 1)).queues, /letters, numbers/)
  assert.equal(validateGroup(group(1, ['guard-review_2'], 1)).queues, '')
})

test('a timeout conflict points at the group that gives the second timeout', () => {
  const groups = [
    group(1, ['default', 'long'], 2, 600),
    group(2, ['long'], 1, 600),
    group(3, ['long', 'short'], 1, 900),
  ]

  const rejected = rejectedGroup(groups, "Queue 'long' has two timeouts: 600 and 900 seconds.")

  assert.equal(rejected?.id, 3)
})

test('a server error that names a group by position points at it', () => {
  const groups = [group(1, ['default'], 1), group(2, ['long'], 1)]

  assert.equal(rejectedGroup(groups, "workers[1].count must be a positive integer, got '0'.")?.id, 2)
})

test('a server error about nothing in the form points at no group', () => {
  const groups = [group(1, ['default'], 1)]

  assert.equal(rejectedGroup(groups, 'Could not write bench.toml.'), undefined)
  assert.equal(rejectedGroup(groups, "Queue 'long' has two timeouts: 600 and 900 seconds."), undefined)
})
