<script setup lang="ts">
import { Badge, Button, Select, Switch, TextInput } from 'frappe-ui'
import { computed, ref } from 'vue'
import type { AccessCondition, AccessRule, SiteVpnRules } from '@/types/vpn'
import {
  ACCESS_LABELS,
  FIELD_LABELS,
  isIncomplete,
  OPERATOR_LABELS,
  ruleSummary,
} from '@/utils/vpnRules'

const access = defineModel<SiteVpnRules>({ required: true })

interface Props {
  operators: Record<string, string[]>
  methods: string[]
}

const props = defineProps<Props>()

const optionsOf = (labels: Record<string, string>, values = Object.keys(labels)) =>
  values.map((value) => ({ label: labels[value] ?? value, value }))
const fieldOptions = optionsOf(FIELD_LABELS)
const accessOptions = optionsOf(ACCESS_LABELS)
const methodOptions = computed(() => props.methods.map((value) => ({ label: value, value })))

const openRule = ref<AccessRule | null>(null)
const toggle = (rule: AccessRule) => (openRule.value = openRule.value === rule ? null : rule)

// Identity keys: with an index key, a delete or a drag moves the focus to another row.
const keys = new WeakMap<object, number>()
let nextKey = 0
const keyOf = (item: object) => {
  if (!keys.has(item)) {
    nextKey += 1
    keys.set(item, nextKey)
  }
  return keys.get(item)
}

const addRule = () => {
  access.value.rules.push({
    name: '',
    // A rule is an exception to the last row, so start with the opposite.
    access: access.value.default === 'vpn' ? 'everyone' : 'vpn',
    enabled: true,
    conditions: [{ field: 'path', operator: 'is_or_under', value: '' }],
  })
  openRule.value = access.value.rules[access.value.rules.length - 1]
}
defineExpose({ addRule })

const removeRule = (rule: AccessRule) => {
  access.value.rules.splice(access.value.rules.indexOf(rule), 1)
}

const setField = (condition: AccessCondition, field: string) => {
  const isPath = field === 'path'
  condition.field = isPath ? 'path' : 'method'
  condition.operator = isPath ? 'is_or_under' : 'is'
  condition.value = isPath ? '' : 'POST'
}

const addCondition = (rule: AccessRule) => {
  const hasMethod = rule.conditions.some((condition) => condition.field === 'method')
  rule.conditions.push({ field: 'path', operator: 'is_or_under', value: '' })
  if (!hasMethod) setField(rule.conditions[rule.conditions.length - 1], 'method')
}

const dragged = ref<AccessRule | null>(null)
const startDrag = (rule: AccessRule, event: DragEvent) => {
  dragged.value = rule
  openRule.value = null
  if (event.dataTransfer) event.dataTransfer.effectAllowed = 'move'
}
const dragOver = (rule: AccessRule) => {
  const { rules } = access.value
  if (!dragged.value || dragged.value === rule) return
  const to = rules.indexOf(rule)
  const [moved] = rules.splice(rules.indexOf(dragged.value), 1)
  rules.splice(to, 0, moved)
}
</script>

