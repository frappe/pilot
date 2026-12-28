import { computed, ref } from 'vue'
import { vpnApi } from '@/api/vpn'
import type { Vpn } from '@/types/vpn'

// Shared, so the VPN tab of a site follows a change in the settings.
const vpn = ref<Vpn | null>(null)
const isVpnEnabled = computed(() => vpn.value?.is_enabled === true)

const loadVpn = async () => {
  vpn.value = await vpnApi.get()
}

export const useVpn = () => ({ vpn, isVpnEnabled, loadVpn })
