<script setup lang="ts">
import { Button, TabButtons, Textarea, TextInput } from 'frappe-ui'
import { computed, ref, watch } from 'vue'
import { vpnApi } from '@/api/vpn'
import ActionDialog from '@/components/common/ActionDialog.vue'
import { useVpn } from '@/composables/vpn/useVpn'
import { errorMessage } from '@/utils/error'

type Kind = 'wireguard' | 'address'

interface Props {
  /** Shows only this kind, such as for a new file of the WireGuard VPN. */
  only?: Kind
}

const props = defineProps<Props>()
const open = defineModel<boolean>('open', { required: true })

const KINDS = [
  { label: 'WireGuard', value: 'wireguard' },
  { label: 'Fixed address', value: 'address' },
]

const { vpn } = useVpn()
const kind = ref<Kind>('wireguard')
const name = ref('')
const file = ref('')
const address = ref('')
const error = ref('')
const saving = ref(false)
const fileInput = ref<HTMLInputElement | null>(null)

const isReplacing = computed(() => props.only === 'wireguard' && !!vpn.value?.wireguard)
const isReady = computed(
  () => name.value.trim() && (kind.value === 'wireguard' ? file.value : address.value).trim(),
)

watch(open, (isOpen) => {
  if (!isOpen) return
  kind.value = props.only ?? 'wireguard'
  name.value = isReplacing.value ? (vpn.value?.wireguard?.name ?? '') : ''
  file.value = address.value = error.value = ''
})

const readFile = async (event: Event) => {
  const [chosen] = (event.target as HTMLInputElement).files ?? []
  if (!chosen) return
  file.value = await chosen.text()
  name.value ||= chosen.name.replace(/\.conf$/, '')
}

const save = async () => {
  saving.value = true
  error.value = ''
  try {
    vpn.value =
      kind.value === 'wireguard'
        ? await vpnApi.connect(name.value, file.value)
        : await vpnApi.addNetwork(name.value, address.value)
    open.value = false
  } catch (caught) {
    error.value = errorMessage(caught, 'Could not add the VPN.')
  } finally {
    saving.value = false
  }
}
</script>

<template>
  <ActionDialog
    v-model:open="open"
    :title="isReplacing ? 'Replace the WireGuard file' : 'Connect a VPN'"
    :confirm-label="kind === 'wireguard' ? 'Connect' : 'Add'"
    :error="error"
    :loading="saving"
    :disabled="!isReady"
    @confirm="save"
  >
    <div class="space-y-4">
      <TabButtons v-if="!only" v-model="kind" :options="KINDS" />
      <TextInput v-model="name" label="Name" required placeholder="Office VPN" />

      <template v-if="kind === 'wireguard'">
        <Textarea
          v-model="file"
          label="WireGuard file"
          required
          :rows="8"
          class="font-mono"
          spellcheck="false"
          :placeholder="'[Interface]\nPrivateKey = …\nAddress = 10.8.0.12/32\n\n[Peer]\n…'"
        />
        <input
          ref="fileInput"
          type="file"
          accept=".conf,text/plain"
          class="hidden"
          @change="readFile"
        />
        <Button icon-left="lucide-upload" @click="fileInput?.click()">Choose file</Button>
      </template>

      <TextInput
        v-else
        v-model="address"
        label="Address"
        required
        placeholder="203.0.113.7"
        description="The public address that your VPN or office uses."
      />
    </div>
  </ActionDialog>
</template>
