<script setup lang="ts">
import { Button, ErrorMessage, FormControl, toast } from 'frappe-ui'
import { computed, ref } from 'vue'

import { settingsApi } from '@/api/settings'
import QueueTags from '@/components/settings/workers/QueueTags.vue'
import WorkerSection from '@/components/settings/workers/WorkerSection.vue'
import type { WorkerGroupSettings } from '@/types/settings'
import { errorMessage } from '@/utils/error'
import { unappliedSaveMessage } from '@/utils/settingsSave'
import {
  collapse,
  rejectedGroup,
  snapshot,
  toSettings,
  validateGroup,
  type WorkerGroupForm,
} from '@/utils/workerGroups'

interface RowError {
  id: number
  message: string
  // The edit the server rejected; the error clears once the form moves on from it.
  snapshot: string
}

const props = defineProps<{ liteMode: boolean }>()

// The saved groups; the form below holds the unsaved edits.
const saved = defineModel<WorkerGroupSettings[]>({ required: true })

const saving = ref(false)
const error = ref('')
const unapplied = ref('')
const rowError = ref<RowError>()
const groups = ref<WorkerGroupForm[]>([])
let nextId = 0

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

const edited = computed(() => groups.value.map(toSettings))
const dirty = computed(() => snapshot(edited.value) !== snapshot(baseline.value))

const activeRowError = computed(() => {
  return rowError.value?.snapshot === snapshot(edited.value) ? rowError.value : undefined
})

const groupErrors = computed(() => {
  return groups.value.map((group) => {
    const errors = validateGroup(group)
    const rejected = activeRowError.value?.id === group.id ? activeRowError.value.message : ''
    return { ...errors, queues: errors.queues || rejected }
  })
})

const invalid = computed(() => {
  return groupErrors.value.some((errors) => Object.values(errors).some(Boolean))
})

// Queues the bench already runs: the standard three plus every saved queue.
const knownQueues = computed(() => {
  return [
    ...new Set(['default', 'short', 'long', ...saved.value.flatMap((group) => group.queues || [])]),
  ]
})

const showSaveError = (message: string) => {
  const group = rejectedGroup(groups.value, message)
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
  unapplied.value = ''
  rowError.value = undefined
  const workers = edited.value
  try {
    const result = await settingsApi.update({ workers })
    saved.value = workers
    toast.success(result.restarted ? 'Saved & restarted' : 'Saved. Restart the bench to apply.')
  } catch (e) {
    unapplied.value = unappliedSaveMessage(e)
    if (unapplied.value) saved.value = workers
    else showSaveError(errorMessage(e, 'Failed to save.'))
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

    <ErrorMessage v-if="error || unapplied" :message="error || unapplied" class="mt-3" />
  </WorkerSection>
</template>
