<script setup lang="ts">
import type { BillingSummary } from '@frappe/cloud-sdk'
import { Button, ErrorMessage, TextInput } from 'frappe-ui'
import { computed, onMounted, ref } from 'vue'
import type { InvoicePayment } from '../invoicePayment'
import { useErrorMessage } from '../store'
import { useTranslation } from '../translation'
import PaymentTrustNote from './PaymentTrustNote.vue'
import PayWith from './PayWith.vue'

const __ = useTranslation()
const getErrorMessage = useErrorMessage()

interface Props {
  billing: BillingSummary
  payment: InvoicePayment
  step?: string
}

const props = defineProps<Props>()
const emit = defineEmits<{ close: [] }>()

const PRESETS = [1000, 5000, 10000, 25000]

const form = ref<HTMLFormElement | null>(null)
const amount = ref<number | string>('')
const amountError = ref('')
const payWith = props.billing.credit.pay_with || []
const instrument = ref(payWith[0]?.instrument)
const opening = ref(false)
const error = ref('')
const value = computed(() => Number(amount.value) || 0)

onMounted(() => form.value?.querySelector('input')?.focus())

const selectPreset = (preset: number) => {
  amount.value = preset
  amountError.value = ''
}

const submit = async () => {
  amountError.value = value.value > 0 ? '' : __('Enter an amount above ₹0.')
  if (amountError.value) return

  opening.value = true
  error.value = ''
  try {
    await props.payment.addCredit(value.value, instrument.value)
    emit('close')
  } catch (exception) {
    error.value = getErrorMessage(exception)
  } finally {
    opening.value = false
  }
}
</script>

<template>
  <form ref="form" class="space-y-6" novalidate @submit.prevent="submit">
    <div>
      <p v-if="step" class="text-sm text-ink-gray-5">{{ step }}</p>
      <h3 class="text-base-semibold text-ink-gray-8">{{ __("Add credit") }}</h3>
      <p class="mt-1 text-p-sm text-ink-gray-5">
        {{ __("Pay once. Nothing is saved, and your bills use credit first.") }}
      </p>
    </div>

    <ErrorMessage :message="error" />

    <div class="space-y-2">
      <TextInput
        v-model="amount"
        class="w-full sm:w-64"
        type="number"
        min="1"
        :label="__('You pay')"
        :disabled="opening"
      >
        <template #prefix><span class="text-base text-ink-gray-5">₹</span></template>
      </TextInput>

      <div class="flex flex-wrap gap-2">
        <Button
          v-for="preset in PRESETS"
          :key="preset"
          :label="`₹ ${preset.toLocaleString('en-IN')}`"
          :disabled="opening"
          @click="selectPreset(preset)"
        />
      </div>

      <ErrorMessage :message="value > 0 ? '' : amountError" />
      <p class="text-p-sm text-ink-gray-5">
        {{ __("GST is included, so the credit you see is lower. The GST you pay here is used for the GST on your bills.") }}
      </p>
    </div>

    <dl class="space-y-2 rounded-6 bg-surface-gray-1 p-3 text-base tabular-nums">
      <div class="flex justify-between gap-4">
        <dt class="text-ink-gray-6">{{ __("Credit now") }}</dt>
        <dd class="text-ink-gray-8">{{ billing.credit.amount }}</dd>
      </div>
      <div v-if="billing.next_bill" class="flex justify-between gap-4">
        <dt class="text-ink-gray-6">{{ __("Next payment for this site") }}</dt>
        <dd class="text-ink-gray-8">{{ billing.next_bill.amount }}</dd>
      </div>
    </dl>

    <PayWith v-if="payWith.length" v-model="instrument" :options="payWith" :disabled="opening" />

    <PaymentTrustNote />

    <div class="flex justify-end gap-2">
      <Button :disabled="opening" :label="__('Cancel')" @click="emit('close')" />
      <Button
        type="submit"
        variant="solid"
        icon-right="lucide-arrow-up-right"
        :loading="opening"
        :label="__('Continue to payment')"
      />
    </div>
  </form>
</template>
