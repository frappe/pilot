<script setup lang="ts">
import { Textarea } from 'frappe-ui'
import { computed, watch } from 'vue'

import ActionDialog from '@/components/common/ActionDialog.vue'
import { useAdminLogin } from '@/composables/sites/useAdminLogin'

interface Props {
  siteName: string
}

const props = defineProps<Props>()

const show = defineModel({ default: false })

const subject = computed(() => ({
  label: props.siteName,
  description: 'Opens the desk in a new tab',
  icon: 'lucide-log-in',
}))

const { reason, error, isLoggingIn, reset, logIn } = useAdminLogin(() => props.siteName)

watch(show, (open) => {
  if (open) reset()
})

const confirm = async () => {
  if (await logIn()) show.value = false
}
</script>

<template>
  <ActionDialog
    v-model:open="show"
    title="Login as admin"
    :subject="subject"
    :error="error"
    confirm-label="Log in"
    :loading="isLoggingIn"
    @confirm="confirm"
  >
    <Textarea
      v-model="reason"
      label="Reason"
      :rows="3"
      :maxlength="500"
      placeholder="Investigating ticket 1042"
    />

    <p class="text-p-sm text-ink-gray-5">Shared in the login alert</p>
  </ActionDialog>
</template>
