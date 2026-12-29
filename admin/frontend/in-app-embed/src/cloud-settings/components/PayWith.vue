<script setup lang="ts">
import type { PayWithOption } from '@frappe/cloud-sdk'
import { Radio, RadioGroup } from 'frappe-ui'
import { nextTick } from 'vue'
import mastercard from '../assets/networks/mastercard.svg?raw'
import rupay from '../assets/networks/rupay.svg?raw'
import visa from '../assets/networks/visa.svg?raw'
import UpiLogo from '../assets/UPI-1.svg?inline'
import { useTranslation } from '../translation'

const __ = useTranslation()

interface Props {
  options: PayWithOption[]
  disabled?: boolean
}

const props = defineProps<Props>()
const instrument = defineModel<string>()

const LABELS: Record<string, string> = {
  Card: __('Card'),
  UPI: __('UPI, one time'),
  Netbanking: __('Netbanking'),
}

// Inlined so the wordmarks can change colour in dark mode.
const NETWORKS: Record<string, { name: string; svg: string; height: string }> = {
  visa: { name: 'Visa', svg: visa, height: '[&>svg]:h-3' },
  mastercard: { name: 'Mastercard', svg: mastercard, height: '[&>svg]:h-4' },
  rupay: { name: 'RuPay', svg: rupay, height: '[&>svg]:h-3' },
}

const STEPS: Record<string, number> = { ArrowDown: 1, ArrowRight: 1, ArrowUp: -1, ArrowLeft: -1 }

// Reka looks for the focused radio in `document`, which cannot see into the shadow root.
const moveWithArrow = async (event: KeyboardEvent) => {
  const step = STEPS[event.key]
  if (!step) return

  event.preventDefault()
  event.stopPropagation()
  const group = event.currentTarget as HTMLElement
  const index = props.options.findIndex((option) => option.instrument === instrument.value)
  instrument.value = props.options.at((index + step) % props.options.length)?.instrument
  await nextTick()
  group.querySelector<HTMLElement>('[role="radio"][aria-checked="true"]')?.focus()
}
</script>

<template>
  <RadioGroup
    v-model="instrument"
    :label="__('Pay with')"
    :disabled="disabled"
    @keydown.capture="moveWithArrow"
  >
    <Radio v-for="option in options" :key="option.instrument" :value="option.instrument">
      <template #label>
        <span class="flex items-center gap-2">
          {{ LABELS[option.instrument] || option.instrument }}
          <img
            v-if="option.instrument === 'UPI'"
            :src="UpiLogo"
            alt=""
            class="size-4 object-contain"
          />
          <span
            v-else-if="option.instrument === 'Netbanking'"
            class="lucide-landmark size-4 text-ink-gray-6"
            aria-hidden="true"
          />
          <template v-for="network in option.networks" v-else :key="network">
            <span
              v-if="NETWORKS[network]"
              role="img"
              :aria-label="NETWORKS[network].name"
              :class="['[&>svg]:block [&>svg]:w-auto', NETWORKS[network].height]"
              v-html="NETWORKS[network].svg"
            />
          </template>
        </span>
      </template>
    </Radio>
  </RadioGroup>
</template>
