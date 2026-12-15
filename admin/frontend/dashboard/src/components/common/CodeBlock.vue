<script setup lang="ts">
import CopyBtn from '@/components/common/CopyBtn.vue'

interface Props {
  code: string
  copyable?: boolean
}

withDefaults(defineProps<Props>(), { copyable: true })
</script>

<template>
  <div class="relative">
    <pre
      class="bg-surface-gray-2 p-3 rounded-5 max-h-80 overflow-auto font-mono text-ink-gray-8 text-p-sm break-words whitespace-pre-wrap"
      :class="{ 'pr-10': copyable }"
    ><slot>{{ code }}</slot></pre>

    <CopyBtn
      v-if="copyable"
      :text="code"
      class="top-3 right-3 absolute text-ink-gray-5 hover:text-ink-gray-8 transition-colors"
    />
  </div>
</template>
