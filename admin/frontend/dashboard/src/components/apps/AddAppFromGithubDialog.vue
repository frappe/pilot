<script setup lang="ts">
import {
  Avatar,
  Button,
  Combobox,
  Dialog,
  Radio,
  RadioGroup,
  Skeleton,
  Spinner,
  TextInput,
} from 'frappe-ui'
import { computed, ref, watch } from 'vue'
import { useRouter } from 'vue-router'
import { appsApi } from '@/api/apps'
import { apiErrorMessage } from '@/api/client'
import { gitApi } from '@/api/git'
import AppIcon from '@/components/apps/AppIcon.vue'
import { useAppRegistry } from '@/composables/apps/useAppRegistry'
import type { BranchCommit, GitConnection, GitRepository } from '@/types/git'
import { branchComboboxOptions } from '@/utils/branchComboboxOptions'
import { errorMessage } from '@/utils/error'
import { getCommitUrl } from '@/utils/siteApps'
import { openTaskDetailPage } from '@/utils/taskRoute'

interface Props {
  // When set, the fetched app is also installed on this site.
  siteName?: string
}

const props = withDefaults(defineProps<Props>(), {
  siteName: '',
})
const open = defineModel<boolean>('open')
const router = useRouter()

const tab = ref('public')
const repo = ref('')
const branch = ref('')
const fetched = ref(false)
const fetching = ref(false)
const branches = ref<string[]>([])
const branchOptions = computed(() => branches.value.map((b) => ({ label: b, value: b })))
const manualBranchOptions = computed(() =>
  branchComboboxOptions(branches.value, branch.value, (typed) => {
    branch.value = typed
  }),
)

const { logoMap, load: loadRegistry } = useAppRegistry()

const gitStatus = ref<GitConnection | null>(null)
const gitConnected = computed(() =>
  Boolean(gitStatus.value?.connected && gitStatus.value?.is_token_valid),
)
const repos = ref<GitRepository[]>([])
const reposLoading = ref(false)
const repoOptions = computed(() =>
  repos.value.map((r) => ({ label: r.full_name, value: r.clone_url })),
)
const pickedRepo = computed(() => repos.value.find((r) => r.clone_url === repo.value))

const ownerAvatar = (cloneUrl: string) =>
  repos.value.find((r) => r.clone_url === cloneUrl)?.owner_avatar_url

const adding = ref(false)
const error = ref('')

const needsGithubConnection = computed(
  () => tab.value === 'private' && Boolean(gitStatus.value) && !gitConnected.value,
)

const goToGithubSettings = () => {
  open.value = false
  router.push({ name: 'Settings', params: { section: 'github' } })
}

const resolving = ref(false)
const foundName = ref('')
const commit = ref<BranchCommit | null>(null)
const canSubmit = computed(() =>
  Boolean(repo.value.trim() && branch.value.trim() && foundName.value && !resolving.value),
)

watch(tab, () => {
  reset()
  loadRepos()
})
// Accepts scheme-less URLs; every API call goes through normalizedRepo.
const normalizedRepo = computed(() => {
  const url = repo.value.trim().replace(/\/+$/, '')
  if (!url) return ''
  return /^https?:\/\//i.test(url) ? url : `https://${url}`
})

const commitUrl = computed(() => getCommitUrl(normalizedRepo.value, commit.value?.sha))

// host/owner/repo, with or without a scheme.
const REPO_PATTERN = /^(https?:\/\/)?[^/\s]+\.[^/\s]+\/[^/\s]+\/[^/\s]+$/

// Auto-fetch once the URL looks complete.
let repoDebounce: ReturnType<typeof setTimeout> | undefined
watch(repo, (value) => {
  fetched.value = false
  branches.value = []
  foundName.value = ''
  commit.value = null
  if (tab.value !== 'public') return
  clearTimeout(repoDebounce)
  if (!REPO_PATTERN.test(value.trim().replace(/\/+$/, ''))) return
  const url = normalizedRepo.value
  repoDebounce = setTimeout(() => loadBranchesFor(url), 600)
})

const reset = () => {
  clearTimeout(repoDebounce)
  repo.value = ''
  branch.value = ''
  fetched.value = false
  branches.value = []
  foundName.value = ''
  commit.value = null
  error.value = ''
}

