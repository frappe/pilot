import { type MaybeRefOrGetter, ref, toValue, watch } from 'vue'
import { sitesApi } from '@/api/sites'
import { relativeTime } from '@/utils/time'

export const useLastBackup = (
  site: MaybeRefOrGetter<string>,
  isOpen: MaybeRefOrGetter<boolean>,
) => {
  const label = ref('')

  watch(
    () => (toValue(isOpen) ? toValue(site) : ''),
    async (name) => {
      if (!name) return

      label.value = 'Checking last backup'

      try {
        const [backup] = await sitesApi.backups.list(name, 1)

        label.value = backup ? `Last backup ${relativeTime(backup.created_at)}` : 'No backups yet'
      } catch {
        label.value = ''
      }
    },
  )

  return label
}
