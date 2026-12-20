<script setup lang="ts">
import { Button, Dialog, ErrorMessage, TextInput } from 'frappe-ui'
import { computed, ref, watch } from 'vue'
import { apiErrorMessage, hasApiError } from '@/api/client'
import { sitesApi } from '@/api/sites'
import CopyBtn from '@/components/common/CopyBtn.vue'
import Table from '@/components/common/Table.vue'
import type { DnsRecord, DnsRecords } from '@/types/siteDomains'
import { errorMessage } from '@/utils/error'

const DNS_RECORD_COLUMNS = [
  { key: 'type', label: 'Type' },
  { key: 'host', label: 'Host' },
  { key: 'value', label: 'Points to' },
]

interface Props {
  siteName: string
  emailRequired?: boolean
}

const props = defineProps<Props>()
const emit = defineEmits(['added'])

const show = defineModel({ default: false })

const step = ref('input')
const domain = ref('')
const email = ref('')
const error = ref('')
const continuing = ref(false)
const adding = ref(false)
const dnsRecords = ref<DnsRecord[]>([])

const isRecords = computed(() => step.value === 'records')
const canContinue = computed(
  () => domain.value.trim() && (!props.emailRequired || email.value.trim()),
)

const recordsMarker = computed(() => {
  if (!isRecords.value) return { icon: '', tone: 'border-outline-gray-2 text-ink-gray-5' }
  if (adding.value)
    return {
      icon: 'lucide-loader-circle animate-spin',
      tone: 'border-outline-gray-2 text-ink-gray-6',
    }
  if (error.value)
    return {
      icon: 'lucide-circle-alert',
      iconSize: 'size-5 -m-px',
      tone: 'border-transparent text-ink-red-6',
    }
  if (!dnsRecords.value.length)
    return { icon: 'lucide-check', tone: 'border-outline-gray-9 text-ink-gray-9' }

  return { icon: '', tone: 'border-outline-gray-3 text-ink-gray-8' }
})

// Reset to a blank first step each time the dialog opens.
watch(show, (open) => {
  if (!open) return
  step.value = 'input'
  domain.value = ''
  email.value = ''
  error.value = ''
  dnsRecords.value = []
})

const toRecords = (records: DnsRecords): DnsRecord[] => [
  ...(records?.cname ?? []),
  ...(records?.a ?? []),
]

const continueAdd = async () => {
  const value = domain.value.trim()

  if (!canContinue.value) return

  error.value = ''
  continuing.value = true

  try {
    const data = await sitesApi.domains.dnsRecords(props.siteName, value)

    if (hasApiError(data)) {
      error.value = apiErrorMessage(data, 'Could not generate DNS records.')
      return
    }

    dnsRecords.value = toRecords(data)
    step.value = 'records'
  } catch (e) {
    error.value = errorMessage(e, 'Failed to validate domain.')
  } finally {
    continuing.value = false
  }
}

const changeDomain = () => {
  error.value = ''
  step.value = 'input'
}

const confirmAdd = async () => {
  error.value = ''
  adding.value = true

  try {
    const data = await sitesApi.domains.add(props.siteName, domain.value.trim(), email.value.trim())

    if (!data.task_id) {
      error.value = apiErrorMessage(data, 'Failed to add domain.')
      return
    }

    show.value = false
    emit('added')
  } catch (e) {
    error.value = errorMessage(e, 'Failed to add domain.')
  } finally {
    adding.value = false
  }
}
</script>

