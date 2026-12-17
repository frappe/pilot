import { computed, h, ref } from 'vue'
import { useRouter } from 'vue-router'
import { useColorScheme } from 'frappe-ui'

import { authApi } from '@/api/auth'
import { benchesApi } from '@/api/benches'
import { useSession } from '@/composables/auth/useSession'
import type { BenchResource } from '@/types/benches'
import { canOpenBench, isCurrentBench, openBench } from '@/utils/benchLinks'

// dialogs
const showBenches = ref(false)
const showNewBench = ref(false)
const cloneBenchSource = ref('')
const showCloneBench = ref(false)

const benches = ref<BenchResource[]>([])

export const loadSwitchBenches = async () => {
  benches.value = await benchesApi.list()
}

// shared by mobile settings page & desktop sidebar
export const useAppMenu = () => {
  const router = useRouter()
  const { setColorScheme } = useColorScheme()
  const { session, centralServerUrl } = useSession()

  const benchOption = (bench: BenchResource) => {
    const current = isCurrentBench(bench, session.benchName)
    const dot = current ? 'bg-surface-green-7' : 'bg-surface-gray-4'

    return {
      label: bench.name,
      selected: current,
      disabled: !current && !canOpenBench(bench, session.benchName),
      slots: { prefix: () => h('span', { class: `size-2 rounded-full ${dot}` }) },
      onClick: () => canOpenBench(bench, session.benchName) && openBench(bench),
    }
  }

  const logout = async () => {
    await authApi.logout()
    window.location.reload()
  }

  const menuItems = computed(() => [
    ...(session.centralUrl
      ? [
          {
            label: 'Dashboard',
            icon: 'lucide-cloud',
            onClick: () => window.open(centralServerUrl(), '_blank', 'noopener'),
          },
        ]
      : []),
    {
      label: 'Settings',
      icon: 'lucide-cog',
      onClick: () => router.push({ name: 'Settings' }),
    },
    {
      label: 'Activity',
      icon: 'lucide-history',
      onClick: () => router.push({ name: 'Activity' }),
    },

    // Managing other benches is gated server-wide by admin.allow_bench_management.
    ...(session.allowBenchManagement
      ? [
          {
            label: 'Switch bench',
            icon: 'lucide-arrow-left-right',
            submenu: [
              { group: 'Benches', hideLabel: true, options: benches.value.map(benchOption) },
              {
                group: 'Actions',
                hideLabel: true,
                options: [
                  {
                    label: 'New bench',
                    icon: 'lucide-plus',
                    onClick: () => (showNewBench.value = true),
                  },
                  {
                    label: 'Manage benches',
                    icon: 'lucide-layers',
                    onClick: () => (showBenches.value = true),
                  },
                ],
              },
            ],
          },
        ]
      : []),
    {
      label: 'Theme',
      icon: 'lucide-sun-moon',
      submenu: [
        { label: 'Light', icon: 'lucide-sun', onClick: () => setColorScheme('light') },
        { label: 'Dark', icon: 'lucide-moon', onClick: () => setColorScheme('dark') },
        { label: 'System', icon: 'lucide-monitor', onClick: () => setColorScheme('system') },
      ],
    },
    { label: 'Logout', icon: 'lucide-log-out', onClick: logout },
  ])

  return {
    menuItems,
    benches,
    showBenches,
    showNewBench,
    cloneBenchSource,
    showCloneBench,
    logout,
    session,
  }
}
