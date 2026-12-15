import { ref, shallowRef, watch, type Ref } from 'vue'

// One snapshot per mounted Analyzer, never shared across benches or sessions.
export function useDatabaseSize<T>(
  scope: Ref<string | null>,
  fetchSize: (site: string) => Promise<T>,
  describeError: (error: unknown) => string,
) {
  const size = shallowRef<T | null>(null)
  const loading = ref(false)
  const error = ref('')
  const pending = new Map<string, Promise<T>>()
  let snapshot: { site: string; time: number; value: T } | undefined
  let revision = 0

  async function load(force = false) {
    const site = scope.value
    const current = ++revision
    error.value = ''
    loading.value = false
    if (site === null) return
    if (!force && snapshot?.site === site && Date.now() - snapshot.time < 30_000) {
      size.value = snapshot.value
      return
    }
    if (snapshot?.site !== site) size.value = null
    loading.value = true
    try {
      let request = pending.get(site)
      if (!request) {
        request = fetchSize(site).finally(() => pending.delete(site))
        pending.set(site, request)
      }
      const value = await request
      if (current !== revision) return
      snapshot = { site, time: Date.now(), value }
      size.value = value
    } catch (caught) {
      if (current !== revision) return
      snapshot = undefined
      size.value = null
      error.value = describeError(caught)
    } finally {
      if (current === revision) loading.value = false
    }
  }

  watch(scope, () => load(), { immediate: true })
  return { size, loading, error, refresh: () => load(true) }
}
