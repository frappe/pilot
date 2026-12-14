<script setup lang="ts">
import { Badge, Button, Dialog, ErrorMessage, Skeleton, Switch, toast } from 'frappe-ui'
import { computed, onMounted, ref } from 'vue'
import { cliUpdatesApi } from '@/api/settings'
import { tasksApi } from '@/api/tasks'
import CopyBtn from '@/components/common/CopyBtn.vue'
import PilotLogo from '@/components/icons/Pilot.vue'
import type { TaskPayload } from '@/types/tasks'
import { errorMessage } from '@/utils/error'
import { isTaskActive } from '@/utils/taskFormat'

defineProps<{ platform?: string }>()

const DEV_COMMANDS = 'git pull\npilot admin build\npilot admin upgrade'

const POLL_INTERVAL_MS = 1500

const loading = ref(true)
const status = ref<{
  current_version: string
  is_dev: boolean
  restarts_admin?: boolean
  auto_update?: boolean
}>({
  current_version: '',
  is_dev: true,
})
const latestVersion = ref<string | null>(null)
const checking = ref(false)
const updating = ref(false)
const log = ref('')
const versionError = ref<string | null>(null)
const dialogError = ref<string | null>(null)
const dialogOpen = ref(false)

const isDev = computed(() => status.value.is_dev || !status.value.current_version)
const versionLabel = computed(() => (isDev.value ? 'Development' : status.value.current_version))
const updateAvailable = computed(
  () => Boolean(latestVersion.value) && latestVersion.value !== status.value.current_version,
)

const loadStatus = async () => {
  try {
    status.value = await cliUpdatesApi.status()
  } catch {
    versionError.value = 'Could not load version information.'
  } finally {
    loading.value = false
  }
}

const check = async () => {
  if (checking.value) return
  dialogError.value = null
  log.value = ''
  if (isDev.value) {
    dialogOpen.value = true
    return
  }

  checking.value = true
  versionError.value = null
  try {
    const result = await cliUpdatesApi.check()
    const latest = 'latest_version' in result ? result.latest_version : null

    status.value = { ...status.value, ...result }
    latestVersion.value = latest
    if (latest && latest !== status.value.current_version) {
      dialogOpen.value = true
    } else {
      toast.info(`${status.value.current_version} (latest)`, {
        description: "You're on the latest version.",
        duration: 5000,
      })
    }
  } catch {
    versionError.value = 'Could not check for updates.'
  } finally {
    checking.value = false
  }
}

const pollTask = async (taskId: string) => {
  // The admin service restarts mid-update, so detail requests fail transiently.
  // Give it a bounded window to come back before declaring the update lost.
  const MAX_CONSECUTIVE_FAILURES = 40 // ~60s at POLL_INTERVAL_MS
  let failures = 0
  while (true) {
    await new Promise((resolve) => setTimeout(resolve, POLL_INTERVAL_MS))
    let task: TaskPayload
    try {
      task = await tasksApi.detail(taskId)
      failures = 0
    } catch {
      failures += 1
      if (failures >= MAX_CONSECUTIVE_FAILURES) {
        dialogError.value =
          'Lost contact with the admin service after the update. Check the Tasks view.'
        return
      }
      continue
    }
    log.value = (await tasksApi.output(taskId)) || log.value
    if (isTaskActive(task)) continue
    if (task.status !== 'success') {
      dialogError.value = 'Update did not complete successfully.'
      return
    }
    const restartsAdmin = status.value.restarts_admin !== false
    status.value = await cliUpdatesApi.status().catch(() => status.value)
    latestVersion.value = null
    dialogOpen.value = false
    toast.success('Updated successfully', {
      description: restartsAdmin
        ? undefined
        : 'Stop pilot start and run it again to use the new version.',
    })
    return
  }
}

const update = async () => {
  if (updating.value) return
  updating.value = true
  dialogError.value = null
  log.value = ''
  try {
    const { task_id } = await cliUpdatesApi.install()
    await pollTask(task_id)
  } catch (caught) {
    dialogError.value = errorMessage(caught, 'Update failed. Check the Tasks view for details.')
  } finally {
    updating.value = false
  }
}

const outputOpen = ref(false)

type StepState = 'idle' | 'running' | 'waiting' | 'failed'

const tileTone: Record<StepState, string> = {
  idle: 'bg-surface-gray-2 text-ink-gray-6',
  running: 'bg-surface-gray-2 text-ink-gray-8 status-ring',
  waiting: 'border border-outline-gray-2 text-ink-gray-4',
  failed: 'border border-outline-red-2 bg-surface-red-1 text-ink-red-5',
}

const panelTitle = computed(() => {
  if (isDev.value) return 'Update from a terminal'
  if (updating.value) return `Updating to ${latestVersion.value}`

  return 'Update available'
})

const flowSteps = computed(() => {
  const failed = Boolean(dialogError.value)
  const restarts = status.value.restarts_admin !== false
  const lastLine = log.value.trim().split('\n').at(-1) || 'Starting'
  const states: StepState[] = failed
    ? ['failed', 'waiting']
    : updating.value
      ? ['running', 'waiting']
      : ['idle', 'idle']
  const idleDetail = restarts ? 'Benches keep running' : 'Stop it and run it again yourself'

  return [
    {
      label: 'Update Pilot',
      icon: 'lucide-git-branch',
      state: states[0],
      detail: failed
        ? dialogError.value
        : updating.value
          ? lastLine
          : `${status.value.current_version} → ${latestVersion.value}`,
    },
    {
      label: restarts ? 'Restart admin services' : 'Restart pilot start',
      icon: restarts ? 'lucide-refresh-cw' : 'lucide-terminal',
      state: states[1],
      detail: failed ? 'Skipped' : updating.value ? 'Waiting' : idleDetail,
    },
  ]
})

