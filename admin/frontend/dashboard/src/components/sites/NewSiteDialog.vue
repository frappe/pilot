<script setup lang="ts">
<<<<<<< HEAD
import { nextTick, ref, watch } from 'vue'
import { Button, Checkbox, Dialog, ErrorMessage, Select, Spinner, TextInput } from 'frappe-ui'
=======
import { Button, Dialog, ErrorMessage, Select, Spinner, TextInput, toast } from 'frappe-ui'
import { computed, nextTick, reactive, ref, watch } from 'vue'
>>>>>>> a9dffc1 (refactor(ui): Redesign all dialogs (#1000))

import AppIcon from '@/components/apps/AppIcon.vue'

import { useNewSite } from '@/composables/sites/useNewSite'
import type { SiteResource } from '@/types/sites'

interface Props {
  sites?: SiteResource[]
}

withDefaults(defineProps<Props>(), {
  sites: () => [],
})

interface Emits {
  started: [taskId: string]
}

const emit = defineEmits<Emits>()
const open = defineModel<boolean>()

const {
  name: newSiteName,
  prefix: sitePrefix,
  wildcardDomains,
  suffix: selectedSuffix,
  selectedApps,
  appSearch,
  loading,
  creating,
  error,
  hasSingleDomain,
  availableApps,
  filteredApps,
  reset,
  toggleApp,
  create,
} = useNewSite()

<<<<<<< HEAD
// Fade only the edges that can still scroll, so a clipped row reads as "more
// below" and the last app is never dimmed at rest.
const appList = ref<HTMLElement | null>(null)
const fadeEdges = ref('')

const updateFadeEdges = () => {
  const el = appList.value
  if (!el) return
  const top = el.scrollTop > 1
  const bottom = Math.ceil(el.scrollTop + el.clientHeight) < el.scrollHeight - 1
  fadeEdges.value = top && bottom ? 'both' : top ? 'top' : bottom ? 'bottom' : ''
}

// Also `loading`: apps resolve while the spinner is still up, so the rows only
// exist once it flips.
watch([filteredApps, loading], () => nextTick(updateFadeEdges))
=======
const siteTemplates = reactive(useSiteTemplates(availableApps, selectedApps))
const namingTemplate = ref(false)
const templateName = ref('')
const templateNameInput = ref<InstanceType<typeof TextInput> | null>(null)

const startNamingTemplate = () => {
  templateName.value = ''
  namingTemplate.value = true
  nextTick(() => templateNameInput.value?.focus())
}

const pickedApps = computed(() =>
  selectedApps.value.map(
    (name) => availableApps.value.find((app) => app.name === name) ?? { name, title: name },
  ),
)

const restApps = computed(() =>
  filteredApps.value.filter((app) => !selectedApps.value.includes(app.name)),
)

const activeTemplate = computed({
  get: () => siteTemplates.active?.name ?? null,
  set: (name) => name && siteTemplates.apply(name),
})

const saveTemplate = async () => {
  const name = templateName.value.trim()
  if (!name) return
  if (name.includes('/')) {
    toast.error("A template name can't contain '/'.")
    return
  }
  if (await siteTemplates.save(name)) namingTemplate.value = false
}
>>>>>>> a9dffc1 (refactor(ui): Redesign all dialogs (#1000))

watch(open, (visible) => {
  if (visible) reset()
})

const submit = async () => {
  const taskId = await create()
  if (!taskId) return

  open.value = false
  emit('started', taskId)
}
</script>

<template>
<<<<<<< HEAD
  <Dialog v-model="open" title="New Site" size="2xl">
    <div v-if="loading" class="flex justify-center items-center h-80">
=======
  <Dialog v-model="open" title="New site" size="2xl">
    <div v-if="loading || !siteTemplates.loaded" class="flex justify-center items-center h-80">
>>>>>>> a9dffc1 (refactor(ui): Redesign all dialogs (#1000))
      <Spinner size="lg" class="text-ink-gray-4" />
    </div>

    <div v-else @pointerdown.stop class="space-y-6">
      <TextInput
        v-if="!wildcardDomains.length"
        v-model="newSiteName"
        label="Site name"
        placeholder="mysite.localhost"
        @keyup.enter="submit"
      />

<<<<<<< HEAD
          <!-- Multiple wildcards available -->
          <Select
            side="bottom"
            v-if="!hasSingleDomain"
            v-model="selectedSuffix"
            class="w-48 shrink-0"
            :options="wildcardDomains.map((d) => ({ label: d, value: d }))"
          />
        </div>

        <p class="mt-1.5 text-ink-gray-5 text-p-sm">
          Web address:
          <span class="font-medium text-ink-gray-7">
            {{ newSiteName || `mysite${selectedSuffix}` }}
          </span>
        </p>
      </div>

      <!-- Choose apps -->
      <div v-if="availableApps.length">
        <div class="flex justify-between items-center mb-2">
          <span class="text-ink-gray-7 text-p-base-medium">Choose apps</span>
          <span class="text-ink-gray-5 text-xs"> {{ selectedApps.length }} selected </span>
        </div>

        <TextInput v-model="appSearch" class="mb-2" placeholder="Search apps" autocomplete="off">
          <template #prefix>
            <span class="size-4 text-ink-gray-5 lucide-search" />
=======
      <div v-else class="flex items-end gap-2">
        <TextInput
          v-model="sitePrefix"
          class="flex-1 min-w-0"
          label="Site name"
          placeholder="mysite"
          @keyup.enter="submit"
        >
          <template v-if="hasSingleDomain" #suffix>
            <span class="text-ink-gray-5 text-base truncate max-w-56"
              >{{ wildcardDomains[0] }}</span
            >
>>>>>>> a9dffc1 (refactor(ui): Redesign all dialogs (#1000))
          </template>
        </TextInput>

        <Select
          v-if="!hasSingleDomain"
          v-model="selectedSuffix"
          side="bottom"
          class="w-48 shrink-0"
          :options="wildcardDomains.map((d) => ({ label: d, value: d }))"
        />
      </div>

      <section v-if="availableApps.length" class="space-y-3">
        <div class="flex items-center gap-2">
          <template v-if="namingTemplate">
            <TextInput
              ref="templateNameInput"
              v-model="templateName"
              class="flex-1 min-w-0"
              placeholder="Enter template name"
              maxlength="50"
              @keyup.enter="saveTemplate"
            />

            <Button variant="ghost" label="Cancel" @click="namingTemplate = false" />
            <Button
              :label="siteTemplates.find(templateName) ? 'Update' : 'Save'"
              :loading="siteTemplates.saving"
              :disabled="!templateName.trim()"
              @click="saveTemplate"
            />
          </template>

          <template v-else>
            <span class="text-ink-gray-8 text-base-medium">Apps</span>
            <span class="mr-auto text-ink-gray-5 text-sm">{{ selectedApps.length }}</span>
            <Select
              v-if="siteTemplates.templates.length"
              v-model="activeTemplate"
              side="bottom"
              class="w-44"
              placeholder="From template"
              :options="siteTemplates.options"
            />

            <Button
              v-if="activeTemplate"
              variant="ghost"
              icon-left="lucide-trash-2"
              label="Delete"
              @click="siteTemplates.remove(activeTemplate)"
            />
            <Button
              v-else
              variant="ghost"
              label="Save"
              :disabled="!selectedApps.length"
              @click="startNamingTemplate"
            />
          </template>
        </div>

        <div
          v-if="selectedApps.length || siteTemplates.missingApps.length"
          class="flex flex-wrap items-center gap-1.5"
        >
          <Button
            v-for="app in pickedApps"
            :key="app.name"
<<<<<<< HEAD
            type="button"
            class="flex items-center gap-3 px-2 py-2 border rounded-4 min-w-0 text-left transition-colors hover:bg-surface-alpha-gray-1"
            :class="
              selectedApps.includes(app.name)
                ? 'border-outline-gray-2'
                : 'border-transparent '
            "
=======
            class="fade-in"
            size="sm"
            :label="app.title || app.name"
            :aria-label="`Remove ${app.title || app.name}`"
>>>>>>> a9dffc1 (refactor(ui): Redesign all dialogs (#1000))
            @click="toggleApp(app.name)"
          >
            <template #prefix>
              <AppIcon :name="app.name" size="xs" />
            </template>

            <template #suffix>
              <span class="size-3.5 text-ink-gray-5 lucide-x" />
            </template>
          </Button>

          <span v-if="siteTemplates.missingApps.length" class="px-1 text-ink-gray-5 text-sm">
            {{ siteTemplates.missingApps.join(', ') }}
            not on this bench
          </span>
        </div>

        <TextInput v-model="appSearch" placeholder="Search apps to add" autocomplete="off">
          <template #prefix>
            <span class="size-4 text-ink-gray-4 lucide-search" />
          </template>
        </TextInput>

        <div v-if="!restApps.length" class="flex flex-col justify-center items-center gap-1 h-64">
          <span class="text-ink-gray-8 text-base-medium">
            {{ appSearch ? `No apps match "${appSearch}"` : 'Every app is added' }}
          </span>
          <Button
            v-if="appSearch"
            variant="ghost"
            size="sm"
            label="Clear search"
            @click="appSearch = ''"
          />
        </div>

<<<<<<< HEAD
      <div class="flex justify-end gap-2">
        <Button @click="open = false">Cancel</Button>
        <Button variant="solid" :loading="creating" @click="submit" :disabled="!newSiteName"
          >Create Site</Button
        >
      </div>
=======
        <div v-else class="gap-1 grid sm:grid-cols-2 auto-rows-min -mx-2 h-64 overflow-y-auto">
          <Button
            v-for="app in restApps"
            :key="app.name"
            class="justify-start"
            variant="ghost"
            :label="app.title || app.name"
            @click="toggleApp(app.name)"
          >
            <template #prefix>
              <AppIcon :name="app.name" size="sm" />
            </template>

            <template #suffix>
              <span class="ml-auto size-4 text-ink-gray-5 lucide-plus" />
            </template>
          </Button>
        </div>
      </section>
>>>>>>> a9dffc1 (refactor(ui): Redesign all dialogs (#1000))
    </div>

    <template #actions>
      <div class="flex justify-end items-center gap-2">
        <ErrorMessage v-if="error" class="mr-auto" :message="error" />
        <span v-else class="mr-auto text-ink-gray-5 text-sm"
          >Runs on this server, no extra cost</span
        >
        <Button label="Cancel" @click="close" />
        <Button
          variant="solid"
          :label="newSiteName ? `Create ${newSiteName}` : 'Create site'"
          :loading="creating"
          :disabled="!newSiteName || loading"
          @click="submit"
        />
      </div>
    </template>
  </Dialog>
</template>
