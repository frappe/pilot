import assert from 'node:assert/strict'
import test from 'node:test'
import { parsePorts } from './vpnPorts.ts'

test('ports come from commas, spaces and lines', () => {
  assert.deepEqual(parsePorts(' 22,80  443,\n3310 '), [22, 80, 443, 3310])
  assert.deepEqual(parsePorts(' '), [])
})

test('an entry that is not a port stays readable for the error of the server', () => {
  assert.deepEqual(parsePorts('443, ssh, 80-90, 1.5'), [443, 'ssh', '80-90', '1.5'])
})
