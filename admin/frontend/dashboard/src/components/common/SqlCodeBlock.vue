<script setup lang="ts">
import { computed } from 'vue'

import CodeBlock from '@/components/common/CodeBlock.vue'

interface Props {
  code: string
  copyable?: boolean
}

const props = withDefaults(defineProps<Props>(), { copyable: true })

const keywords = new Set(
  `SELECT FROM WHERE AND OR NOT IN IS NULL AS ON JOIN LEFT RIGHT INNER OUTER GROUP BY ORDER HAVING
  LIMIT OFFSET UNION ALL DISTINCT INSERT INTO VALUES UPDATE SET DELETE CREATE ALTER DROP TABLE INDEX
  FOR LIKE BETWEEN CASE WHEN THEN ELSE END ASC DESC EXISTS SHOW`.split(/\s+/),
)

const tokens = /('(?:[^'\\]|\\.|'')*'|"(?:[^"\\]|\\.)*"|`[^`]*`|\b\d+(?:\.\d+)?\b|\b[A-Za-z_]+\b)/

const toneFor = (token: string) => {
  if (/^['"`]/.test(token)) return 'text-ink-amber-8'
  if (/^\d/.test(token)) return 'text-ink-purple-7'
  if (keywords.has(token.toUpperCase())) return 'text-ink-orange-7'

  return ''
}

const parts = computed(() =>
  props.code.split(tokens).map((text, index) => ({ text, tone: index % 2 ? toneFor(text) : '' })),
)
</script>

<template>
  <CodeBlock :code="code" :copyable="copyable">
    <span v-for="(part, index) in parts" :key="index" :class="part.tone">{{ part.text }}</span>
  </CodeBlock>
</template>
