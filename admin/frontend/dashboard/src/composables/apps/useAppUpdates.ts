import { computed, ref } from 'vue'

import { appsApi } from '@/api/apps'
import { tasksApi } from '@/api/tasks'
import { isTaskActive } from '@/utils/taskFormat'

interface AppVersionUpdate {
  current: string
  target: string
  has_migrate_changes?: boolean
}

const updates = ref<Record<string, AppVersionUpdate>>({})
const checking = ref(false)
const checked = ref(false)

const POLL_INTERVAL_MS = 1500

let running: Promise<boolean> | null = null

const runCheck = async () => {
  checking.value = true
  try {
    const { task_id } = await appsApi.fetchUpdates()

    while (true) {
      await new Promise((resolve) => setTimeout(resolve, POLL_INTERVAL_MS))
      const task = await tasksApi.detail(task_id)

      if (isTaskActive(task)) continue
      if (task.status !== 'success') return false

      const output = await tasksApi.output(task_id)
      const lastLine = output.trimEnd().split(/\r?\n/).at(-1)

      updates.value = lastLine ? JSON.parse(lastLine) : {}
      return true
    }
  } catch {
    return false
  } finally {
    checking.value = false
    checked.value = true
  }
}

export const useAppUpdates = () => {
  const check = () => {
    running ??= runCheck().finally(() => (running = null))
    return running
  }

  const recheck = async () => {
    await running
    return check()
  }

  const appsWithUpdates = computed(() =>
    Object.keys(updates.value).filter((name) => updates.value[name]),
  )
  const updatesAvailable = computed(() => appsWithUpdates.value.length > 0)

  return {
    updates,
    updatesAvailable,
    appsWithUpdates,
    checking,
    checked,
    check,
    recheck,
  }
}
