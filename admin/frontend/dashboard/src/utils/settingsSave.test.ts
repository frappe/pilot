import assert from 'node:assert/strict'
import test from 'node:test'

import { ApiError, unwrap } from '../api/client.ts'
import { unappliedSaveMessage } from './settingsSave.ts'

test('a save the server wrote but could not apply says how to apply it', async () => {
  const body = {
    error: {
      code: 'service_restart_failed',
      message: 'Settings were saved, but running services could not be restarted.',
      details: { saved: true },
    },
  }

  const caught = await unwrap(Promise.resolve(body)).catch((error: unknown) => error)

  assert.equal(
    unappliedSaveMessage(caught),
    'Settings were saved, but running services could not be restarted. Restart the bench from Bench processes below to apply them.',
  )
})

test('a save the server refused is not reported as saved', () => {
  assert.equal(unappliedSaveMessage(new ApiError('gunicorn.threads must be a positive integer.')), '')
  assert.equal(unappliedSaveMessage(new Error('Request timed out')), '')
})
