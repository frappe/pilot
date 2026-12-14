<script setup lang="ts">
import { computed, ref, watch } from 'vue'
import {
  Button,
  Dialog,
  ErrorMessage,
  Radio,
  RadioGroup,
  Select,
  Skeleton,
  Spinner,
  TextInput,
} from 'frappe-ui'

import CodeBlock from '@/components/common/CodeBlock.vue'

import { apiErrorMessage, hasApiError } from '@/api/client'
import { authApi } from '@/api/auth'
import { benchesApi } from '@/api/benches'

const PM_LABELS: Record<string, string> = { systemd: 'Systemd', supervisor: 'Supervisor' }

interface Props {
  modelValue?: boolean
}

const props = defineProps<Props>()
const emit = defineEmits(['update:modelValue'])

const show = computed({
  get: () => props.modelValue,
  set: (val) => emit('update:modelValue', val),
})

const name = ref('')
// The host's native production manager.
const nativeProcessManager = ref('systemd')
const processManager = ref('systemd')
const adminDomain = ref('')
const adminPrefix = ref('')
const wildcardDomains = ref<string[]>([])
const selectedSuffix = ref('')
const error = ref('')
const creating = ref(false)
const status = ref('')
// Post-create waiting state: the bench exists; we poll until its wizard answers.
const provisioning = ref(false)
const wizardUrl = ref('')
const provisionDomain = ref('')
const gates = ref({ server: false, dns: false, wait: false })
const elapsed = ref(0)
let elapsedTimer: ReturnType<typeof setInterval> | null = null

const elapsedLabel = computed(() => {
  const m = Math.floor(elapsed.value / 60)
  const s = String(elapsed.value % 60).padStart(2, '0')
  return `${m}:${s}`
})

type StepStatus = 'done' | 'running' | 'waiting'

const stepTone: Record<StepStatus, string> = {
  done: 'bg-surface-gray-1 text-ink-gray-6',
  running: 'text-ink-gray-7 status-ring',
  waiting: 'border border-dashed border-outline-gray-4 text-ink-gray-5',
}

const checks = computed(() => {
  const list = provisionDomain.value
    ? [
        { label: 'Bench created', icon: 'lucide-layers', done: true, detail: name.value },
        {
          label: 'Server routes the domain',
          icon: 'lucide-server',
          done: gates.value.server,
          detail: 'nginx answers for the bench',
        },
        {
          label: 'Domain resolves here',
          icon: 'lucide-globe',
          done: gates.value.dns,
          detail: `${provisionDomain.value} points to this server`,
        },
        {
          label: 'DNS settle time',
          icon: 'lucide-network',
          done: gates.value.wait,
          detail: 'A short wait so your browser sees it too',
        },
      ]
    : [
        { label: 'Bench created', icon: 'lucide-layers', done: true, detail: name.value },
        {
          label: 'Setup answering',
          icon: 'lucide-server',
          done: gates.value.server,
          detail: 'The setup page responds',
        },
      ]
  const running = list.findIndex((check) => !check.done)

  return list.map((check, index) => {
    const status: StepStatus = check.done ? 'done' : index === running ? 'running' : 'waiting'

    return { ...check, status }
  })
})

const openWizard = () => {
  if (wizardUrl.value) window.location.href = wizardUrl.value
}

// Manual button: open in a new tab so this admin page stays put (the automatic
// redirect on ready navigates the current tab instead).
const openWizardInNewTab = () => {
  if (wizardUrl.value) window.open(wizardUrl.value, '_blank', 'noopener')
}

const stopElapsed = () => {
  if (elapsedTimer) {
    clearInterval(elapsedTimer)
    elapsedTimer = null
  }
}

// Whether the *current* bench is running in production. A dev bench (started
// with `pilot start`) most likely has no systemd/supervisor configured, so
// auto-provisioning a managed bench from the UI would silently fail or confuse.
// In that case we point the user at the CLI instead.
const isProduction = ref<boolean | null>(null)

