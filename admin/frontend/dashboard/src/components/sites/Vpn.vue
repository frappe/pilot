<script setup lang="ts">
import { Badge, Button, ErrorMessage, LoadingText, Select, TextInput, toast } from 'frappe-ui'
import { computed, onMounted, ref, useTemplateRef, watch } from 'vue'
import { vpnApi } from '@/api/vpn'
import ActionDialog from '@/components/common/ActionDialog.vue'
import AccessRules from '@/components/sites/vpn/AccessRules.vue'
import type { SiteVpnAccess, SiteVpnRules, VpnAccessDecision } from '@/types/vpn'
import { errorMessage } from '@/utils/error'
import { ACCESS_LABELS, isIncomplete, ruleName } from '@/utils/vpnRules'

interface Props {
  siteName: string
}

const props = defineProps<Props>()

const saved = ref<SiteVpnAccess | null>(null)
const draft = ref<SiteVpnRules>({ default: 'everyone', rules: [] })
const loadError = ref('')
const saveError = ref('')
const saving = ref(false)
const isConfirming = ref(false)
const rulesEditor = useTemplateRef('rulesEditor')

const toDraft = ({ default: fallback, rules }: SiteVpnRules): SiteVpnRules =>
  JSON.parse(JSON.stringify({ default: fallback, rules }))
const isDirty = computed(
  () => !!saved.value && JSON.stringify(toDraft(saved.value)) !== JSON.stringify(draft.value),
)
const canSave = computed(() => !draft.value.rules.some(isIncomplete))

const show = (access: SiteVpnAccess) => {
  saved.value = access
  draft.value = toDraft(access)
}

const save = async () => {
  saving.value = true
  saveError.value = ''
  try {
    show(await vpnApi.site.save(props.siteName, draft.value))
    toast.success('Access updated')
  } catch (caught) {
    saveError.value = errorMessage(caught, 'Could not save the rules.')
  } finally {
    saving.value = false
    isConfirming.value = false
  }
}

const requestSave = () => {
  const isClosing = draft.value.default === 'vpn' && saved.value?.default !== 'vpn'
  if (isClosing) isConfirming.value = true
  else save()
}

const isTesting = ref(false)
const method = ref('GET')
const path = ref('/')
const decision = ref<VpnAccessDecision | null>(null)
const testError = ref('')
const decidedBy = computed(() => {
  const index = decision.value?.rule
  return index == null ? 'All other requests' : ruleName(draft.value.rules[index])
})

watch([draft, method, path], () => (decision.value = null), { deep: true })

const runTest = async () => {
  testError.value = ''
  try {
    decision.value = await vpnApi.site.test(props.siteName, draft.value, method.value, path.value)
  } catch (caught) {
    testError.value = errorMessage(caught, 'Could not test the request.')
  }
}

onMounted(async () => {
  try {
    show(await vpnApi.site.get(props.siteName))
  } catch (caught) {
    loadError.value = errorMessage(caught, 'Could not load the rules.')
  }
})
</script>

<template>
  <div class="mx-auto max-w-[860px]">
    <ErrorMessage v-if="loadError" class="py-8" :message="loadError" />
    <LoadingText v-else-if="!saved" class="justify-center py-8" />

    <section v-else class="flex flex-col gap-3">
      <header class="flex items-center gap-2 h-7">
        <span class="size-4 text-ink-gray-5 lucide-shield" />
        <h2 class="text-base-medium text-ink-gray-8">Access</h2>
        <Button
          class="ml-auto"
          icon-left="lucide-flask-conical"
          :active="isTesting"
          @click="isTesting = !isTesting"
        >
          Test
        </Button>
        <Button icon-left="lucide-plus" @click="rulesEditor?.addRule()">Add rule</Button>
      </header>

      <AccessRules
        ref="rulesEditor"
        v-model="draft"
        :operators="saved.operators"
        :methods="saved.methods"
      />

      <form v-if="isTesting" class="flex flex-wrap items-center gap-2" @submit.prevent="runTest">
        <Select
          v-model="method"
          side="bottom"
          class="w-28"
          aria-label="Method"
          :options="saved.methods.map((value) => ({ label: value, value }))"
        />
        <TextInput
          v-model="path"
          class="flex-1 min-w-48"
          aria-label="Path to test"
          placeholder="/shop/cart"
        />
        <Button type="submit" :disabled="!canSave || !path.startsWith('/')">Test request</Button>
        <p v-if="decision" class="flex items-center gap-2 w-full text-ink-gray-6 text-p-sm">
          <Badge :theme="decision.access === 'vpn' ? 'amber' : 'green'">
            {{ ACCESS_LABELS[decision.access] }}
          </Badge>
          <span class="truncate">{{ decidedBy }}</span>
        </p>
        <ErrorMessage v-if="testError" class="w-full" :message="testError" />
      </form>

      <ErrorMessage v-if="saveError" :message="saveError" />

      <div v-if="isDirty" class="flex justify-end">
        <Button variant="solid" :loading="saving" :disabled="!canSave" @click="requestSave">
          Save changes
        </Button>
      </div>
    </section>

    <ActionDialog
      v-model:open="isConfirming"
      title="Close this site to the public?"
      confirm-label="Close to the public"
      :loading="saving"
      @confirm="save"
    >
      <p class="text-ink-gray-7 text-p-base">
        Only devices on your VPN can open <strong>{{ siteName }}</strong>. These stop, unless a rule
        opens them to everyone:
      </p>
      <ul class="mt-3 pl-5 text-ink-gray-7 text-p-base list-disc">
        <li>Webhooks and API calls from other services</li>
        <li>The mobile app on a phone without the VPN</li>
        <li>PDF files that load images from this site</li>
      </ul>
    </ActionDialog>
  </div>
</template>
