import assert from 'node:assert/strict'
import test from 'node:test'

import { benchNote, benchUrl, canOpenBench, isCurrentBench } from './benchLinks.ts'

global.window = { location: { hostname: 'erp.acme.in', protocol: 'https:' } }

const current = 'main'

const bench = (fields = {}) => ({
  name: 'staging',
  port: 8001,
  domain: 'staging.acme.in',
  production: true,
  process_manager: 'systemd',
  reachable: true,
  admin_url: '',
  workload_running: true,
  admin_running: true,
  site_count: 2,
  ...fields,
})

test('current bench matches the session bench name', () => {
  assert.equal(isCurrentBench(bench({ name: 'main' }), current), true)
  assert.equal(isCurrentBench(bench(), current), false)
})

test('production benches always open, dev benches only while reachable', () => {
  assert.equal(canOpenBench(bench({ reachable: false }), current), true)
  assert.equal(canOpenBench(bench({ production: false, reachable: false }), current), false)
  assert.equal(canOpenBench(bench({ name: 'main' }), current), false)
})

test('bench url prefers the admin url', () => {
  assert.equal(benchUrl(bench({ admin_url: 'http://staging.acme.in' })), 'http://staging.acme.in')
  assert.equal(benchUrl(bench()), 'https://erp.acme.in:8001')
})

test('bench note shows sites, or why it cannot open', () => {
  assert.equal(benchNote(bench(), current), '2 sites')
  assert.equal(benchNote(bench({ site_count: 1 }), current), '1 site')
  assert.equal(benchNote(bench({ site_count: 0 }), current), 'No sites')
  assert.equal(benchNote(bench({ production: false, reachable: false }), current), 'Not running')
  assert.equal(
    benchNote(bench({ name: 'main', production: false, reachable: false }), current),
    '2 sites',
  )
})
