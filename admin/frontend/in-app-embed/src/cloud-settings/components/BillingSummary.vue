<script setup lang="ts">
import type { BillingSummary } from '@frappe/cloud-sdk'
import { Button } from 'frappe-ui'
import { List, ListCell, ListRow } from 'frappe-ui/list'
import { computed, ref } from 'vue'
import { canAddCredit, formatDueDate } from '../invoicePayment'
import { useTranslation } from '../translation'
import AiCreditsMeter from './AiCreditsMeter.vue'
import BillBreakdown from './BillBreakdown.vue'
import BillingRow from './BillingRow.vue'
import PlanCard from './PlanCard.vue'

const __ = useTranslation()

interface Props {
  billing: BillingSummary
}

const props = defineProps<Props>()
const emit = defineEmits<{ 'add-credit': []; 'change-plan': []; 'change-card': []; 'edit-details': [] }>()

const isBreakdownOpen = ref(false)
const bill = computed(() => props.billing.next_bill)
const card = computed(() => props.billing.payment_method)
const plan = computed(() => props.billing.plan)

const billDetail = computed(() => {
  if (!bill.value) return ''
  const dueOn = formatDueDate(bill.value.charge_on)
  const due = dueOn
    ? __('Estimate, due {0} in {1} days', [dueOn, bill.value.days_left])
    : __('Estimate, due in {0} days', [bill.value.days_left])
  return bill.value.tax ? __('{0} · includes {1} {2}', [due, bill.value.tax, bill.value.tax_type]) : due
})

const creditDetail = computed(() => {
  const { available, warning } = props.billing.credit
  if (!available) return ''
  if (card.value) return __('Used first. {0} pays the rest.', [card.value.label])
  return warning ? __('Not enough for your next payment.') : __('Covers your next payment.')
})
</script>

<template>
  <div class="space-y-4">
    <PlanCard :name="plan?.name || ''" :subtitle="plan?.subtitle !== plan?.name ? plan?.subtitle : ''">
      <template #aside>
        <Button :label="__('Change plan')" @click="emit('change-plan')" />
      </template>
      <AiCreditsMeter v-if="billing.ai_credits" :credits="billing.ai_credits" />
    </PlanCard>

    <section class="rounded-6 border border-outline-gray-1.5 px-4" :aria-label="__('Payment')">
      <List :columns="['minmax(0,1fr)', 'auto']">
        <BillingRow v-if="bill" :label="__('Next payment')">
          <template #value>
            <span class="text-xl-semibold tabular-nums text-ink-gray-9">{{ bill.amount }}</span>
          </template>
          <template #detail>
            <span class="text-p-sm text-ink-gray-5">
              {{ billDetail }}
              <template v-if="bill.lines.length">
                ·
                <!-- Central's billing page links its breakdown the same way. -->
                <button
                  type="button"
                  class="text-ink-gray-8 underline decoration-dotted underline-offset-[3px] transition-colors hover:decoration-solid"
                  :aria-expanded="isBreakdownOpen"
                  aria-controls="next-payment-breakdown"
                  @click="isBreakdownOpen = !isBreakdownOpen"
                >
                  {{ isBreakdownOpen ? __("Hide breakdown") : __("See breakdown") }}
                </button>
              </template>
            </span>
          </template>
        </BillingRow>

        <ListRow v-if="bill && isBreakdownOpen" id="next-payment-breakdown" class="pb-3">
          <ListCell class="col-span-full"><BillBreakdown :bill="bill" /></ListCell>
        </ListRow>

        <BillingRow
          v-if="canAddCredit(billing) || billing.credit.available"
          :label="__('Credit')"
          :value="billing.credit.amount"
          :detail="creditDetail"
        >
          <Button v-if="canAddCredit(billing)" :label="__('Add credit')" @click="emit('add-credit')" />
        </BillingRow>

        <BillingRow
          :label="__('Automatic payment')"
          :value="card ? card.label : __('Not set up')"
          :is-empty="!card"
        >
          <Button :label="card ? __('Change') : __('Set up')" @click="emit('change-card')" />
        </BillingRow>

        <BillingRow :label="__('Billing details')" :value="__('Name, address and tax ID on your invoices')">
          <Button :label="__('Edit')" @click="emit('edit-details')" />
        </BillingRow>
      </List>
    </section>
  </div>
</template>