const loadBranchesFor = async (url: string) => {
  fetching.value = true
  error.value = ''
  try {
    const d = await gitApi.branches(url)
    if (d.branches) {
      branches.value = d.branches
      branch.value = d.branches[0] || ''
      fetched.value = true
    } else {
      error.value = apiErrorMessage(d, 'Could not load branches.')
    }
  } catch (e) {
    error.value = errorMessage(e, 'Could not load branches.')
  } finally {
    fetching.value = false
  }
}

const loadRepos = async () => {
  if (tab.value !== 'private' || !gitConnected.value || repos.value.length) return

  reposLoading.value = true
  try {
    const d = await gitApi.repos()
    if (Array.isArray(d)) repos.value = d
  } finally {
    reposLoading.value = false
  }
}

const loadGitStatus = async () => {
  gitStatus.value = await gitApi.status()
}

watch(
  () => (tab.value === 'private' ? repo.value : null),
  (cloneUrl) => {
    if (cloneUrl) loadBranchesFor(cloneUrl)
  },
)

watch(branch, () => {
  if (repo.value.trim() && branch.value.trim()) resolveApp()
})

const resolveApp = async () => {
  resolving.value = true
  foundName.value = ''
  commit.value = null
  error.value = ''
  try {
    const d = await gitApi.resolve(normalizedRepo.value, branch.value.trim())
    if (d.name) {
      foundName.value = d.name
      commit.value = d.commit
    } else error.value = apiErrorMessage(d, 'Could not find a Frappe app in this repository.')
  } catch (e) {
    error.value = errorMessage(e, 'Could not find a Frappe app in this repository.')
  } finally {
    resolving.value = false
  }
}

const submit = async () => {
  if (!canSubmit.value || adding.value) return
  adding.value = true
  error.value = ''
  try {
    const result = await appsApi.add({
      name: foundName.value,
      repo: normalizedRepo.value,
      branch: branch.value.trim(),
      sites: props.siteName ? [props.siteName] : [],
    })
    if (!result.task_id) throw new Error(apiErrorMessage(result, 'Could not import app.'))
    open.value = false
    openTaskDetailPage(router, result.task_id)
  } catch (caught) {
    error.value = errorMessage(caught, 'Could not import app.')
  } finally {
    adding.value = false
  }
}

watch(
  open,
  (isOpen) => {
    if (!isOpen) return

    reset()
    loadRegistry()
    loadGitStatus().then(loadRepos)
  },
  { immediate: true },
)
</script>

