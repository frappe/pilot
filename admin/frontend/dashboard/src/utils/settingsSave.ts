import { ApiError } from '../api/client.ts'

// The message for a save the server wrote but could not apply to the running services, else ''.
export const unappliedSaveMessage = (caught: unknown): string => {
  if (!(caught instanceof ApiError) || caught.details.saved !== true) return ''
  return `${caught.message} Restart the bench from Bench processes below to apply them.`
}
