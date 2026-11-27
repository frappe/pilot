<script setup lang="ts">
import { Popover, Tooltip } from 'frappe-ui'
import { computed, ref, watch } from 'vue'

const props = defineProps<{
  // Queues the bench already runs, offered as suggestions.
  known: string[]
  error?: string
  disabled?: boolean
}>()

const queues = defineModel<string[]>({ required: true })

const STANDARD = [
  { name: 'default', description: 'Most background jobs' },
  { name: 'short', description: 'Quick jobs' },
  { name: 'long', description: 'Slow jobs like imports and reports' },
]
const NEW_HINT = "This queue doesn't exist yet. Saving creates it."

const text = ref('')
const focused = ref(false)
const active = ref(0)
const navigated = ref(false)
const input = ref<HTMLInputElement | null>(null)

const split = (value: string) => {
  return value
    .split(',')
    .map((name) => name.trim())
    .filter(Boolean)
}

const isNew = (name: string) => !props.known.includes(name)

const addNames = (raw: string) => {
  queues.value = [...new Set([...queues.value, ...split(raw)])]
  text.value = ''
}

const removeAt = (index: number) => {
  queues.value = queues.value.filter((_, position) => position !== index)
  input.value?.focus()
}

const typed = computed(() => text.value.trim())

const isOffered = (name: string) => {
  return !queues.value.includes(name) && name.toLowerCase().includes(typed.value.toLowerCase())
}

const standard = computed(() => STANDARD.filter((queue) => isOffered(queue.name)))

const onBench = computed(() => {
  return props.known.filter(
    (name) => !STANDARD.some((queue) => queue.name === name) && isOffered(name),
  )
})

const create = computed(() => {
  const hasMatch = standard.value.length || onBench.value.length
  return typed.value && !hasMatch && !queues.value.includes(typed.value) ? typed.value : ''
})

const options = computed(() => [
  ...standard.value.map((queue) => queue.name),
  ...onBench.value,
  ...(create.value ? [create.value] : []),
])

const allUsed = computed(() => !typed.value && !options.value.length)
const open = computed(() => focused.value && !props.disabled && (options.value.length > 0 || allUsed.value))

watch(text, () => {
  active.value = 0
  navigated.value = false
})

const pick = (name: string) => {
  addNames(name)
  input.value?.focus()
}

const move = (step: number) => {
  const count = options.value.length
  if (!count) return
  const start = step === 1 ? 0 : count - 1
  active.value = navigated.value ? (active.value + step + count) % count : start
  navigated.value = true
}

const confirm = () => {
  // A highlighted suggestion wins once the user has typed or moved to it.
  const suggestion = open.value && (typed.value || navigated.value) && options.value[active.value]
  if (suggestion) pick(suggestion)
  else if (typed.value) addNames(text.value)
}

const onKeydown = (event: KeyboardEvent) => {
  const key = event.key
  if (key === ',' || (key === 'Tab' && typed.value)) {
    event.preventDefault()
    addNames(text.value)
  } else if (key === 'Enter') {
    event.preventDefault()
    confirm()
  } else if (key === 'Backspace' && !text.value && queues.value.length) {
    removeAt(queues.value.length - 1)
  } else if (key === 'ArrowDown' || key === 'ArrowUp') {
    event.preventDefault()
    move(key === 'ArrowDown' ? 1 : -1)
  } else if (key === 'Escape' || key === 'Tab') {
    focused.value = false
  }
}

const onPaste = (event: ClipboardEvent) => {
  const pasted = event.clipboardData?.getData('text') ?? ''
  if (!pasted.includes(',')) return
  event.preventDefault()
  addNames(text.value + pasted)
}

const onBlur = () => {
  if (typed.value) addNames(text.value)
  focused.value = false
}

const focusInput = () => {
  if (props.disabled) return
  input.value?.focus()
  focused.value = true
}
</script>

