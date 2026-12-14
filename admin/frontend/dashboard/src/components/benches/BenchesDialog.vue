<script setup lang="ts">
import {
  Badge,
  Button,
  Dialog,
  Dropdown,
  dialog,
  ErrorMessage,
  Skeleton,
  Spinner,
  TabButtons,
  TextInput,
  Tooltip,
} from 'frappe-ui'
import { computed, ref, watch } from 'vue'

import Table from '@/components/common/Table.vue'

import { loadSwitchBenches, useAppMenu } from '@/components/navigation/useAppMenu'
import { useBenches } from '@/composables/benches/useBenches'
import type { BenchResource } from '@/types/benches'
import { canOpenBench, isCurrentBench, openBench } from '@/utils/benchLinks'

const show = defineModel<boolean>({ default: false })

const { session, showNewBench, cloneBenchSource, showCloneBench } = useAppMenu()
const { benches, loading, controlLoading, error, load, control, drop } = useBenches()

const search = ref('')
const filter = ref('all')

const filters = [
  { label: 'All', value: 'all' },
  { label: 'Running', value: 'running' },
  { label: 'Stopped', value: 'stopped' },
]

const statuses = {
  running: { label: 'Running', dot: 'bg-surface-green-7' },
  admin: { label: 'Admin active', dot: 'bg-surface-blue-7' },
  stopped: { label: 'Stopped', dot: 'bg-surface-gray-5' },
}

const benchState = (bench: BenchResource) => {
  if (!bench.production) return bench.reachable ? 'running' : 'stopped'
  if (bench.workload_running !== false) return 'running'
  if (bench.admin_running !== false) return 'admin'

  return 'stopped'
}

const columns = [
  { label: 'Bench', key: 'name', class: 'w-2/5' },
  { label: 'Status', key: 'status', class: 'text-ink-gray-7' },
  { label: 'Mode', key: 'mode', class: 'text-ink-gray-6' },
  { label: 'Sites', key: 'sites', class: 'text-ink-gray-6' },
  { label: '', key: 'actions', class: 'w-10 text-right' },
]

const shown = computed(() => {
  const query = search.value.trim().toLowerCase()

  const matches = benches.value.filter((bench) => {
    const running = benchState(bench) === 'running'

    if (filter.value === 'running' && !running) return false
    if (filter.value === 'stopped' && running) return false

    return bench.name.toLowerCase().includes(query)
  })

  return matches.sort(
    (a, b) =>
      Number(isCurrentBench(b, session.benchName)) - Number(isCurrentBench(a, session.benchName)),
  )
})

const rows = computed(() =>
  shown.value.map((bench) => ({
    id: bench.name,
    name: bench.name,
    mode: bench.production ? 'Production' : 'Development',
    sites: bench.site_count ?? 0,
    bench,
  })),
)

const resetFilters = () => {
  search.value = ''
  filter.value = 'all'
}

const cloneBench = (bench: BenchResource) => {
  show.value = false
  cloneBenchSource.value = bench.name
  showCloneBench.value = true
}

const confirmDrop = (bench: BenchResource) => {
  dialog.danger({
    title: `Drop ${bench.name}`,
    message: 'Its services, nginx config, MariaDB instance and folder are deleted for good.',
    confirmLabel: 'Drop bench',
    onConfirm: async () => {
      if (!(await drop(bench.name))) throw new Error(error.value)
    },
  })
}

const confirmStop = (bench: BenchResource) => {
  dialog.danger({
    title: `Stop ${bench.name}`,
    message: 'Its sites go offline until you start it again.',
    confirmLabel: 'Stop bench',
    onConfirm: async () => {
      if (!(await control(bench.name, 'stop'))) throw new Error(error.value)
    },
  })
}