<template>
  <Dialog v-model="open" title="Import app from GitHub" size="md">
    <div class="space-y-4">
      <p v-if="siteName" class="-mt-4 text-sm text-ink-gray-5">on {{ siteName }}</p>

      <RadioGroup
        v-model="tab"
        orientation="horizontal"
        size="sm"
        class="flex-nowrap items-stretch"
      >
        <Radio
          value="public"
          class="min-w-0 flex-1 basis-0 self-stretch rounded-5 border border-outline-gray-2 px-3 py-2 hover:border-outline-gray-4 data-[state=checked]:border-outline-gray-5"
        >
          <template #label>
            <span class="text-base-medium text-ink-gray-8">Public repository</span>
          </template>
        </Radio>

        <Radio
          value="private"
          class="-ml-1 min-w-0 flex-1 basis-0 self-stretch rounded-5 border border-outline-gray-2 px-3 py-2 hover:border-outline-gray-4 data-[state=checked]:border-outline-gray-5"
        >
          <template #label>
            <span class="text-base-medium text-ink-gray-8">Your GitHub account</span>
          </template>
        </Radio>
      </RadioGroup>

      <template v-if="tab === 'public'">
        <TextInput
          label="Repository URL"
          v-model="repo"
          placeholder="https://github.com/frappe/crm"
        />

        <Combobox
          label="Branch"
          v-model="branch"
          :options="manualBranchOptions"
          :disabled="!fetched"
          :loading="fetching"
          trigger="button"
          placeholder="Search or type a branch…"
          emptyText="No matching branch. Type one to use it."
        >
          <template #item-typed-branch="{ query }"> Use branch “{{ query }}” </template>
        </Combobox>
      </template>

      <div v-else-if="!gitStatus || reposLoading" class="space-y-4">
        <div v-for="row in 2" :key="row" class="space-y-1.5">
          <Skeleton class="h-3 w-20 rounded-4" />
          <Skeleton class="h-7 rounded-4" />
        </div>
      </div>

      <div v-else-if="!gitConnected" class="flex flex-col items-center py-6 text-center">
        <span class="lucide-folder-git-2 size-5 text-ink-gray-4" aria-hidden="true" />
        <p class="mt-3 text-base-medium text-ink-gray-8">No GitHub account connected</p>
        <p class="mt-1.5 text-p-sm text-ink-gray-6">Connect one to pick from your repositories.</p>
      </div>

      <template v-else>
        <Combobox
          label="Repository"
          v-model="repo"
          :options="repoOptions"
          placeholder="Search repositories…"
          emptyText="No repositories found."
        >
          <template v-if="pickedRepo" #prefix>
            <Avatar
              size="xs"
              shape="square"
              :image="pickedRepo.owner_avatar_url"
              :label="pickedRepo.full_name"
            />
          </template>

          <template #item-prefix="{ item }">
            <Avatar
              size="xs"
              shape="square"
              :image="ownerAvatar(String(item.value))"
              :label="item.label"
            />
          </template>
        </Combobox>

        <Combobox
          label="Branch"
          v-model="branch"
          :options="branchOptions"
          :disabled="!fetched"
          :loading="fetching"
          placeholder="Search branches…"
        />
      </template>

      <div
        v-if="
          !needsGithubConnection &&
          (tab === 'public' || (gitConnected && !reposLoading)) &&
          (error || fetching || resolving || foundName)
        "
        class="space-y-1"
      >
        <p v-if="error" class="flex items-start gap-2 text-p-sm text-ink-gray-7">
          <span class="lucide-x mt-1 size-3.5 shrink-0 text-ink-red-4" aria-hidden="true" />
          {{ error }}
        </p>

        <p
          v-else-if="fetching || resolving"
          class="flex items-center gap-2 text-base text-ink-gray-5"
        >
          <Spinner class="size-3.5" />
          {{ fetching ? 'Loading branches…' : 'Checking repository…' }}
        </p>

        <div
          v-else-if="foundName"
          class="flex items-start gap-3 p-3 border border-outline-gray-1.5 rounded-5"
        >
          <AppIcon v-if="logoMap[foundName]" :name="foundName" size="xl" />

          <span v-else class="grid size-8 shrink-0 place-items-center rounded-4 bg-surface-gray-2">
            <span class="lucide-package size-4 text-ink-gray-6" aria-hidden="true" />
          </span>

          <div class="min-w-0 flex-1 text-p-base">
            <p class="flex items-center gap-1.5 text-base-medium text-ink-gray-8">
              {{ foundName }}

              <span class="lucide-check size-3.5 text-ink-green-7" aria-hidden="true" />

              <a
                v-if="commit && commitUrl"
                :href="commitUrl"
                target="_blank"
                rel="noopener noreferrer"
                class="inline-flex items-center gap-1 ml-auto font-mono text-ink-gray-6 hover:text-ink-gray-9 text-sm"
              >
                {{ commit.sha.slice(0, 7) }}
                <span class="size-3.5 text-ink-gray-4 lucide-arrow-up-right" aria-hidden="true" />
              </a>

              <span v-else-if="commit" class="ml-auto font-mono text-ink-gray-6 text-sm">
                {{ commit.sha.slice(0, 7) }}
              </span>
            </p>

            <p v-if="commit" class="text-ink-gray-5 truncate">{{ commit.message }}</p>
          </div>
        </div>
      </div>
    </div>

    <template #actions>
      <div class="flex items-center gap-2">
        <Button
          v-if="tab === 'private' && gitConnected"
          variant="ghost"
          @click="goToGithubSettings"
        >
          <span class="flex items-center gap-0.5">
            Manage
            <span class="lucide-arrow-up-right size-3.5 text-ink-gray-5" aria-hidden="true" />
          </span>
        </Button>

        <Button class="ml-auto" @click="open = false">Cancel</Button>
        <Button v-if="needsGithubConnection" variant="solid" @click="goToGithubSettings"
          >Connect GitHub</Button
        >
        <Button v-else variant="solid" :disabled="!canSubmit" :loading="adding" @click="submit">
          {{ siteName ? 'Import and install' : 'Import app' }}
        </Button>
      </div>
    </template>
  </Dialog>
</template>
