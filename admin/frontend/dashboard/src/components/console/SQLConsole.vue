<script setup lang="ts">
import { computed, ref, watch } from 'vue'
import { Alert, Button, Checkbox, Dialog, KeyboardShortcut, Select, TabButtons } from 'frappe-ui'

import ResizableEditor from '@/components/console/ResizableEditor.vue'
import SQLCodeEditor from '@/components/database/SQLCodeEditor.vue'
import SQLSchemaDialog from '@/components/database/SQLSchemaDialog.vue'
import SqlCodeBlock from '@/components/common/SqlCodeBlock.vue'
import Table from '@/components/common/Table.vue'
import { useLastBackup } from '@/composables/console/useLastBackup'

import { apiErrorMessage, hasApiError } from '@/api/client'
import { databaseApi } from '@/api/database'
import type { ExecutedQuery, TableSchema } from '@/types/database'
import { errorMessage } from '@/utils/error'

interface QueryResult extends ExecutedQuery {
  query: string
}

const props = defineProps<{ site: string; dbType: string }>()

// ── State ─────────────────────────────────────────────────────────────────────

const query = ref('')
const modeStr = ref('readonly')
const readOnly = computed(() => modeStr.value === 'readonly')
const running = ref(false)
const results = ref<QueryResult[]>([])
const activeTab = ref(0)
const error = ref('')
const showSchema = ref(false)
const schema = ref<TableSchema[]>([])
const editorRef = ref<InstanceType<typeof SQLCodeEditor> | null>(null)

const isReadWrite = computed({
  get: () => modeStr.value === 'readwrite',
  set: (value: boolean) => (modeStr.value = value ? 'readwrite' : 'readonly'),
})

const currentResult = computed(() => results.value[activeTab.value] || null)

const tabOptions = computed(() =>
  results.value.map((_result, i) => ({ label: `Query ${i + 1}`, value: i })),
)

// ── Pagination ────────────────────────────────────────────────────────────────

const page = ref(1)
const perPage = ref(10)
const pageOptions = [
  { label: '10', value: 10 },
  { label: '25', value: 25 },
  { label: '50', value: 50 },
  { label: '100', value: 100 },
]

const resultColumns = computed(() => {
  if (!currentResult.value) return []
  return [
    { key: 'sqlTableIndex', label: '#', class: 'w-8 tabular-nums text-ink-gray-4 text-xs' },
    // Keyed by position: `SELECT a.name, b.name` returns two columns called name.
    ...currentResult.value.columns.map((c, j) => ({ key: `column${j}`, label: c })),
  ]
})

const paginatedRowObjects = computed<Record<string, unknown>[]>(() => {
  if (!currentResult.value) return []
  const { columns, rows } = currentResult.value
  const offset = (page.value - 1) * perPage.value
  return rows.slice(offset, offset + perPage.value).map((row, i) => ({
    sqlTableIndex: offset + i + 1,
    ...Object.fromEntries(columns.map((_, j) => [`column${j}`, row[j]])),
  }))
})

const totalPages = computed(() =>
  currentResult.value ? Math.ceil(currentResult.value.row_count / perPage.value) : 0,
)

const rowRange = computed(() => {
  if (!currentResult.value) return ''
  const start = (page.value - 1) * perPage.value + 1
  const end = Math.min(page.value * perPage.value, currentResult.value.row_count)
  return currentResult.value.row_count ? `${start}–${end}` : '0–0'
})

// ── Query execution ───────────────────────────────────────────────────────────

const showConfirm = ref(false)
const pendingQuery = ref('')
const lastBackup = useLastBackup(() => props.site, showConfirm)

const runQuery = () => {
  const raw = editorRef.value?.getQueryToRun() ?? query.value
  if (!raw?.trim()) return
  if (!readOnly.value) {
    pendingQuery.value = raw
    showConfirm.value = true
    return
  }
  executeQuery(raw)
}

const confirmRunQuery = () => {
  showConfirm.value = false
  executeQuery(pendingQuery.value)
}

// MariaDB quotes identifiers with backticks; Postgres and SQLite use the
// standard double-quote (MariaDB treats double quotes as a string literal
// unless ANSI_QUOTES is set, so backticks aren't a safe cross-engine default).
const quoteIdentifier = (name: string, dbType: string) => {
  return dbType === 'mariadb' ? `\`${name}\`` : `"${name}"`
}

