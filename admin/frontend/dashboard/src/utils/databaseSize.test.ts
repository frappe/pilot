import test from 'node:test'
import assert from 'node:assert/strict'
import { ref } from 'vue'
import { useDatabaseSize } from './databaseSize.ts'

const flush = () => new Promise<void>((resolve) => setImmediate(resolve))

test('does not scan hidden tabs, caches the visible scope briefly and supports refresh', async (t) => {
  t.mock.timers.enable({ apis: ['Date'], now: 1 })
  let calls = 0
  const scope = ref<string | null>(null)
  const state = useDatabaseSize(scope, async () => ++calls, String)
  assert.equal(calls, 0)
  scope.value = ''
  await flush()
  assert.equal(state.size.value, 1)
  scope.value = null
  await flush()
  scope.value = ''
  await flush()
  assert.equal(calls, 1)
  await state.refresh()
  assert.equal(state.size.value, 2)
  scope.value = null
  await flush()
  t.mock.timers.tick(30_001)
  scope.value = ''
  await flush()
  assert.equal(state.size.value, 3)
})

test('shares a pending scan and discards a late response from another site', async () => {
  const scope = ref('a')
  const calls: string[] = []
  const a = Promise.withResolvers<string>()
  const state = useDatabaseSize(scope, async (site) => {
    calls.push(site)
    return site === 'a' ? a.promise : site
  }, String)
  const refresh = state.refresh()
  scope.value = 'b'
  await flush()
  a.resolve('a')
  await refresh
  assert.deepEqual(calls, ['a', 'b'])
  assert.equal(state.size.value, 'b')
  assert.equal(state.loading.value, false)
})

test('allows retry after a failed scan', async () => {
  let failed = false
  const state = useDatabaseSize(ref('a'), async () => {
    if (!failed) {
      failed = true
      throw new Error('unavailable')
    }
    return 1
  }, String)
  await flush()
  assert.match(state.error.value, /unavailable/)
  await state.refresh()
  assert.equal(state.error.value, '')
  assert.equal(state.size.value, 1)
})