const savingAutoUpdate = ref(false)
const autoUpdateError = ref('')

const toggleAutoUpdate = async (enabled: boolean) => {
  if (savingAutoUpdate.value) return
  savingAutoUpdate.value = true
  autoUpdateError.value = ''
  try {
    const result = await cliUpdatesApi.autoUpdate(enabled)
    status.value.auto_update = result.auto_update
  } catch (error) {
    autoUpdateError.value = errorMessage(error, 'Could not save automatic updates.')
  } finally {
    savingAutoUpdate.value = false
  }
}

onMounted(loadStatus)

onMounted(loadStatus)
</script>

<template>
  <div class="flex flex-wrap items-center gap-3.5">
    <PilotLogo class="size-11 shrink-0" />

    <div class="flex flex-col flex-1 gap-1.5 min-w-0">
      <div class="flex items-center gap-2">
        <p class="text-lg-semibold text-ink-gray-8">Pilot</p>
        <Badge v-if="!loading" :label="versionLabel" />
      </div>

      <p v-if="platform" class="text-ink-gray-5 text-sm truncate">Running on {{ platform }}</p>
      <Skeleton v-else class="rounded-1 w-44 h-3" />
    </div>

    <Button
      class="max-sm:w-full shrink-0"
      label="Check for updates"
      :loading="checking"
      @click="check"
    />
  </div>

  <ErrorMessage v-if="versionError" :message="versionError" />

  <Switch
    v-if="status.current_version"
    class="mt-5 py-2.5 border-y border-outline-alpha-gray-1"
    :model-value="!isDev && (status.auto_update ?? false)"
    :disabled="isDev || savingAutoUpdate || updating"
    :error="autoUpdateError"
    @update:model-value="toggleAutoUpdate"
  >
    <template #label>
      <span class="block text-base-medium text-ink-gray-8">Automatic updates</span>

      <span class="block mt-1 text-ink-gray-6 text-p-sm">
        {{ isDev ? 'Unavailable for development installs.' : 'Checks daily at 12:00 AM UTC.' }}
      </span>
    </template>
  </Switch>

  <Dialog v-model="dialogOpen" :title="panelTitle" size="md">
    <div
      v-if="isDev"
      class="relative bg-surface-gray-1 py-2.5 border border-outline-gray-1 rounded-6"
    >
      <p
        v-for="command in DEV_COMMANDS.split('\n')"
        :key="command"
        class="before:mr-2.5 px-3.5 py-1 font-mono text-ink-gray-8 text-sm before:text-ink-gray-4 before:content-['$']"
      >
        {{ command }}
      </p>

      <CopyBtn
        :text="DEV_COMMANDS.replaceAll('\n', ' && ')"
        class="top-3 right-3 absolute text-ink-gray-5 hover:text-ink-gray-8 transition-colors"
      />
    </div>

    <ol v-else>
      <li
        v-for="(step, index) in flowSteps"
        :key="step.label"
        class="relative gap-x-3 grid grid-cols-[36px_minmax(0,1fr)] pb-8 last:pb-0 step-thread step-thread-open"
      >
        <span
          class="relative place-items-center grid rounded-5 size-9"
          :class="tileTone[step.state]"
        >
          <span class="size-4" :class="step.icon" aria-hidden="true" />
        </span>

        <div class="min-w-0">
          <div class="flex justify-between items-center gap-2 min-h-9">
            <span class="min-w-0">
              <span
                class="block text-base-medium truncate"
                :class="step.state === 'waiting' ? 'text-ink-gray-5' : 'text-ink-gray-8'"
              >
                {{ step.label }}
              </span>

              <span
                class="block text-sm tabular-nums truncate"
                :class="step.state === 'failed' ? 'text-ink-red-5' : 'text-ink-gray-5'"
              >
                {{ step.detail }}
              </span>
            </span>

            <Button
              v-if="index === 0 && log"
              class="transition-transform duration-150"
              :class="outputOpen && 'rotate-180'"
              variant="ghost"
              size="sm"
              icon="lucide-chevron-down"
              aria-label="Toggle output"
              @click="outputOpen = !outputOpen"
            />
          </div>

          <pre
            v-if="index === 0 && log && outputOpen"
            class="bg-surface-gray-2 mt-2 p-2.5 rounded-4 max-h-40 overflow-auto font-mono text-ink-gray-7 text-sm leading-6 whitespace-pre-wrap"
          >{{ log }}</pre>
        </div>
      </li>
    </ol>

    <template #actions>
      <div class="flex justify-end gap-2">
        <Button variant="ghost" :disabled="updating" @click="dialogOpen = false">
          {{ isDev ? 'Close' : 'Later' }}
        </Button>

        <Button
          v-if="!isDev && updateAvailable"
          variant="solid"
          :loading="updating"
          @click="update"
        >
          Update to {{ latestVersion }}
        </Button>
      </div>
    </template>
  </Dialog>
</template>