<template>
  <Dialog v-model="show" title="Add domain" size="xl">
    <ol class="flex flex-col">
      <li
        class="relative grid grid-cols-[1.25rem_minmax(0,1fr)] gap-x-3 pb-6 step-rail"
        :class="!isRecords && 'step-rail-open'"
      >
        <span
          class="flex justify-center items-center border rounded-full size-5 text-xs-medium"
          :class="isRecords ? 'border-outline-gray-9 text-ink-gray-9' : 'border-outline-gray-3 text-ink-gray-8'"
        >
          <span v-if="isRecords" class="size-3 lucide-check" aria-hidden="true" />
          <template v-else>1</template>
        </span>

        <div v-if="isRecords" class="flex items-center gap-2 -my-1.5">
          <span class="text-ink-gray-8 text-base-medium">{{ domain.trim() }}</span>
          <Button variant="ghost" size="sm" class="ml-auto" @click="changeDomain">Change</Button>
        </div>

        <div v-else class="gap-4 grid" :class="emailRequired && 'grid-cols-2'">
          <TextInput
            v-model="domain"
            label="Domain"
            placeholder="www.example.com"
            :error="error"
            required
            @keydown.enter="continueAdd"
          />

          <TextInput
            v-if="emailRequired"
            v-model="email"
            type="email"
            label="Let's Encrypt email"
            placeholder="you@example.com"
            required
            @keydown.enter="continueAdd"
          />
        </div>
      </li>

      <li class="relative grid grid-cols-[1.25rem_minmax(0,1fr)] gap-x-3">
        <span
          class="flex justify-center items-center border rounded-full size-5 text-xs-medium"
          :class="recordsMarker.tone"
        >
          <span
            v-if="recordsMarker.icon"
            :class="[recordsMarker.icon, recordsMarker.iconSize ?? 'size-3']"
            aria-hidden="true"
          />
          <template v-else>2</template>
        </span>

        <p v-if="!isRecords" class="text-ink-gray-5 text-base">DNS record</p>

        <div v-else-if="dnsRecords.length" class="flex flex-col gap-3">
          <div class="flex items-baseline gap-2">
            <p class="text-ink-gray-8 text-base-medium">DNS record</p>
            <p class="text-ink-gray-5 text-sm">
              {{ dnsRecords.length > 1 ? 'Add either one at your domain provider' : 'Add it at your domain provider' }}
            </p>
          </div>

          <Table :columns="DNS_RECORD_COLUMNS" :rows="dnsRecords">
            <template #type="{ row }">
              <span class="text-ink-gray-7 text-base">{{ row.type }}</span>
            </template>

            <template #host="{ row }">
              <span class="text-ink-gray-7 text-base">{{ row.host }}</span>
            </template>

            <template #value="{ row }">
              <span class="flex justify-between items-center gap-2 text-ink-gray-8 text-base">
                {{ row.value }}
                <CopyBtn class="text-ink-gray-5 hover:text-ink-gray-8" :text="row.value" />
              </span>
            </template>
          </Table>

          <ErrorMessage v-if="error" :message="error" />
          <p v-else class="text-ink-gray-5 text-sm">DNS can take a few minutes to update</p>
        </div>

        <div v-else class="flex flex-col gap-2">
          <div class="flex items-baseline gap-2">
            <p class="text-ink-gray-8 text-base-medium">DNS record</p>
            <p class="text-ink-gray-5 text-sm">None needed</p>
          </div>

          <ErrorMessage v-if="error" :message="error" />
        </div>
      </li>
    </ol>

    <template #actions>
      <div class="flex items-center gap-2">
        <Button variant="subtle" class="ml-auto" @click="show = false">Cancel</Button>
        <Button
          v-if="!isRecords"
          variant="solid"
          :loading="continuing"
          :disabled="!canContinue"
          @click="continueAdd"
        >
          Continue
        </Button>
        <Button v-else variant="solid" :loading="adding" @click="confirmAdd">
          {{ dnsRecords.length ? (error ? 'Verify again' : 'Verify DNS') : 'Register' }}
        </Button>
      </div>
    </template>
  </Dialog>
</template>

<style scoped>
.step-rail:not(:last-child)::before {
  content: "";
  position: absolute;
  top: 28px;
  bottom: 4px;
  left: 9.5px;
  width: 1px;
  background: var(--outline-gray-6);
}

.step-rail-open:not(:last-child)::before {
  background: repeating-linear-gradient(
    to bottom,
    var(--outline-gray-5) 0 1px,
    transparent 1px 6px
  );
}
</style>
