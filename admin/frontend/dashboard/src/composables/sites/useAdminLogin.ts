import { toast } from 'frappe-ui'
import { ref } from 'vue'

import { sitesApi } from '@/api/sites'
import { errorMessage } from '@/utils/error'
import { openSiteLink } from '@/utils/siteLogin'

/** Open a site's desk as admin, with an optional reason for the login alert. */
export const useAdminLogin = (siteName: () => string) => {
  const reason = ref('')
  const error = ref('')
  const isLoggingIn = ref(false)

  const reset = () => {
    reason.value = ''
    error.value = ''
  }

  const logIn = async () => {
    error.value = ''
    isLoggingIn.value = true
    try {
      await openSiteLink(() => sitesApi.loginLink(siteName(), reason.value.trim()), {
        onHint: (hint) => toast.info(hint),
      })
      return true
    } catch (caught) {
      error.value = errorMessage(caught, 'Could not log in as admin')
      return false
    } finally {
      isLoggingIn.value = false
    }
  }

  return { reason, error, isLoggingIn, reset, logIn }
}
