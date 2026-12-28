<script setup lang="ts">
import { computed, ref, watch } from 'vue'
import { useRoute, useRouter } from 'vue-router'
import { Alert, Button, Checkbox, Dialog, ErrorMessage, Skeleton } from 'frappe-ui'

import AppIcon from '@/components/apps/AppIcon.vue'

import { updatesApi } from '@/api/updates'
import { useAppRegistry } from '@/composables/apps/useAppRegistry'
import { useAppUpdates } from '@/composables/apps/useAppUpdates'
import { errorMessage } from '@/utils/error'
import { needsMigrate } from '@/utils/updateFormat'

const open = defineModel<boolean>()
const route = useRoute()
const router = useRouter()

const { updates, appsWithUpdates, checking } = useAppUpdates()
const { titleMap, load: loadRegistry } = useAppRegistry()

const appNames = computed(() => {
  const names = [...appsWithUpdates.value]
  const frappeIndex = names.indexOf('frappe')
  if (frappeIndex > 0) {
    names.splice(frappeIndex, 1)
    names.unshift('frappe')
  }
  return names
})

const selected = ref(new Set<string>())

const updateLabel = computed(() => {
  const count = selected.value.size
  if (!count) return 'Update'
  if (count === appNames.value.length) return 'Update all'
  return count === 1 ? 'Update 1 app' : `Update ${count} apps`
})
const isMigrating = computed(() => needsMigrate(selected.value, updates.value))
const safeguard = ref(true)
const updating = ref(false)
const error = ref('')

watch(open, (isOpen) => {
  if (isOpen) loadRegistry()
})
watch(
  appNames,
  (names) => {
    selected.value = new Set(names)
  },
  { immediate: true },
)

const toggle = (name: string) => {
  const next = new Set(selected.value)
  next.has(name) ? next.delete(name) : next.add(name)
  selected.value = next
}

const allSelected = computed(() => selected.value.size === appNames.value.length)
const isCommit = (version = '') => /^[0-9a-f]{7,40}$/.test(version)
const shortVersion = (version = '') => (isCommit(version) ? version.slice(0, 7) : version)

const toggleAll = () => {
  selected.value =
    selected.value.size === appNames.value.length ? new Set() : new Set(appNames.value)
}

const runUpdate = async () => {
  if (!selected.value.size) return
  updating.value = true
  error.value = ''
  try {
    const res = await updatesApi.createUpdate({
      apps: [...selected.value],
      disable_safeguards: !safeguard.value,
    })
    open.value = false
    router.push({ name: 'UpdateDetail', params: { operationId: res.operation.id } })
  } catch (e) {
    error.value = errorMessage(e, 'Failed to start update.')
  } finally {
    updating.value = false
  }
}
</script>

<template>
  <Dialog v-model="open" title="Update apps" size="md">
    <div
      v-if="!checking && !appNames.length"
      class="flex flex-col items-center gap-1 py-8 text-center"
    >
      <span class="mb-3 size-6 text-ink-gray-4 lucide-circle-check" aria-hidden="true" />
      <p class="text-base-medium text-ink-gray-8">Bench is up to date</p>
      <p class="text-ink-gray-6 text-p-sm">Every app is on its latest version.</p>
    </div>

    <template v-else>
      <Alert
        v-if="route.name === 'SiteDetail'"
        class="mb-6"
        theme="amber"
        title="Updates every site on this bench"
      />

      <div class="items-center gap-x-3 grid grid-cols-[auto_auto_1fr_auto_auto] -mt-3 -mb-4">
        <label
          class="items-center grid grid-cols-subgrid col-span-full border-b border-outline-gray-1.5 h-10 text-ink-gray-6 text-sm cursor-pointer"
        >
          <Skeleton v-if="checking" class="rounded-1 size-3.5" />

          <Checkbox
            v-else
            :model-value="allSelected"
            :indeterminate="selected.size > 0 && !allSelected"
            aria-label="Select all"
            @update:model-value="toggleAll"
          />

          <Skeleton v-if="checking" class="col-span-2 rounded-1 w-24 h-3" />
          <span v-else class="col-span-2 tabular-nums">
            {{ selected.size }}
            of {{ appNames.length }} selected
          </span>

          <span class="col-span-2">Version</span>
        </label>

        <div class="items-center grid grid-cols-subgrid col-span-full max-h-80 overflow-y-auto">
          <template v-if="checking">
            <div v-for="row in 4" :key="row" class="flex items-center gap-3 col-span-full h-10">
              <Skeleton class="rounded-1 size-3.5" />
              <Skeleton class="rounded-2 size-5" />
              <Skeleton class="rounded-1 w-24 h-3" />
              <Skeleton class="ml-auto rounded-1 w-28 h-3" />
            </div>
          </template>

          <label
            v-for="name in appNames"
            v-show="!checking"
            :key="name"
            class="group items-center grid grid-cols-subgrid col-span-full h-10 text-sm tabular-nums cursor-pointer"
          >
            <Checkbox :model-value="selected.has(name)" @update:model-value="toggle(name)" />
            <AppIcon :name="name" size="sm" />

            <span
              class="text-ink-gray-8 group-hover:text-ink-gray-9 text-base truncate transition-colors duration-150"
            >
              {{ titleMap[name] || name }}
            </span>

            <span class="text-ink-gray-6">
              {{ shortVersion(updates[name]?.current) }}
            </span>
            <span class="flex items-center gap-1.5 -ml-1.5 text-ink-gray-8">
              <span class="size-3.5 text-ink-gray-4 lucide-arrow-right" aria-hidden="true" />
              {{ shortVersion(updates[name]?.target) }}
            </span>
          </label>
        </div>
      </div>
    </template>

    <ErrorMessage v-if="error" class="mt-4" :message="error" />

    <template #actions>
      <div class="flex items-center gap-2">
        <Checkbox v-if="isMigrating" v-model="safeguard" label="Backup sites" />

        <Button class="ml-auto" variant="subtle" @click="open = false">
          {{ appNames.length || checking ? 'Cancel' : 'Close' }}
        </Button>

        <Button
          v-if="appNames.length || checking"
          variant="solid"
          :label="updateLabel"
          :loading="updating"
          :disabled="!selected.size"
          @click="runUpdate"
        />
      </div>
    </template>
  </Dialog>
</template>