const previewTable = (tableName: string) => {
  modeStr.value = 'readonly'
  query.value = `SELECT * FROM ${quoteIdentifier(tableName, props.dbType)} LIMIT 100;`
  executeQuery(query.value)
}

const executeQuery = async (raw: string) => {
  if (!raw?.trim()) return
  const statements = raw
    .split(';')
    .map((s) => s.trim())
    .filter(Boolean)
  if (!statements.length) return

  running.value = true
  error.value = ''
  results.value = []
  activeTab.value = 0
  page.value = 1

  try {
    const executed: QueryResult[] = []
    for (const stmt of statements) {
      const data = await databaseApi.execute(props.site, stmt, readOnly.value)
      if (hasApiError(data)) throw new Error(apiErrorMessage(data, 'Query failed.'))
      executed.push({ ...data, query: stmt })
    }
    results.value = executed
    if (!readOnly.value) refreshSchema()
  } catch (caught) {
    error.value = errorMessage(caught, 'Query failed')
  } finally {
    running.value = false
  }
}

// ── CSV export ────────────────────────────────────────────────────────────────

const exportCsv = () => {
  if (!currentResult.value) return
  const { columns, rows } = currentResult.value
  const escape = (v: unknown) => {
    if (v === null) return ''
    const s = String(v)
    return s.includes(',') || s.includes('"') || s.includes('\n') ? `"${s.replace(/"/g, '""')}"` : s
  }
  const csv = [columns.join(','), ...rows.map((r) => r.map(escape).join(','))].join('\n')
  const a = Object.assign(document.createElement('a'), {
    href: URL.createObjectURL(new Blob([csv], { type: 'text/csv' })),
    download: `${props.site}-query.csv`,
  })
  a.click()
  URL.revokeObjectURL(a.href)
}

// ── Schema ────────────────────────────────────────────────────────────────────

const refreshSchema = async () => {
  try {
    const data = await databaseApi.schema(props.site)
    if (!hasApiError(data)) schema.value = data
  } catch {
    // keep last known schema on failure
  }
}

// ── Watchers ──────────────────────────────────────────────────────────────────

watch(
  () => props.site,
  (site) => {
    query.value = localStorage.getItem(`last_sql_query_${site}`) || ''
    results.value = []
    error.value = ''
    schema.value = []
    refreshSchema()
  },
  { immediate: true },
)

watch(query, (value) => {
  localStorage.setItem(`last_sql_query_${props.site}`, value)
})

watch(activeTab, () => {
  page.value = 1
})
watch(perPage, () => {
  page.value = 1
})
</script>

