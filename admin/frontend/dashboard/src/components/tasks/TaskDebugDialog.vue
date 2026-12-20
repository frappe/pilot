<script setup lang="ts">
import { computed, onBeforeUnmount, ref, watch } from 'vue'
import { Alert, Button, Dialog, LoadingText } from 'frappe-ui'
import { markdownToHTML } from 'frappe-ui/markdown'
import DOMPurify from 'dompurify'

import CodeBlock from '@/components/common/CodeBlock.vue'

import { tasksApi } from '@/api/tasks'
import type { DebugDeltaEvent, DebugDoneEvent, DebugErrorEvent } from '@/types/tasks'

interface Props {
  taskId: string
}

const props = defineProps<Props>()
const show = defineModel({ type: Boolean, default: false })

const text = ref('')
// frappe-ui renders the markdown; sanitize because LLM output is model-generated.
const renderMarkdown = (markdown: string) => DOMPurify.sanitize(markdownToHTML(markdown))

const parts = computed(() =>
  text.value
    .split(/(```[^\n]*\n[\s\S]*?(?:```|$))/)
    .flatMap((part): { code?: string; html?: string }[] => {
      const code = part.match(/^```[^\n]*\n([\s\S]*?)(?:\n?```)?$/)

      if (code) return [{ code: code[1] }]

      return part.trim() ? [{ html: renderMarkdown(part) }] : []
    }),
)
const streaming = ref(false)
const error = ref('')
let source: EventSource | null = null

const close = () => {
  if (source) {
    source.close()
    source = null
  }
  streaming.value = false
}

// Answers are cached per task, so reopening replays the previous one instantly.
// `refresh` asks the model again and replaces it.
const start = ({ refresh = false } = {}) => {
  close()
  text.value = ''
  error.value = ''
  streaming.value = true
  source = new EventSource(tasksApi.debugUrl(props.taskId, refresh))
  source.onmessage = (message) => {
    let event: DebugDeltaEvent | DebugDoneEvent | DebugErrorEvent
    try {
      event = JSON.parse(message.data)
    } catch {
      return
    }
    if (event.type === 'delta') {
      text.value += event.text
    } else if (event.type === 'done') {
      close()
    } else if (event.type === 'error') {
      error.value = event.message || 'AI debugging failed.'
      close()
    }
  }
  source.onerror = () => {
    if (source?.readyState !== EventSource.CLOSED) return
    if (!text.value) error.value = 'Could not reach the AI assistant.'
    close()
  }
}

watch(show, (open) => (open ? start() : close()))
onBeforeUnmount(close)
</script>

<template>
  <Dialog v-model="show" title="Debug with AI Assistant" size="2xl">
    <div class="space-y-3">
      <LoadingText
        v-if="streaming && !text"
        text="Analyzing the failure…"
        class="justify-center py-10"
      />

      <Alert
        v-if="error"
        class="border border-outline-gray-2"
        theme="red"
        title="Couldn't debug this task"
        :dismissible="false"
      >
        <template #description>{{ error }}</template>
      </Alert>

      <div
        v-if="text"
        class="max-h-[60vh] overflow-y-auto prose prose-sm dark:prose-invert max-w-none"
      >
        <template v-for="(part, index) in parts" :key="index">
          <CodeBlock v-if="part.code !== undefined" :code="part.code" class="not-prose my-3" />
          <div v-else v-html="part.html" />
        </template>

        <span
          v-if="streaming"
          class="inline-block bg-ink-gray-6 ml-0.5 w-2 h-4 align-text-bottom animate-pulse"
        />
      </div>

      <div v-if="text || error" class="flex justify-end">
        <Button
          icon-left="lucide-refresh-cw"
          :loading="streaming"
          @click="start({ refresh: true })"
        >
          Regenerate
        </Button>
      </div>
    </div>
  </Dialog>
</template>
