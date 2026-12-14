<script setup lang="ts">
import { Radio, RadioGroup, ScrollArea } from 'frappe-ui'
import { computed, ref, watch } from 'vue'
import { type Router, useRouter } from 'vue-router'

import ActionDialog from '@/components/common/ActionDialog.vue'

import { apiErrorMessage } from '@/api/client'
import { sitesApi } from '@/api/sites'
import { openTaskDetailPage } from '@/utils/taskRoute'
import type { SiteResource } from '@/types/sites'
import { errorMessage } from '@/utils/error'

const openSitePage = (router: Router, siteName: string, app = '') => {
  const route = { name: 'SiteDetail', params: { name: siteName, tab: 'apps' } }
  router.push(app ? { ...route, query: { app, action: 'install-app' } } : route)
}

interface AppRef {
  name: string
  title?: string
}

interface Props {
  app?: AppRef | null
  sites?: SiteResource[]
  siteName?: string
}

const props = withDefaults(defineProps<Props>(), {
  app: null,
  sites: () => [],
  siteName: '',
})
const open = defineModel<boolean>('open')
const router = useRouter()

const selection = ref('')
const installing = ref(false)
const error = ref('')

const appLabel = computed(() => props.app?.title || props.app?.name || '')
const appName = computed(() => props.app?.name ?? '')

const presetSite = computed(() => props.sites.find((s) => s.name === props.siteName) || null)
const soleSite = computed(() => (props.sites.length === 1 ? props.sites[0] : null))
const selectedSite = computed(() => props.sites.find((s) => s.name === selection.value) || null)
const selectedInstalled = computed(() =>
  Boolean(selectedSite.value && isInstalled(selectedSite.value)),
)

watch(open, (isOpen) => {
  if (!isOpen) return

  const previous = siteOptions.value.find((option) => option.value === selection.value)

  if (!previous || previous.disabled) {
    selection.value =
      presetSite.value?.name || soleSite.value?.name || (showAllSitesOption.value ? 'all' : '')
  }

  error.value = ''
})

const installableSites = computed(() => props.sites.filter((s) => !isInstalled(s)))
// Hide "All sites" when there's only one site on the bench, or only one site left to install on.
const showAllSitesOption = computed(
  () => props.sites.length > 1 && installableSites.value.length > 1,
)

const isInstalled = (site: SiteResource) => {
  return Boolean(props.app && site.active_apps?.includes(props.app.name))
}

const siteMeta = (site: SiteResource) => {
  const count = site.active_apps?.length || 0

  return `${count} app${count === 1 ? '' : 's'}`
}

const siteOptions = computed(() => {
  const sites = props.sites.map((site) => ({
    label: site.name,
    value: site.name,
    description: isInstalled(site)
      ? `${siteMeta(site)} · ${appLabel.value} installed`
      : siteMeta(site),
    disabled: isInstalled(site),
  }))

  if (!showAllSitesOption.value) return sites

  return [
    {
      label: 'All sites',
      value: 'all',
      description: `${installableSites.value.length} sites without ${appLabel.value}`,
      disabled: false,
    },
    ...sites,
  ]
})

// An app the site only has disabled comes back enabled inline, with no task to follow.
const startInstall = async (site: SiteResource) => {
  const result = await sitesApi.apps.install(site.name, {
    app: appName.value,
  })
  if ('enabled' in result) return ''
  if (!result.task_id)
    throw new Error(apiErrorMessage(result, `Could not install on ${site.name}.`))
  return result.task_id
}

// An install follows its task; an enable has no task, so it lands on the site itself.
const installOnSite = async (name: string) => {
  const site = props.sites.find((s) => s.name === name)
  if (!site) return
  const taskId = await startInstall(site)
  open.value = false
  if (taskId) openTaskDetailPage(router, taskId)
  else openSitePage(router, site.name, appName.value)
}

const installOnAllSites = async () => {
  const targets = installableSites.value
  if (!targets.length) return
  const taskIds = await Promise.all(targets.map((site) => startInstall(site)))
  open.value = false
  if (taskIds.some(Boolean)) router.push({ name: 'Tasks' })
  else if (targets.length === 1) openSitePage(router, targets[0].name, appName.value)
  else router.push({ name: 'Sites' })
}

const confirmInstall = async () => {
  if (!selection.value || installing.value) return
  error.value = ''
  installing.value = true
  try {
    if (selection.value === 'all') await installOnAllSites()
    else await installOnSite(selection.value)
  } catch (caught) {
    error.value = errorMessage(caught, 'Could not start install.')
  } finally {
    installing.value = false
  }
}
</script>

<template>
  <ActionDialog
    v-model:open="open"
    :title="`Install ${appLabel}`"
    :error="error"
    confirm-label="Install"
    :loading="installing"
    :disabled="!selection || selectedInstalled"
    @confirm="confirmInstall"
  >
    <ScrollArea v-if="sites.length" type="always" class="-mx-3" viewport-class="max-h-56">
      <RadioGroup v-model="selection" aria-label="Site" padded size="md" :disabled="installing">
        <Radio
          v-for="option in siteOptions"
          :key="option.value"
          :value="option.value"
          :label="option.label"
          :description="option.description"
          :disabled="option.disabled"
        />
      </RadioGroup>
    </ScrollArea>

    <p v-else class="text-ink-gray-5 text-sm">No sites on this bench</p>
  </ActionDialog>
</template>