<template>
  <main class="flex flex-col h-[calc(100dvh-6.5rem)] md:h-[calc(100dvh-3rem)]">
    <ResizableEditor storage-key="console_sql_editor_height" quiet>
      <SQLCodeEditor
        ref="editorRef"
        v-model="query"
        :schema="schema"
        :db-type="dbType"
        @run="runQuery"
      />

      <template #footer>
        <footer class="flex flex-wrap items-center gap-2 bg-surface-gray-1 px-4 py-1.5">
          <Checkbox v-model="isReadWrite" size="xs" label="Read/Write" />

          <Button
            class="mr-auto"
            size="xs"
            variant="ghost"
            icon-left="lucide-table"
            :disabled="!schema.length"
            @click="showSchema = true"
          >
            Tables
            <template v-if="schema.length" #suffix>
              <span class="text-ink-gray-5 text-xs">{{ schema.length }}</span>
            </template>
          </Button>

          <KeyboardShortcut
            v-if="!running"
            combo="Mod+Enter"
            class="max-sm:hidden text-ink-gray-4"
          />

          <Button
            size="xs"
            variant="solid"
            icon-left="lucide-play"
            :loading="running"
            :disabled="!query.trim()"
            @click="runQuery"
          >
            Execute
          </Button>
        </footer>
      </template>
    </ResizableEditor>

    <section class="flex-1 space-y-3 pt-3 pb-10 pl-4 min-h-0 overflow-y-auto">
      <Alert
        v-if="error"
        class="border border-outline-gray-2"
        theme="red"
        title="Query failed"
        :dismissible="false"
      >
        <template #description>
          <p class="font-mono text-xs break-words whitespace-pre-wrap">{{ error }}</p>
        </template>
      </Alert>

      <template v-if="results.length && !error">
        <TabButtons
          v-if="results.length > 1"
          class="overflow-x-auto hover-scrollbar"
          v-model="activeTab"
          type="underline"
          :options="tabOptions"
        />

        <div v-if="currentResult" class="border rounded-4 overflow-hidden">
          <div
            v-if="!currentResult.columns.length"
            class="flex justify-center items-center gap-2 py-8 text-ink-gray-6 text-sm"
          >
            <span class="size-4 text-ink-green-3 lucide-check-circle" />
            Query executed successfully
            <span v-if="currentResult.affected_rows != null"
              >· {{ currentResult.affected_rows }} row(s) affected</span
            >
          </div>

          <template v-else>
            <Table height="h-auto" :columns="resultColumns" :rows="paginatedRowObjects">
              <template
                v-for="(_, j) in currentResult.columns"
                :key="j"
                #[`column${j}`]="{ row }"
              >
                <span v-if="row[`column${j}`] === null" class="text-ink-gray-3 italic">null</span>
                <span v-else class="block max-w-xs truncate">{{ row[`column${j}`] }}</span>
              </template>
            </Table>

            <p
              v-if="!paginatedRowObjects.length"
              class="flex justify-center items-center min-h-[320px] text-ink-gray-4 text-sm"
            >
              No rows returned.
            </p>

            <div
              v-if="currentResult.row_count"
              class="flex flex-wrap justify-between items-center gap-2 bg-surface-base px-1 py-1 border-t border-outline-gray-2"
            >
              <Button variant="ghost" size="xs" iconLeft="lucide-download" @click="exportCsv">
                Download as CSV
              </Button>

              <div class="flex items-center gap-3">
                <div
                  class="hidden sm:flex items-center gap-1.5 pr-3 border-r-2 border-outline-gray-2"
                >
                  <span class="text-ink-gray-5 text-xs shrink-0">Per Page</span>
                  <Select side="bottom" v-model="perPage" class="max-w-16" :options="pageOptions" />
                </div>

                <span
                  class="hidden sm:inline tabular-nums text-ink-gray-5 text-xs whitespace-nowrap"
                >
                  {{ rowRange }}
                  of {{ currentResult.row_count }} rows
                  <span v-if="currentResult.truncated">(truncated)</span>
                </span>

                <div class="flex items-center">
                  <Button
                    variant="ghost"
                    size="xs"
                    iconLeft="lucide-arrow-left"
                    :disabled="page <= 1"
                    @click="page--"
                    >Prev</Button
                  >
                  <Button
                    variant="ghost"
                    size="xs"
                    iconRight="lucide-arrow-right"
                    :disabled="page >= totalPages"
                    @click="page++"
                    >Next</Button
                  >
                </div>
              </div>
            </div>
          </template>
        </div>

        <details v-if="results.length > 1 && currentResult" class="group">
          <summary
            class="flex items-center gap-1.5 list-none text-ink-gray-5 hover:text-ink-gray-8 text-xs cursor-pointer"
          >
            <span class="size-4 transition-transform group-open:rotate-90 lucide-chevron-right" />
            View SQL Query
          </summary>

          <SqlCodeBlock class="mt-3" :code="currentResult.query" />
        </details>
      </template>
    </section>
  </main>

  <SQLSchemaDialog v-model="showSchema" :schema="schema" @preview="previewTable" />

  <Dialog v-model="showConfirm" title="Run in Read/Write mode" size="lg">
    <div class="flex flex-col gap-3">
      <div class="flex items-center gap-3">
        <span class="grid size-8 shrink-0 place-items-center rounded-4 bg-surface-gray-2">
          <span class="lucide-globe size-4 text-ink-gray-5" aria-hidden="true" />
        </span>

        <div class="flex min-w-0 flex-col">
          <span class="truncate text-base-medium text-ink-gray-8">{{ site }}</span>
          <span v-if="lastBackup" class="truncate text-sm text-ink-gray-5">{{ lastBackup }}</span>
        </div>
      </div>

      <p class="text-p-sm text-ink-gray-6">
        Changes this query makes will be saved to the database.
      </p>

      <SqlCodeBlock :code="pendingQuery" :copyable="false" />
    </div>

    <template #actions>
      <div class="flex justify-end gap-2">
        <Button variant="subtle" @click="showConfirm = false">Cancel</Button>
        <Button variant="solid" @click="confirmRunQuery">Execute</Button>
      </div>
    </template>
  </Dialog>
</template>
