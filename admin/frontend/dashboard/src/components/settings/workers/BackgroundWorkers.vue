<script setup lang="ts">
import { Button, ErrorMessage, FormControl, toast } from 'frappe-ui'
import { computed, ref } from 'vue'

import { settingsApi } from '@/api/settings'
import QueueTags from '@/components/settings/workers/QueueTags.vue'
import WorkerSection from '@/components/settings/workers/WorkerSection.vue'
import type { WorkerGroupSettings } from '@/types/settings'
import { errorMessage } from '@/utils/error'

interface WorkerGroupForm {
  id: number
  queues: string[]
  count: number | string
  timeout: number | string
}

interface RowError {
  id: number
  message: string
  // The edit the server rejected; the error clears once the form moves on from it.
  snapshot: string
}

const props = defineProps<{ liteMode: boolean }>()

// The saved groups; the form below holds the unsaved edits.
const saved = defineModel<WorkerGroupSettings[]>({ required: true })

const QUEUE_NAME = /^[A-Za-z0-9_-]{1,64}$/

const saving = ref(false)
const error = ref('')
const rowError = ref<RowError>()
const groups = ref<WorkerGroupForm[]>([])
let nextId = 0

// Mirrors WorkerConfig.collapse: a blank timeout counts as Frappe's default.
const frappeDefaultTimeout = (queue: string) => (queue === 'long' ? 1500 : 300)

const effectiveTimeout = (group: WorkerGroupSettings) => {
  return group.timeout || Math.max(0, ...(group.queues || []).map(frappeDefaultTimeout))
}

const collapse = (groups: WorkerGroupSettings[]): WorkerGroupSettings[] => {
  const hasTimeout = groups.some((group) => group.timeout)
  return [
    {
      queues: [...new Set(groups.flatMap((group) => group.queues || []))],
      count: groups.reduce((total, group) => total + group.count, 0),
      timeout: hasTimeout ? Math.max(...groups.map(effectiveTimeout)) : null,
    },
  ]
}

// Lite mode runs one pool, so it shows the saved groups folded into one.
const baseline = computed(() => {
  return props.liteMode && saved.value.length ? collapse(saved.value) : saved.value
})

const toGroupForm = (group: WorkerGroupSettings): WorkerGroupForm => ({
  id: nextId++,
  queues: [...(group.queues || [])],
  count: group.count,
  timeout: group.timeout ?? '',
})

const discard = () => {
  groups.value = baseline.value.map(toGroupForm)
  error.value = ''
  rowError.value = undefined
}
discard()

const addGroup = () => {
  groups.value.push({ id: nextId++, queues: ['default'], count: 1, timeout: '' })
}

const removeGroup = (id: number) => {
  groups.value = groups.value.filter((group) => group.id !== id)
}

const isBlank = (value: number | string) => String(value ?? '').trim() === ''

const isPositiveInteger = (value: number | string) => {
  return Number.isInteger(Number(value)) && Number(value) >= 1
}

const toSettings = (group: WorkerGroupForm): WorkerGroupSettings => ({
  queues: group.queues,
  count: Number(group.count),
  timeout: isBlank(group.timeout) ? null : Number(group.timeout),
})

const snapshot = (groups: WorkerGroupSettings[]) => {
  return JSON.stringify(
    groups.map((group) => [group.queues || [], group.count, group.timeout ?? null]),
  )
}

const edited = computed(() => groups.value.map(toSettings))
const dirty = computed(() => snapshot(edited.value) !== snapshot(baseline.value))

const activeRowError = computed(() => {
  return rowError.value?.snapshot === snapshot(edited.value) ? rowError.value : undefined
})

const queuesError = (group: WorkerGroupForm) => {
  if (!group.queues.length) return 'Add at least one queue'
  if (!group.queues.every((queue) => QUEUE_NAME.test(queue))) {
    return 'Use up to 64 letters, numbers, - or _ in a queue name'
  }
  return activeRowError.value?.id === group.id ? activeRowError.value.message : ''
}

const validate = (group: WorkerGroupForm) => ({
  count: isPositiveInteger(group.count) ? '' : 'Enter at least 1',
  queues: queuesError(group),
  timeout: isBlank(group.timeout) || isPositiveInteger(group.timeout) ? '' : 'Enter at least 1',
})

