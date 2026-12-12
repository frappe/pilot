<script setup lang="ts">
import { computed, ref, watch } from 'vue'

import { apiErrorMessage } from '@/api/client'
import { sitesApi } from '@/api/sites'
import ActionDialog from '@/components/common/ActionDialog.vue'
import { errorMessage } from '@/utils/error'

interface Props {
  siteName: string
  domain?: string
}

const props = withDefaults(defineProps<Props>(), {
  domain: '',
})
const emit = defineEmits(['removed'])

const show = defineModel({ default: false })

const subject = computed(() => ({
  label: props.domain,
  description: props.siteName,
  icon: 'lucide-globe-lock',
}))

const error = ref('')
const removing = ref(false)

watch(show, (open) => {
  if (open) error.value = ''
})

const confirmRemove = async () => {
  error.value = ''
  removing.value = true
  try {
    const data = await sitesApi.domains.remove(props.siteName, props.domain)
    if (!data.task_id) {
      error.value = apiErrorMessage(data, 'Failed to remove domain.')
      return
    }
    show.value = false
    emit('removed')
  } catch (e) {
    error.value = errorMessage(e, 'Failed to remove domain.')
  } finally {
    removing.value = false
  }
}
</script>

<template>
  <ActionDialog
    v-model:open="show"
    title="Remove domain"
    :subject="subject"
    :error="error"
    confirm-label="Remove domain"
    confirm-theme="red"
    :loading="removing"
    @confirm="confirmRemove"
  >
    <p class="text-p-base text-ink-gray-6">The site stops serving this domain.</p>
  </ActionDialog>
</template>
