// Browsers read a backslash as `/` and drop control characters, so neither belongs in a path.
const NOT_IN_PATH = /[\\\p{Cc}]/u

export const safeRedirect = (value: unknown, fallback = '/') => {
  return typeof value === 'string' &&
    value.startsWith('/') &&
    !value.startsWith('//') &&
    !value.startsWith('/login') &&
    !NOT_IN_PATH.test(value)
    ? value
    : fallback
}
