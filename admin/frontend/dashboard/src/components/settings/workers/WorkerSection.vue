<script setup lang="ts">
import { Button } from 'frappe-ui'

defineProps<{
  title: string
  description: string
  dirty: boolean
  saving: boolean
  invalid: boolean
  // Shown beside the buttons after a failed save.
  note?: string
  saveLabel?: string
}>()

defineEmits<{ discard: []; save: [] }>()
</script>

<template>
  <section class="px-3 py-3.5">
    <form @submit.prevent="$emit('save')">
      <div class="flex flex-wrap justify-between items-center gap-x-6 gap-y-2 mb-3">
        <div class="flex flex-col flex-1 gap-1 min-w-0 basis-64">
          <h4 class="text-base-medium text-ink-gray-8">{{ title }}</h4>
          <p class="text-ink-gray-6 text-p-sm">{{ description }}</p>
        </div>

        <!-- Discard and Save appear once the section has unsaved edits. -->
        <div v-if="dirty" class="flex flex-wrap justify-end items-center gap-2 max-w-full">
          <span v-if="note" class="text-ink-red-5 text-p-sm" role="alert">{{ note }}</span>
          <Button variant="ghost" label="Discard" :disabled="saving" @click="$emit('discard')" />
          <Button
            variant="subtle"
            theme="gray"
            type="submit"
            :label="saveLabel || 'Save'"
            :disabled="invalid"
            :loading="saving"
          />
        </div>
      </div>

      <slot />
    </form>
  </section>
</template>