const groupErrors = computed(() => groups.value.map(validate))
const invalid = computed(() => {
  return groupErrors.value.some((errors) => Object.values(errors).some(Boolean))
})

// Queues the bench already runs: the standard three plus every saved queue.
const knownQueues = computed(() => {
  return [
    ...new Set(['default', 'short', 'long', ...saved.value.flatMap((group) => group.queues || [])]),
  ]
})

// Frappe holds one timeout per queue; the server rejects the first group that gives a second one.
const conflictingGroup = (queue: string) => {
  const sharing = groups.value.filter(
    (group) => group.queues.includes(queue) && !isBlank(group.timeout),
  )
  return sharing.find((group) => Number(group.timeout) !== Number(sharing[0].timeout))
}

const rejectedGroup = (message: string) => {
  const index = message.match(/^workers\[(\d+)\]/)
  if (index) return groups.value[Number(index[1])]
  const queue = message.match(/^Queue '(.+)' has two timeouts/)
  return queue ? conflictingGroup(queue[1]) : undefined
}

const showSaveError = (message: string) => {
  const group = rejectedGroup(message)
  if (!group) {
    error.value = message
    return
  }
  rowError.value = { id: group.id, message, snapshot: snapshot(edited.value) }
}

const save = async () => {
  if (invalid.value || !dirty.value) return

  saving.value = true
  error.value = ''
  rowError.value = undefined
  try {
    const workers = edited.value
    const result = await settingsApi.update({ workers })
    saved.value = workers
    toast.success(result.restarted ? 'Saved & restarted' : 'Saved')
  } catch (e) {
    showSaveError(errorMessage(e, 'Failed to save.'))
  } finally {
    saving.value = false
  }
}

const note = computed(() => {
  if (activeRowError.value) return 'Fix 1 error to save'
  return error.value ? "Couldn't save" : ''
})
</script>

<template>
  <WorkerSection
    title="Background workers"
    description="Configure background worker groups and queues."
    :dirty="dirty"
    :saving="saving"
    :invalid="invalid"
    :note="note"
    :save-label="error ? 'Try again' : 'Save'"
    @discard="discard"
    @save="save"
  >
    <!-- Column headings show once; rows stack under them without repeating labels. -->
    <div v-if="groups.length" class="flex gap-3 mb-1.5 text-ink-gray-5 text-xs">
      <div class="w-16 sm:w-28 shrink-0">Workers <span class="text-ink-red-4">*</span></div>
      <div class="flex-1 min-w-0">Queues <span class="text-ink-red-4">*</span></div>
      <div class="w-20 sm:w-40 shrink-0">Timeout (s)</div>
      <div v-if="!liteMode" class="w-7 shrink-0" />
    </div>

    <div class="space-y-2">
      <div v-for="(group, index) in groups" :key="group.id" class="flex items-start gap-3">
        <FormControl
          v-model="group.count"
          class="w-16 sm:w-28 shrink-0"
          type="number"
          min="1"
          aria-label="Workers"
          :error="groupErrors[index].count"
          :disabled="saving"
        />

        <QueueTags
          v-model="group.queues"
          class="flex-1 min-w-0"
          :known="knownQueues"
          :error="groupErrors[index].queues"
          :disabled="saving"
        />

        <FormControl
          v-model="group.timeout"
          class="w-20 sm:w-40 shrink-0"
          type="number"
          min="1"
          aria-label="Timeout (s)"
          placeholder="Default"
          :error="groupErrors[index].timeout"
          :disabled="saving"
        />

        <Button
          v-if="!liteMode"
          icon="lucide-x"
          variant="ghost"
          label="Remove group"
          tooltip="Remove group"
          :disabled="saving || groups.length === 1"
          @click="removeGroup(group.id)"
        />
      </div>
    </div>

    <p v-if="liteMode" class="mt-2 text-ink-gray-6 text-p-sm">
      Lite mode runs one pool: the count is job threads in the bench process, shared by every queue,
      and the longest timeout applies to every queue.
    </p>

    <Button
      v-else
      class="mt-2"
      variant="ghost"
      icon-left="lucide-plus"
      label="Add group"
      :disabled="saving"
      @click="addGroup"
    />

    <ErrorMessage v-if="error" :message="error" class="mt-3" />
  </WorkerSection>
</template>
