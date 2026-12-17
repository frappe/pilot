<script setup lang="ts">
import { Combobox, Select, Textarea, TextInput } from 'frappe-ui'
import { computed, ref, watch } from 'vue'

import ActionDialog from '@/components/common/ActionDialog.vue'
import { errorMessage } from '@/utils/error'
import {
  CONFIG_TYPES,
  type ConfigKey,
  type ConfigType,
  castConfigValue,
  formatConfigValue,
  inferConfigType,
  SECRET_MASK,
} from '@/utils/siteConfig'
import siteConfigKeys from '@/utils/siteConfigKeys.json'

type Config = Record<string, unknown>

const CUSTOM_KEY = '__custom__'
const KNOWN_KEYS = siteConfigKeys as ConfigKey[]
const TYPE_OPTIONS = CONFIG_TYPES.map((type) => ({ label: type, value: type }))
// Whether a value is write-only follows from its key name, so a custom key cannot pick it.
const CUSTOM_TYPE_OPTIONS = TYPE_OPTIONS.filter((option) => option.value !== 'Password')
const BOOLEAN_OPTIONS = [
  { label: 'True', value: 'true' },
  { label: 'False', value: 'false' },
]

const props = defineProps<{
  config: Config
  editKey: string | null
  hiddenKeys: string[]
  save: (patch: Config) => Promise<unknown>
  reload: () => Promise<unknown>
}>()

const open = defineModel<boolean>({ required: true })

const choice = ref('')
const key = ref('')
const customType = ref<ConfigType>('String')
const value = ref('')
const saving = ref(false)
const error = ref('')

const isNew = computed(() => props.editKey === null)
const known = computed(() => KNOWN_KEYS.find((item) => item.key === key.value.trim()))
const isSecret = computed(() => !isNew.value && props.config[props.editKey ?? ''] === SECRET_MASK)
const isTypeFixed = computed(() => Boolean(known.value) || isSecret.value)
const type = computed(() => known.value?.type ?? (isSecret.value ? 'Password' : customType.value))
const inputType = computed(() => {
  if (type.value === 'Number') return 'number'
  return type.value === 'Password' ? 'password' : 'text'
})

const valueHint = computed(() =>
  [
    known.value?.description,
    type.value === 'Password' && 'Write-only. The saved value is never shown.',
  ]
    .filter(Boolean)
    .join(' '),
)

const keyOptions = computed(() => [
  ...KNOWN_KEYS.filter(
    (item) => !(item.key in props.config) && !props.hiddenKeys.includes(item.key),
  ).map((item) => ({
    label: item.title,
    value: item.key,
    description: item.key,
  })),
  { label: 'Custom key', value: CUSTOM_KEY, icon: 'lucide-plus' },
])

const reset = () => {
  error.value = ''
  key.value = props.editKey ?? ''
  if (props.editKey === null) {
    choice.value = ''
    customType.value = 'String'
    value.value = ''
    return
  }
  const current = props.config[props.editKey]
  customType.value = inferConfigType(current)
  choice.value = known.value ? props.editKey : CUSTOM_KEY
  value.value = isSecret.value ? '' : formatConfigValue(current, type.value)
}

watch(open, (isOpen) => isOpen && reset())

const choose = (selected: unknown) => {
  choice.value = String(selected ?? '')
  key.value = choice.value === CUSTOM_KEY ? '' : choice.value
  customType.value = 'String'
  value.value = ''
  error.value = ''
}

const submit = async () => {
  const name = key.value.trim()
  if (!name) {
    error.value = 'Key is required.'
    return
  }
  if (isNew.value && name in props.config) {
    error.value = 'Key already exists.'
    return
  }
  saving.value = true
  error.value = ''
  try {
    await props.save({ [name]: castConfigValue(String(value.value), type.value) })
    await props.reload()
    open.value = false
  } catch (e) {
    error.value = errorMessage(e, 'Failed to save.')
  } finally {
    saving.value = false
  }
}
</script>

<template>
  <ActionDialog
    v-model:open="open"
    :title="isNew ? 'Add config' : `Edit ${known?.title ?? editKey}`"
    size="xl"
    :error="error"
    confirm-label="Save"
    :loading="saving"
    :disabled="!choice"
    @confirm="submit"
  >
    <Combobox
      v-if="isNew"
      label="Config name"
      :options="keyOptions"
      :model-value="choice"
      placeholder="Search config keys…"
      @update:model-value="choose"
    />

    <template v-if="choice">
      <TextInput
        label="Key"
        v-model="key"
        placeholder="config_key"
        :disabled="choice !== CUSTOM_KEY || !isNew"
      />

      <Select
        side="bottom"
        label="Type"
        :model-value="type"
        :options="isTypeFixed ? TYPE_OPTIONS : CUSTOM_TYPE_OPTIONS"
        :disabled="isTypeFixed"
        @update:model-value="(selected) => (customType = selected as ConfigType)"
      />

      <Select
        v-if="type === 'Boolean'"
        side="bottom"
        label="Value"
        :description="valueHint"
        v-model="value"
        :options="BOOLEAN_OPTIONS"
        placeholder="Choose a value"
      />

      <Textarea
        v-else-if="type === 'JSON'"
        label="Value"
        :description="valueHint"
        v-model="value"
        :rows="4"
        placeholder='{"key": "value"}'
      />

      <TextInput
        v-else
        label="Value"
        :description="valueHint"
        v-model="value"
        :type="inputType"
        :placeholder="type === 'Password' ? 'Enter a new value' : ''"
      />
    </template>
  </ActionDialog>
</template>