const benchActions = (bench: BenchResource) => {
  const current = isCurrentBench(bench, session.benchName)
  const running = bench.workload_running

  return [
    canOpenBench(bench, session.benchName)
      ? { label: 'Open', icon: 'lucide-external-link', onClick: () => openBench(bench) }
      : null,
    { label: 'Clone bench', icon: 'lucide-copy', onClick: () => cloneBench(bench) },
    bench.production && running !== true && !current
      ? { label: 'Start', icon: 'lucide-play', onClick: () => control(bench.name, 'start') }
      : null,
    bench.production && running !== false
      ? {
          label: 'Restart',
          icon: 'lucide-rotate-cw',
          onClick: () => control(bench.name, 'restart'),
        }
      : null,
    bench.production && running !== false && !current
      ? {
          label: 'Stop',
          icon: 'lucide-square',
          theme: 'red' as const,
          onClick: () => confirmStop(bench),
        }
      : null,
    !current && !bench.site_count
      ? {
          label: 'Drop bench',
          icon: 'lucide-trash-2',
          theme: 'red' as const,
          onClick: () => confirmDrop(bench),
        }
      : null,
  ].filter((action) => action !== null)
}

const newBench = () => {
  show.value = false
  showNewBench.value = true
}

watch(show, (open) => {
  if (open) {
    resetFilters()
    error.value = ''
    load()
  } else loadSwitchBenches()
})
</script>

<template>
  <Dialog v-model="show" title="Manage benches" size="2xl">
    <div class="flex flex-col gap-4">
      <div class="flex flex-wrap items-center gap-2">
        <TextInput v-model="search" placeholder="Search benches" autocomplete="off" class="w-56">
          <template #prefix>
            <span class="size-4 text-ink-gray-5 lucide-search" />
          </template>
        </TextInput>

        <TabButtons v-model="filter" :options="filters" />

        <Tooltip text="Refresh">
          <Button
            variant="ghost"
            icon="lucide-refresh-cw"
            label="Refresh"
            class="ml-auto"
            :loading="loading"
            @click="load"
          />
        </Tooltip>

        <Button variant="subtle" icon-left="lucide-plus" label="New bench" @click="newBench" />
      </div>

      <ErrorMessage v-if="error" :message="error" />

      <div v-if="loading && !benches.length" class="flex flex-col gap-4 p-2 h-72">
        <Skeleton v-for="row in 5" :key="row" class="rounded-4 w-full h-4" />
      </div>

      <div
        v-else-if="!shown.length"
        class="flex flex-col justify-center items-center gap-2 h-72 text-center"
      >
        <span class="mb-1 size-5 text-ink-gray-4 lucide-layers" />
        <p class="text-base-medium text-ink-gray-8">
          {{ benches.length ? 'No matching benches' : 'No benches yet' }}
        </p>

        <Button v-if="benches.length" variant="ghost" label="Clear filters" @click="resetFilters" />
      </div>

      <Table
        v-else
        :columns="columns"
        :rows="rows"
        height="h-72 [scrollbar-color:var(--outline-gray-3)_transparent]"
      >
        <template #name="{ row }">
          <div class="flex items-center gap-2 min-w-0">
            <span class="text-base-medium text-ink-gray-8 truncate">{{ row.name }}</span>

            <Badge
              v-if="isCurrentBench(row.bench, session.benchName)"
              theme="gray"
              size="sm"
              label="Current"
            />
          </div>
        </template>

        <template #status="{ row }">
          <div class="flex items-center gap-2">
            <span
              class="rounded-full size-2 shrink-0"
              :class="statuses[benchState(row.bench)].dot"
            />

            {{ statuses[benchState(row.bench)].label }}
          </div>
        </template>

        <template #actions="{ row }">
          <Spinner v-if="controlLoading === row.name" class="size-4 text-ink-gray-5" />

          <Dropdown
            v-else
            :options="benchActions(row.bench)"
            align="end"
            :button="{ variant: 'ghost', icon: 'lucide-ellipsis', label: 'Bench actions' }"
          />
        </template>
      </Table>
    </div>
  </Dialog>
</template>
