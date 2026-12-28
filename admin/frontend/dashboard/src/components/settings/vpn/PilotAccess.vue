<script setup lang="ts">
import { toast } from 'frappe-ui'
import { ref } from 'vue'
import { vpnApi } from '@/api/vpn'
import ActionDialog from '@/components/common/ActionDialog.vue'
import CopyBtn from '@/components/common/CopyBtn.vue'
import SettingsSwitch from '@/components/settings/SettingsSwitch.vue'
import { useSession } from '@/composables/auth/useSession'
import { useVpn } from '@/composables/vpn/useVpn'
import type { Vpn } from '@/types/vpn'
import { errorMessage } from '@/utils/error'

interface Props {
  state: Vpn
}

defineProps<Props>()

const RESCUE_COMMAND = 'pilot admin allow-public-access'
const host = window.location.host

const { vpn } = useVpn()
const { session } = useSession()
const isConfirming = ref(false)
const saving = ref(false)
const error = ref('')

const set = async (isVpnOnly: boolean) => {
  saving.value = true
  error.value = ''
  try {
    vpn.value = await vpnApi.setPilotVpnOnly(isVpnOnly)
    isConfirming.value = false
    toast.success(isVpnOnly ? 'Pilot is open only on the VPN' : 'Pilot is open to everyone')
  } catch (caught) {
    error.value = errorMessage(caught, 'Could not change who can open Pilot.')
    if (!isVpnOnly) toast.error(error.value)
  } finally {
    saving.value = false
  }
}

const toggle = (isVpnOnly: boolean) => {
  error.value = ''
  if (isVpnOnly) isConfirming.value = true
  else set(false)
}
</script>

<template>
  <SettingsSwitch
    label="Open Pilot only on the VPN"
    :description="
      state.is_on_vpn || state.is_pilot_vpn_only
        ? 'This also closes the Pilot sign-in on your sites.'
        : `You are not on the VPN. Open ${host} through the VPN first.`
    "
    :disabled="saving || (!state.is_on_vpn && !state.is_pilot_vpn_only)"
    :model-value="state.is_pilot_vpn_only"
    @update:model-value="toggle"
  />

  <ActionDialog
    v-model:open="isConfirming"
    title="Close Pilot to the public?"
    confirm-label="Close Pilot"
    :error="error"
    :loading="saving"
    @confirm="set(true)"
  >
    <div class="space-y-4 text-ink-gray-7 text-p-base">
      <p>
        Only devices on your VPN can open <strong>{{ host }}</strong>.
        <template v-if="session.centralEnabled">
          Frappe Cloud can still manage this server, so protect that account too.
        </template>
      </p>
      <div class="space-y-1.5">
        <p>If the VPN stops, run this on the server:</p>
        <p class="flex items-center gap-2 px-3 py-2 bg-surface-gray-2 rounded-5">
          <code class="flex-1 text-sm">{{ RESCUE_COMMAND }}</code>
          <CopyBtn :text="RESCUE_COMMAND" />
        </p>
      </div>
    </div>
  </ActionDialog>
</template>