<template>
  <ul class="p-1 border border-outline-gray-2 rounded-6">
    <li class="flex items-center gap-3 px-2.5 h-10">
      <span class="size-4 text-ink-gray-4 shrink-0 lucide-lock" />
      <span class="font-medium text-ink-gray-8">Certificates</span>
      <span class="flex-1 min-w-0 text-ink-gray-6 text-p-sm truncate">
        Path is or is under /.well-known/acme-challenge
      </span>
      <span class="text-ink-gray-6 text-p-sm shrink-0">Everyone</span>
    </li>

    <li
      v-for="rule in access.rules"
      :key="keyOf(rule)"
      :class="{ 'opacity-50': dragged === rule }"
      @dragover.prevent="dragOver(rule)"
    >
      <div class="flex items-center gap-3 px-2.5 h-10 rounded-4">
        <button
          type="button"
          draggable="true"
          class="text-ink-gray-4 hover:text-ink-gray-6 cursor-grab shrink-0"
          aria-label="Drag to reorder"
          @dragstart="startDrag(rule, $event)"
          @dragend="dragged = null"
        >
          <span class="block size-4 lucide-grip-vertical" />
        </button>

        <button
          type="button"
          class="flex flex-1 items-center gap-2 -mx-1.5 px-1.5 min-w-0 h-8 text-left rounded-4 hover:bg-surface-alpha-gray-1"
          :aria-expanded="openRule === rule"
          @click="toggle(rule)"
        >
          <span
            class="max-w-[50%] font-medium truncate shrink-0"
            :class="rule.enabled ? 'text-ink-gray-8' : 'text-ink-gray-5'"
          >
            {{ rule.name || 'New rule' }}
          </span>
          <span class="min-w-0 text-ink-gray-6 text-p-sm truncate">{{ ruleSummary(rule) }}</span>
        </button>

        <Badge v-if="isIncomplete(rule)" class="shrink-0" theme="amber">Incomplete</Badge>
        <span class="text-ink-gray-6 text-p-sm shrink-0">{{ ACCESS_LABELS[rule.access] }}</span>
        <Switch
          class="shrink-0 [&_[data-slot='label']]:sr-only [&>div]:!gap-x-0 [&>div]:!py-0"
          label="Rule enabled"
          :model-value="rule.enabled"
          @update:model-value="(value: boolean) => (rule.enabled = value)"
        />
      </div>

      <div v-if="openRule === rule" class="space-y-4 pt-1 pr-2.5 pb-5 pl-[2.375rem]">
        <TextInput v-model="rule.name" label="Rule name" placeholder="Shop" />

        <div class="space-y-2">
          <p class="text-ink-gray-7">
            {{ rule.conditions.length > 1 ? 'When all of these match:' : 'When this matches:' }}
          </p>
          <div
            v-for="condition in rule.conditions"
            :key="keyOf(condition)"
            class="gap-2 grid grid-cols-[minmax(0,1fr)_2rem] sm:grid-cols-[9rem_10rem_minmax(0,1fr)_2rem] items-start"
          >
            <Select
              side="bottom"
              class="w-full max-sm:col-span-2"
              aria-label="Field"
              :model-value="condition.field"
              :options="fieldOptions"
              @update:model-value="(field) => setField(condition, String(field))"
            />
            <Select
              v-model="condition.operator"
              side="bottom"
              class="w-full max-sm:col-span-2"
              aria-label="Match"
              :options="optionsOf(OPERATOR_LABELS, operators[condition.field])"
            />
            <Select
              v-if="condition.field === 'method'"
              v-model="condition.value"
              side="bottom"
              class="w-full"
              aria-label="Method"
              :options="methodOptions"
            />
            <TextInput
              v-else
              v-model="condition.value"
              class="w-full"
              aria-label="Path"
              :placeholder="condition.operator === 'matches' ? '^/feeds/[a-z-]+\\.xml$' : '/shop'"
            />
            <Button
              variant="ghost"
              icon="lucide-x"
              label="Remove condition"
              tooltip="Remove condition"
              :disabled="rule.conditions.length === 1"
              @click="rule.conditions.splice(rule.conditions.indexOf(condition), 1)"
            />
          </div>
          <Button variant="ghost" icon-left="lucide-plus" @click="addCondition(rule)">
            Add condition
          </Button>
        </div>

        <div class="flex flex-wrap items-center gap-2 text-ink-gray-7">
          <span>Then open to</span>
          <Select
            v-model="rule.access"
            side="bottom"
            class="w-40"
            aria-label="Who can open it"
            :options="accessOptions"
          />
          <Button
            class="ml-auto"
            variant="ghost"
            theme="red"
            icon-left="lucide-trash-2"
            @click="removeRule(rule)"
          >
            Delete rule
          </Button>
        </div>
      </div>
    </li>

    <li
      class="flex items-center gap-3 mt-1 pt-1 pr-2.5 pl-[2.375rem] h-12 border-t border-outline-gray-1"
    >
      <span class="flex-1 font-medium text-ink-gray-8">All other requests</span>
      <Select
        v-model="access.default"
        side="bottom"
        class="w-40"
        aria-label="Who can open all other requests"
        :options="accessOptions"
      />
    </li>
  </ul>
</template>
