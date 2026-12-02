<script setup lang="ts">
import { ErrorMessage, FormControl, toast } from 'frappe-ui'
import { computed, ref } from 'vue'

import { settingsApi } from '@/api/settings'
import WorkerSection from '@/components/settings/workers/WorkerSection.vue'
import type { GunicornSettings } from '@/types/settings'
import { errorMessage } from '@/utils/error'
import { unappliedSaveMessage } from '@/utils/settingsSave'
import { isBlank, isPositiveInteger } from '@/utils/workerGroups'

// The saved settings; the form below holds the unsaved edits.
const settings = defineModel<GunicornSettings>({ required: true })

const saving = ref(false)
const error = ref('')
const unapplied = ref('')
const workers = ref<number | string>('')
const threads = ref<number | string>('')
const timeout = ref<number | string>('')

const discard = () => {
  workers.value = settings.value.workers ?? ''
  threads.value = settings.value.threads
  timeout.value = settings.value.timeout
  error.value = ''
}
discard()

const workersError = computed(() => {
  return isBlank(workers.value) || isPositiveInteger(workers.value) ? '' : 'Enter at least 1'
})
const threadsError = computed(() => (isPositiveInteger(threads.value) ? '' : 'Enter at least 1'))
const timeoutError = computed(() => (isPositiveInteger(timeout.value) ? '' : 'Enter at least 1'))
const invalid = computed(() => Boolean(workersError.value || threadsError.value || timeoutError.value))

const edited = computed(() => ({
  workers: isBlank(workers.value) ? null : Number(workers.value),
  threads: Number(threads.value),
  timeout: Number(timeout.value),
}))

const dirty = computed(() => {
  return (
    edited.value.workers !== settings.value.workers ||
    edited.value.threads !== settings.value.threads ||
    edited.value.timeout !== settings.value.timeout
  )
})

const save = async () => {
  if (invalid.value || !dirty.value) return

  saving.value = true
  error.value = ''
  unapplied.value = ''
  const gunicorn = edited.value
  try {
    const result = await settingsApi.update({ gunicorn })
    settings.value = { ...settings.value, ...gunicorn }
    toast.success(result.restarted ? 'Saved & restarted' : 'Saved. Restart the bench to apply.')
  } catch (e) {
    unapplied.value = unappliedSaveMessage(e)
    if (unapplied.value) settings.value = { ...settings.value, ...gunicorn }
    else error.value = errorMessage(e, 'Failed to save.')
  } finally {
    saving.value = false
  }
}
</script>

<template>
  <WorkerSection
    title="Web workers"
    description="Gunicorn processes that serve requests. Leave workers blank for one per CPU."
    :dirty="dirty"
    :saving="saving"
    :invalid="invalid"
    :note="error ? 'Couldn\'t save' : ''"
    :save-label="error ? 'Try again' : 'Save'"
    @discard="discard"
    @save="save"
  >
    <div class="items-start gap-3 grid sm:grid-cols-3">
      <FormControl
        v-model="workers"
        type="number"
        min="1"
        label="Workers"
        :placeholder="`Auto (${settings.default_workers})`"
        :error="workersError"
        :disabled="saving"
      />

      <FormControl
        v-model="threads"
        type="number"
        min="1"
        label="Threads per worker"
        required
        :error="threadsError"
        :disabled="saving"
      />

      <FormControl
        v-model="timeout"
        type="number"
        min="1"
        label="Timeout (seconds)"
        required
        :error="timeoutError"
        :disabled="saving"
      />
    </div>

    <ErrorMessage v-if="error || unapplied" :message="error || unapplied" class="mt-3" />
  </WorkerSection>
</template>
