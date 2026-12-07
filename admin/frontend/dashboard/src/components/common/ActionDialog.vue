<script setup lang="ts">
import { Avatar, Button, type ButtonProps, Dialog, type DialogSize, ErrorMessage } from 'frappe-ui'

import AppIcon from '@/components/apps/AppIcon.vue'

// `icon` picks a lucide tile, otherwise the app logo is used via { name, logo }.
interface ActionSubject {
  label?: string
  name?: string
  badge?: string
  description?: string
  icon?: string
  logo?: string | null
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
  <Dialog v-model="open" :title="title" :size="size">
    <div class="space-y-4">
      <slot name="subject">
        <div v-if="subject" class="flex items-center gap-3">
          <Avatar v-if="subject.icon" size="xl" shape="square">
            <span class="size-4 text-ink-gray-7" :class="subject.icon" />
          </Avatar>

          <AppIcon
            v-else
            :name="subject.name || subject.label || ''"
            :label="subject.label"
            :logo="subject.logo || ''"
            size="xl"
          />
          <div class="min-w-0">
            <div class="flex items-center gap-1.5">
              <p class="font-medium text-ink-gray-8 truncate">{{ subject.label }}</p>
              <span v-if="subject.badge" class="text-ink-gray-5 text-xs shrink-0">
                {{ subject.badge }}
              </span>
            </div>

            <p v-if="subject.description" class="text-ink-gray-5 text-p-sm line-clamp-2">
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
        <Button variant="subtle" @click="open = false">{{ cancelLabel }}</Button>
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