// Native manager is recommended; supervisor is the cross-platform alternative.
const processManagerOptions = computed(() => [
  {
    value: nativeProcessManager.value,
    label: PM_LABELS[nativeProcessManager.value] || nativeProcessManager.value,
    hint: 'Recommended',
  },
  { value: 'supervisor', label: 'Supervisor', hint: 'Alternative' },
])

const loadMode = async () => {
  isProduction.value = null
  try {
    const data = await authApi.bootstrap()
    isProduction.value = data.production === true
    nativeProcessManager.value = data.native_process_manager || 'systemd'
    processManager.value = nativeProcessManager.value
  } catch {
    isProduction.value = false
  }
}

const loadWildcardDomains = async () => {
  try {
    const data = await benchesApi.wildcardDomains()
    wildcardDomains.value = data.domains || []
    selectedSuffix.value = wildcardDomains.value[0] || ''
  } catch {
    wildcardDomains.value = []
  }
}

// In wildcard mode the visible field is just the prefix; keep adminDomain (what
// createBench() actually submits) assembled from prefix + chosen suffix.
watch([adminPrefix, selectedSuffix], () => {
  if (wildcardDomains.value.length > 0) {
    adminDomain.value = `${adminPrefix.value.trim()}${selectedSuffix.value}`
  }
})

watch(show, (open) => {
  stopElapsed()
  if (!open) {
    provisioning.value = false
    return
  }
  name.value = ''
  processManager.value = nativeProcessManager.value
  adminDomain.value = ''
  adminPrefix.value = ''
  error.value = ''
  creating.value = false
  status.value = ''
  provisioning.value = false
  wizardUrl.value = ''
  elapsed.value = 0
  loadMode()
  loadWildcardDomains()
})

const startProvisioning = (url: string, domain = '') => {
  provisioning.value = true
  provisionDomain.value = domain
  gates.value = { server: false, dns: false, wait: false }
  wizardUrl.value = url
  elapsed.value = 0
  stopElapsed()
  elapsedTimer = setInterval(() => {
    elapsed.value += 1
  }, 1000)
}

// Don't redirect before this, even when everything reports ready — gives DNS a
// moment to reach the browser's own resolver beyond the public one DoH queries.
const MIN_WAIT_SECONDS = 30
// A DoH resolver can serve a cached negative for a freshly-created record; past
// this point stop letting that block us (the server already confirmed the bench).
const MAX_WAIT_SECONDS = 120

// A direct probe of the http wizard is mixed-content blocked from this https page,
// so resolve via DoH instead: an HTTPS, CORS-enabled lookup that isn't blocked.
// cache: 'no-store' (plus a nonce) keeps the browser from reusing a stale answer.
// Returns true if the A record is published (and points here when we know our IP),
// false if it resolves but not yet, null if the lookup itself couldn't run.
const dnsResolved = async (domain: string, expectedIp: string) => {
  try {
    const url = `https://dns.google/resolve?name=${domain}&type=A&_=${elapsed.value}`
    const response = await fetch(url, {
      headers: { accept: 'application/dns-json' },
      cache: 'no-store',
    })
    const body: { Answer?: { type: number; data: string }[] } = await response.json()
    const aRecords = (body.Answer || []).filter((a) => a.type === 1)
    if (!aRecords.length) return false
    return expectedIp ? aRecords.some((a) => a.data === expectedIp) : true
  } catch {
    return null
  }
}

