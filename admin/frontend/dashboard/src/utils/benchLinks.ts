import type { BenchResource } from '@/types/benches'

export const isCurrentBench = (bench: BenchResource, currentName: string) =>
  bench.name === currentName

export const canOpenBench = (bench: BenchResource, currentName: string) => {
  if (isCurrentBench(bench, currentName)) return false

  return bench.production || bench.reachable
}

export const benchUrl = (bench: BenchResource) => {
  if (bench.admin_url) return bench.admin_url

  return `${window.location.protocol}//${window.location.hostname}:${bench.port}`
}

export const openBench = (bench: BenchResource) => {
  window.open(benchUrl(bench), '_blank', 'noopener')
}

export const benchNote = (bench: BenchResource, currentName: string) => {
  if (!isCurrentBench(bench, currentName) && !canOpenBench(bench, currentName)) return 'Not running'
  if (!bench.site_count) return 'No sites'

  return bench.site_count === 1 ? '1 site' : `${bench.site_count} sites`
}
