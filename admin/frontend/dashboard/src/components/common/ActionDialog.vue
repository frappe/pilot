<script setup lang="ts">
import { Button, type ButtonProps, Dialog, type DialogSize, ErrorMessage } from 'frappe-ui'

import AppIcon from '@/components/apps/AppIcon.vue'

// `icon` picks a lucide tile, otherwise the app logo is used via { name, logo }.
interface ActionSubject {
  label?: string
  name?: string
  badge?: string
  description?: string
  icon?: string
  logo?: string | null
  mono?: boolean
}

interface ActionWarning {
  title: string
  message?: string
}

interface Props {
  title: string
  size?: DialogSize
  subject?: ActionSubject | null
  warning?: ActionWarning | null
  error?: string
  confirmLabel: string
  confirmTheme?: ButtonProps['theme']
  cancelLabel?: string
  loading?: boolean
  disabled?: boolean
  hideActions?: boolean
}

withDefaults(defineProps<Props>(), {
  size: 'md',
  subject: null,
  warning: null,
  error: '',
  confirmTheme: 'gray',
  cancelLabel: 'Cancel',
  loading: false,
  disabled: false,
  hideActions: false,
})

const open = defineModel<boolean>('open')
const emit = defineEmits(['confirm'])
</script>

<template>
  <Dialog
    v-model="open"
    :title="title"
    :size="size"
    :dismissible="!loading"
    :show-close-button="!loading"
  >
    <div class="space-y-4">
      <slot name="subject">
        <div v-if="subject" class="flex items-center gap-3">
          <span
            v-if="subject.icon"
            class="grid size-8 shrink-0 place-items-center rounded-3 bg-surface-gray-2"
          >
            <span class="size-4 text-ink-gray-6" :class="subject.icon" aria-hidden="true" />
          </span>

          <AppIcon
            v-else
            :name="subject.name || subject.label || ''"
            :label="subject.label"
            :logo="subject.logo || ''"
            size="xl"
          />

          <div class="flex min-w-0 flex-col gap-1">
            <p
              class="truncate text-base-medium text-ink-gray-8"
              :class="{ 'font-mono': subject.mono }"
            >
              {{ subject.label }}
              <span v-if="subject.badge" class="ml-1 text-sm text-ink-gray-5">
                {{ subject.badge }}
              </span>
            </p>

            <p v-if="subject.description" class="truncate text-sm text-ink-gray-5">
              {{ subject.description }}
            </p>
          </div>
        </div>
      </slot>

      <slot />

      <div v-if="warning" class="flex items-start gap-2.5 rounded-4 bg-surface-gray-2 p-3">
        <span class="mt-px size-4 text-ink-red-5 lucide-triangle-alert shrink-0" />

        <p class="min-w-0 text-p-sm text-ink-gray-6">
          <span class="text-sm-medium text-ink-gray-8">{{ warning.title }}</span>
          {{ warning.message }}
        </p>
      </div>

      <slot name="after-warning" />

      <ErrorMessage v-if="error" :message="error" />
    </div>

    <template v-if="!hideActions" #actions>
      <div class="flex justify-end gap-2">
        <Button variant="subtle" :disabled="loading" @click="open = false">
          {{ cancelLabel }}
        </Button>
        <Button
          variant="solid"
          :theme="confirmTheme"
          :loading="loading"
          :disabled="disabled"
          @click="emit('confirm')"
        >
          {{ confirmLabel }}
        </Button>
      </div>
    </template>
  </Dialog>
</template>