<template>
  <div class="space-y-1.5">
    <Popover
      :open="open"
      trigger="manual"
      :auto-focus="false"
      match-trigger-width
      @update:open="(value: boolean) => !value && (focused = false)"
    >
      <template #trigger>
        <div
          class="flex flex-wrap items-center gap-1 px-1 py-0.5 border rounded-4 w-full min-h-7 transition-colors"
          :class="[
            disabled
              ? 'cursor-default border-transparent bg-surface-gray-1'
              : 'cursor-text bg-surface-gray-2 hover:bg-surface-gray-3 focus-within:bg-surface-base focus-within:hover:bg-surface-base focus-within:shadow-sm',
            error
              ? 'border-outline-red-3'
              : 'border-[--surface-gray-2] hover:border-outline-elevation-2 focus-within:border-outline-gray-4',
          ]"
          @click="focusInput"
        >
          <Tooltip
            v-for="(name, index) in queues"
            :key="name"
            :text="NEW_HINT"
            :disabled="disabled || !isNew(name)"
          >
            <span
              class="group/chip inline-flex items-center gap-1 px-1.5 rounded-1 max-w-full min-w-0 h-5 text-sm"
              :class="
                disabled
                  ? 'bg-surface-gray-2 text-ink-gray-5'
                  : 'bg-surface-base text-ink-gray-8 shadow-sm'
              "
            >
              <span class="truncate">{{ name }}</span>

              <button
                v-if="!disabled"
                type="button"
                :aria-label="`Remove ${name}`"
                class="place-items-center grid w-0 group-hover/chip:w-3.5 focus-visible:w-3.5 overflow-hidden text-ink-gray-5 hover:text-ink-gray-8 shrink-0"
                @click.stop="removeAt(index)"
              >
                <span class="size-3 lucide-x" aria-hidden="true" />
              </button>
            </span>
          </Tooltip>

          <input
            ref="input"
            v-model="text"
            aria-label="Queues"
            :aria-invalid="error ? 'true' : undefined"
            :disabled="disabled"
            :placeholder="queues.length ? '' : 'default, short, long'"
            class="flex-1 bg-transparent px-1 py-0 border-0 outline-none focus:outline-none focus:ring-0 min-w-16 h-5 text-ink-gray-8 placeholder-ink-gray-4 text-base"
            @focus="focusInput"
            @input="focusInput"
            @blur="onBlur"
            @keydown="onKeydown"
            @paste="onPaste"
          />
        </div>
      </template>

      <template #default>
        <div class="p-1 min-w-60" role="listbox" aria-label="Queues">
          <p v-if="allUsed" class="px-2 py-1.5 text-ink-gray-5 text-p-sm">
            Type a name to create a queue
          </p>

          <p v-if="standard.length" class="px-2 pt-1.5 pb-1 text-ink-gray-5 text-xs">Standard</p>
          <div
            v-for="queue in standard"
            :key="queue.name"
            role="option"
            :aria-selected="options[active] === queue.name"
            class="flex items-baseline gap-2 px-2 py-1.5 rounded-4 cursor-pointer"
            :class="options[active] === queue.name ? 'bg-surface-gray-3' : ''"
            @mousedown.prevent
            @mousemove="active = options.indexOf(queue.name)"
            @click="pick(queue.name)"
          >
            <span class="text-ink-gray-8 text-base shrink-0">{{ queue.name }}</span>
            <span class="min-w-0 text-ink-gray-5 text-p-sm truncate">{{ queue.description }}</span>
          </div>

          <p v-if="onBench.length" class="px-2 pt-1.5 pb-1 text-ink-gray-5 text-xs">On this bench</p>
          <div
            v-for="name in onBench"
            :key="name"
            role="option"
            :aria-selected="options[active] === name"
            class="flex items-center px-2 py-1.5 rounded-4 cursor-pointer"
            :class="options[active] === name ? 'bg-surface-gray-3' : ''"
            @mousedown.prevent
            @mousemove="active = options.indexOf(name)"
            @click="pick(name)"
          >
            <span class="text-ink-gray-8 text-base truncate">{{ name }}</span>
          </div>

          <div
            v-if="create"
            role="option"
            :aria-selected="options[active] === create"
            class="flex items-center gap-2 px-2 py-1.5 rounded-4 cursor-pointer"
            :class="options[active] === create ? 'bg-surface-gray-3' : ''"
            @mousedown.prevent
            @mousemove="active = options.indexOf(create)"
            @click="pick(create)"
          >
            <span class="size-4 text-ink-gray-6 lucide-plus shrink-0" aria-hidden="true" />
            <span class="text-ink-gray-8 text-base truncate">Create queue "{{ create }}"</span>
          </div>
        </div>
      </template>
    </Popover>

    <p v-if="error" role="alert" class="text-ink-red-6 text-p-sm">{{ error }}</p>
  </div>
</template>