// Poll until the wizard is ready, then send the user to it. Three gates: the
// server confirms nginx routes the bench (loopback, DNS-free), DoH confirms the
// domain has propagated, and a minimum wait elapses. The dev/port flow has no
// domain, so it skips DoH and the wait. DoH being unreachable (null) doesn't
// block, and a cached negative stops blocking after MAX_WAIT_SECONDS.
const pollReady = async (params: Record<string, unknown>, domain = '', serverIp = '') => {
  if (!provisioning.value) return
  let serverReady = false
  try {
    serverReady = (await benchesApi.ready(params)).ready
  } catch {}

  const dns = domain ? await dnsResolved(domain, serverIp) : true
  const minWaited = !domain || elapsed.value >= MIN_WAIT_SECONDS
  const dnsOk = dns !== false || elapsed.value >= MAX_WAIT_SECONDS

  gates.value = { server: serverReady, dns: dnsOk, wait: minWaited }
  if (serverReady && minWaited && dnsOk) {
    stopElapsed()
    status.value = 'Ready, opening setup…'
    openWizard()
    return
  }
  // 5s between cycles: each one hits the public DoH resolver, which rate-limits
  // (and can ban) aggressive callers, so keep the cadence gentle.
  setTimeout(() => pollReady(params, domain, serverIp), 5000)
}

const createBench = async () => {
  const benchName = name.value.trim()
  if (!benchName) return
  if (!/^[a-zA-Z0-9_-]+$/.test(benchName)) {
    error.value = "Bench name must contain only letters, numbers, '-' and '_'"
    return
  }
  const domain = adminDomain.value.trim()
  if (!domain) {
    error.value = 'Admin domain is required so the bench is reachable.'
    return
  }
  error.value = ''
  creating.value = true
  try {
    const data = await benchesApi.create({
      name: benchName,
      process_manager: processManager.value,
      admin_domain: domain,
    })
    if (hasApiError(data)) {
      error.value = apiErrorMessage(data, 'Could not create bench.')
      creating.value = false
      return
    }
    status.value = 'Bench created, bringing up setup…'
    if (data.wizard_at_domain && data.domain) {
      // The bench's own (socket-activated) admin serves the wizard at its domain,
      // over whichever scheme nginx reports it's actually serving (http until a
      // cert is in place). Poll until it answers, then redirect to that scheme.
      const scheme = data.scheme || 'http'
      startProvisioning(`${scheme}://${data.domain}/?sid=${data.setup_link}`, data.domain)
      pollReady({ domain: data.domain, scheme }, data.domain, data.server_ip || '')
    } else {
      // Dev parent: standalone wizard on this host's raw port.
      startProvisioning(
        `${window.location.protocol}//${window.location.hostname}:${data.port}/?sid=${data.setup_link}`,
      )
      pollReady({ port: data.port })
    }
  } catch {
    error.value = 'Failed to create bench'
    creating.value = false
  }
}
</script>

