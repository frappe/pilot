import assert from 'node:assert/strict'
import test from 'node:test'

import { safeRedirect } from './redirect.ts'

test('keeps a path on this origin', () => {
  assert.equal(safeRedirect('/sites/a.local?tab=logs#top'), '/sites/a.local?tab=logs#top')
})

test('falls back for anything that is not a plain path', () => {
  for (const value of [
    '//host.test',
    '/\\host.test',
    '/\t/host.test',
    '/\n/host.test',
    'https://host.test',
    '/login',
    null,
  ]) {
    assert.equal(safeRedirect(value), '/', JSON.stringify(value))
  }
})
