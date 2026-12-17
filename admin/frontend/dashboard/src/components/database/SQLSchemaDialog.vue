<script setup lang="ts">
import { Button, Dialog, TextInput } from 'frappe-ui'
import { computed, ref, watch } from 'vue'

import Table from '@/components/common/Table.vue'

import type { TableSchema } from '@/types/database'

interface Props {
  schema?: TableSchema[]
}

const props = withDefaults(defineProps<Props>(), {
  schema: () => [],
})
const emit = defineEmits(['preview'])

const show = defineModel({ default: false })

const schemaColumns = [
  { key: 'name', label: 'Column', class: 'font-mono' },
  { key: 'type', label: 'Type', class: 'font-mono' },
]

const search = ref('')
const selected = ref<TableSchema | null>(null)

const filteredTables = computed(() => {
  const query = search.value.toLowerCase().trim()

  return props.schema.filter((table) => !query || table.name.toLowerCase().includes(query))
})

watch(show, (open) => {
  if (open) {
    search.value = ''
    selected.value = null
  }
})

const preview = (table: TableSchema) => {
  emit('preview', table.name)
  show.value = false
}
</script>

<template>
  <Dialog v-model="show" title="Tables" size="3xl">
    <div class="flex sm:flex-row flex-col gap-4 sm:h-[400px]">
      <aside
        class="flex flex-col gap-2 pb-2 sm:pb-0 sm:pr-4 border-b border-outline-gray-1.5 sm:border-r sm:border-b-0 sm:w-56 max-h-60 sm:max-h-none shrink-0"
      >
        <TextInput v-model="search" placeholder="Search tables" autocomplete="off">
          <template #prefix>
            <span class="size-4 text-ink-gray-5 lucide-search" />
          </template>
        </TextInput>

        <nav class="flex-1 space-y-0.5 -mr-2 pr-2 min-h-0 overflow-y-auto">
          <button
            v-for="table in filteredTables"
            :key="table.name"
            type="button"
            class="block px-2 rounded-4 w-full h-8 text-base text-left truncate transition-colors"
            :class="selected?.name === table.name ? 'bg-surface-gray-2 text-ink-gray-9' : 'text-ink-gray-7 hover:text-ink-gray-9'"
            @click="selected = table"
          >
            {{ table.name }}
          </button>

          <p v-if="!filteredTables.length" class="px-2 py-1.5 text-ink-gray-5 text-sm">
            No tables found
          </p>
        </nav>
      </aside>

      <div v-if="selected" class="flex flex-col flex-1 gap-3 min-w-0">
        <header class="flex items-center gap-2 h-7">
          <h3 class="text-ink-gray-8 text-base-medium truncate">{{ selected.name }}</h3>

          <span class="text-ink-gray-5 text-sm">{{ `${selected.columns.length} columns` }}</span>

          <Button
            class="ml-auto"
            variant="outline"
            icon-left="lucide-eye"
            label="Preview data"
            @click="preview(selected)"
          />
        </header>

        <Table
          class="flex-1"
          variant="plain"
          :row-height="36"
          :columns="schemaColumns"
          :rows="selected.columns"
        />
      </div>

      <p v-else class="flex flex-1 justify-center items-center py-6 text-ink-gray-5 text-sm">
        Pick a table to see its columns
      </p>
    </div>
  </Dialog>
</template>