<template>
  <Dialog
    v-model="show"
    :title="provisioning ? 'Setting up bench' : 'New bench'"
    :showCloseButton="true"
  >
    <div class="flex flex-col gap-6">
      <ol v-if="provisioning" class="[--step-thread-color:var(--outline-gray-2)]">
        <li
          v-for="check in checks"
          :key="check.label"
          class="relative gap-x-3 grid grid-cols-[36px_minmax(0,1fr)] pb-6 last:pb-0 step-thread"
          :class="check.status !== 'done' && 'step-thread-open'"
        >
          <span
            class="relative place-items-center grid rounded-5 size-9"
            :class="stepTone[check.status]"
          >
            <span
              v-if="typeof check.icon === 'string'"
              class="size-4"
              :class="check.icon"
              aria-hidden="true"
            />

            <component :is="check.icon" v-else class="size-4" />
          </span>

          <span class="flex items-center min-w-0 min-h-9">
            <span class="min-w-0">
              <span
                class="block text-base-medium truncate"
                :class="check.status === 'waiting' ? 'text-ink-gray-5' : 'text-ink-gray-8'"
              >
                {{ check.label }}
              </span>

              <span class="block text-sm text-ink-gray-5 truncate">{{ check.detail }}</span>
            </span>
          </span>
        </li>
      </ol>

      <div v-else-if="isProduction === null" class="flex flex-col gap-6">
        <div class="flex flex-col gap-1.5">
          <Skeleton class="rounded-4 w-20 h-3" />
          <Skeleton class="rounded-4 h-7" />
        </div>

        <div class="flex flex-col gap-1.5">
          <Skeleton class="rounded-4 w-28 h-3" />

          <div class="gap-3 grid grid-cols-2">
            <Skeleton class="rounded-4 h-14" />
            <Skeleton class="rounded-4 h-14" />
          </div>
        </div>

        <div class="flex flex-col gap-1.5">
          <Skeleton class="rounded-4 w-24 h-3" />
          <Skeleton class="rounded-4 h-7" />
        </div>
      </div>

      <!-- Dev bench: guide to the CLI rather than auto-provisioning a
           managed bench the host probably can't run. -->
      <div v-else-if="isProduction === false" class="flex flex-col gap-3">
        <p class="text-ink-gray-7 text-p-base">
          This bench runs in development mode. Create new benches from the command line:
        </p>

        <CodeBlock code="pilot new my-bench" />
      </div>

      <!-- Production bench: a process manager is configured, so we create the
           bench and route its domain to the setup wizard. -->
      <form
        v-else-if="isProduction === true"
        id="new-bench-form"
        class="flex flex-col gap-6"
        @submit.prevent="createBench"
      >
        <TextInput
          label="Bench name"
          required
          v-model="name"
          placeholder="my-bench"
          @input="error = ''"
        />

        <RadioGroup
          v-model="processManager"
          label="Process manager"
          orientation="horizontal"
          required
        >
          <Radio
            v-for="option in processManagerOptions"
            :key="option.value"
            :value="option.value"
            :label="option.label"
            :description="option.hint"
            class="flex-1 -mr-1 last:mr-0 px-3 py-2 border border-outline-gray-2 data-[state=checked]:border-outline-gray-4"
          />
        </RadioGroup>

        <TextInput
          v-if="!wildcardDomains.length"
          v-model="adminDomain"
          label="Admin domain"
          required
          placeholder="my-admin.example.com"
          pattern="([a-zA-Z0-9]([a-zA-Z0-9\-]{0,61}[a-zA-Z0-9])?\.)+[a-zA-Z]{2,63}"
          title="A domain like my-admin.example.com"
          description="Point its DNS A record to this server before you create the bench."
          @input="error = ''"
        />

        <div v-else class="flex items-end gap-2">
          <TextInput
            v-model="adminPrefix"
            label="Admin domain"
            required
            placeholder="my-admin"
            pattern="[a-zA-Z0-9]([a-zA-Z0-9\-]{0,61}[a-zA-Z0-9])?"
            title="Letters, numbers and hyphens, not starting or ending with a hyphen"
            class="flex-1 min-w-0"
            @input="error = ''"
          />

          <Select
            v-if="wildcardDomains.length > 1"
            v-model="selectedSuffix"
            side="bottom"
            class="w-48 shrink-0"
            :options="wildcardDomains.map((domain) => ({ label: domain, value: domain }))"
          />

          <span v-else class="flex items-center h-7 text-base text-ink-gray-6 shrink-0">
            {{ wildcardDomains[0] }}
          </span>
        </div>

        <ErrorMessage v-if="error" :message="error" />
        <p v-if="status" class="text-ink-gray-6 text-sm">{{ status }}</p>
      </form>
    </div>

    <template #actions>
      <div v-if="provisioning" class="flex items-center gap-2">
        <span class="text-sm text-ink-gray-5 tabular-nums">
          {{ elapsedLabel }} · opens when ready
        </span>

        <Button
          class="ml-auto"
          variant="subtle"
          icon-right="lucide-arrow-up-right"
          label="Open setup now"
          @click="openWizardInNewTab"
        />
      </div>

      <div v-else class="flex justify-end gap-2">
        <Button variant="ghost" @click="show = false">
          {{ isProduction === false ? 'Close' : 'Cancel' }}
        </Button>

        <Button
          v-if="isProduction === true"
          type="submit"
          form="new-bench-form"
          variant="solid"
          label="Create"
          :loading="creating"
        />
      </div>
    </template>
  </Dialog>
</template>
