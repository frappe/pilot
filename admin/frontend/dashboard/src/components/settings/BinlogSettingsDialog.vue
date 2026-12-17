<script setup lang="ts">
import { Button, Dialog, ErrorMessage, Spinner, Switch, TextInput } from 'frappe-ui'
import { computed, ref, watch } from 'vue'
import { useRouter } from 'vue-router'

import { databaseApi } from '@/api/database'
import type { DatabaseVariable } from '@/types/database'
import { errorMessage } from '@/utils/error'
import { openTaskDetailPage } from '@/utils/taskRoute'

interface BinlogField {
  name: string
  label: string
  description: string
  offNote: string
  icon: string
  unit: string
  scale: number
  fallback: number
  variable: DatabaseVariable | null
  draft: number | string
}

const visible = defineModel<boolean>({ required: true })

const router = useRouter()

const loading = ref(false)
const saving = ref(false)
const error = ref('')
const fields = ref<BinlogField[]>([])

const fieldSpecs = [
  {
    name: 'binlog_expire_logs_seconds',
    label: 'Retention',
    description: 'Purges older logs',
    offNote: 'Off, logs are kept',
    icon: 'lucide-calendar-clock',
    unit: 'days',
    scale: 86400,
    fallback: 7,
  },
  {
    name: 'max_binlog_total_size',
    label: 'Size limit',
    description: 'Caps total log size',
    offNote: 'Off, no size cap',
    icon: 'lucide-hard-drive',
    unit: 'GB',
    scale: 1024 ** 3,
    fallback: 10,
  },
]

const load = async () => {
  loading.value = true
  error.value = ''

  try {
    const snapshot = await databaseApi.configurations.list()

    fields.value = fieldSpecs.map((spec) => {
      const variable = snapshot.variables.find((item) => item.name === spec.name) ?? null
      const value = Number(variable?.value) || 0

      return { ...spec, variable, draft: Math.round(value / spec.scale) }
    })
  } catch (e) {
    error.value = errorMessage(e, 'Could not load binary log settings.')
  } finally {
    loading.value = false
  }
}

const fieldValue = (field: BinlogField) => Number(field.draft) * field.scale

const savedDraft = (field: BinlogField) => Math.round(Number(field.variable?.value) / field.scale)

const isOn = (field: BinlogField) =>
  Boolean(field.variable?.editable) && (field.draft === '' || Number(field.draft) !== 0)

const toggle = (field: BinlogField, on: boolean) => {
  field.draft = on ? savedDraft(field) || field.fallback : 0
}

const fieldError = (field: BinlogField) => {
  const draft = Number(field.draft)
  const max = field.variable?.max

  if (field.draft !== '' && draft === 0) return ''
  if (field.draft === '' || !Number.isInteger(draft) || draft < 1)
    return 'Enter a whole number above 0.'
  if (typeof max === 'number' && fieldValue(field) > max) {
    return `Up to ${Math.floor(max / field.scale)} ${field.unit}.`
  }

  return ''
}

const isUnchanged = (field: BinlogField) => fieldValue(field) === Number(field.variable?.value)

const fieldNote = (field: BinlogField) => {
  if (!field.variable?.supported) return 'Needs MariaDB 11.4 or later.'
  if (!field.variable.editable) return field.variable.reason || 'Read-only in Pilot.'
  if (!isOn(field)) return field.offNote

  return fieldError(field) || field.description
}

const isInvalid = (field: BinlogField) => isOn(field) && Boolean(fieldError(field))

const changed = computed(() =>
  fields.value.filter((field) => field.variable?.editable && !isUnchanged(field)),
)

const canSave = computed(
  () =>
    changed.value.length > 0 && changed.value.every((field) => !fieldError(field)) && !saving.value,
)

const save = async () => {
  if (!canSave.value) return

  saving.value = true
  error.value = ''

  try {
    const tasks = []

    for (const field of changed.value) {
      const random = globalThis.crypto?.randomUUID?.() || Math.random().toString(36).slice(2)

      tasks.push(
        await databaseApi.configurations.set(
          field.name,
          fieldValue(field),
          `database-config-${field.name}-${Date.now()}-${random}`,
        ),
      )
    }

    visible.value = false
    openTaskDetailPage(router, tasks[tasks.length - 1].task_id)
  } catch (e) {
    error.value = errorMessage(e, 'Could not update the binary log setting.')
  } finally {
    saving.value = false
  }
}

const viewLogs = () => {
  visible.value = false
  router.push('/database/analyzer/binlogs')
}

watch(visible, (value) => {
  if (value) load()
})
</script>

<template>
  <Dialog v-model="visible" title="Binary logs" size="md">
    <div v-if="loading" class="flex justify-center items-center h-28">
      <Spinner class="size-5 text-ink-gray-4" />
    </div>

    <div v-else class="divide-y divide-outline-alpha-gray-1">
      <div
        v-for="field in fields"
        :key="field.name"
        class="flex items-center gap-3 py-3 first:pt-0 last:pb-0"
      >
        <span class="flex justify-center items-center size-8 shrink-0 rounded-4 bg-surface-gray-2">
          <span :class="[field.icon, 'size-4 text-ink-gray-6']" aria-hidden="true" />
        </span>

        <div class="flex flex-col flex-1 gap-0.5 min-w-0">
          <span
            class="text-base-medium"
            :class="field.variable?.editable ? 'text-ink-gray-8' : 'text-ink-gray-5'"
          >
            {{ field.label }}
          </span>

          <span class="text-xs" :class="isInvalid(field) ? 'text-ink-red-5' : 'text-ink-gray-5'">
            {{ fieldNote(field) }}
          </span>
        </div>

        <TextInput
          v-model="field.draft"
          type="number"
          min="1"
          class="w-24 shrink-0"
          :disabled="!isOn(field) || saving"
          :aria-label="`${field.label} in ${field.unit}`"
          @keydown.enter="save"
        >
          <template #suffix>
            <span class="text-ink-gray-5 text-xs">{{ field.unit }}</span>
          </template>
        </TextInput>

        <Switch
          size="xs"
          :model-value="isOn(field)"
          :aria-label="`${field.label} on`"
          :disabled="!field.variable?.editable || saving"
          @update:model-value="toggle(field, $event)"
        />
      </div>
    </div>

    <ErrorMessage v-if="error" :message="error" class="mt-3" />

    <template #actions>
      <div class="flex justify-between items-center gap-2">
        <Button
          variant="ghost"
          icon-right="lucide-arrow-right"
          label="View and purge logs"
          @click="viewLogs"
        />

        <Button
          variant="solid"
          label="Save"
          :loading="saving"
          :disabled="!canSave && !saving"
          @click="save"
        />
      </div>
    </template>
  </Dialog>
</template>
