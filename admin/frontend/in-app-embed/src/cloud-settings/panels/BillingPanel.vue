<script setup lang="ts">
import { useTranslation } from '../translation'
import { reconcilePaymentSetup, removePaymentMethod } from '@frappe/cloud-sdk/api'
import type { PlanOption } from '@frappe/cloud-sdk'
import { Button, ErrorMessage, Tooltip, toast } from 'frappe-ui'
import { computed, ref, watch } from 'vue'
import AddCreditCard from '../components/AddCreditCard.vue'
import AddPaymentCard from '../components/AddPaymentCard.vue'
import AiCreditsMeter from '../components/AiCreditsMeter.vue'
import BillingNotice from '../components/BillingNotice.vue'
import BillingSummary from '../components/BillingSummary.vue'
import BillingProfileCard from '../components/BillingProfileCard.vue'
import ChangePlanCard from '../components/ChangePlanCard.vue'
import InvoiceList from '../components/InvoiceList.vue'
import Panel from '../components/Panel.vue'
import PlanCard from '../components/PlanCard.vue'
import PlanMoveCard from '../components/PlanMoveCard.vue'
import TrialCard from '../components/TrialCard.vue'
import { openExternal } from '../external'
import { canAddCredit, formatDate, useInvoicePayment } from '../invoicePayment'
import { useErrorMessage, type Store } from '../store'
import { trackUpgrade } from '../telemetry'

const __ = useTranslation()
const getErrorMessage = useErrorMessage()

interface Props {
  store: Store
  active?: boolean
}

const props = defineProps<Props>()
const store = props.store

type Step = 'plan' | 'profile' | 'payment' | 'credit'

const flow = ref<'' | Step | 'moving'>('')
// The steps of the open flow. Billing details and the payment method show only when Central still needs them.
const steps = ref<Step[]>([])
const replacingCard = ref('')
const replaceError = ref('')
const paymentSetupError = ref('')

const load = async () => {
  paymentSetupError.value = ''
  store.loadAccountLinks()
  await store.loadBilling(true)
  // Someone else manages billing, so there is nothing more to load.
  if (store.state.billingManagedBy) return

  // A trial has no invoices yet.
  if (!store.isOnTrial()) store.loadInvoices()

  try {
    const result = await reconcilePaymentSetup()
    if (result.activated) await store.loadBilling(true)
  } catch (exception) {
    paymentSetupError.value = getErrorMessage(exception)
  }
}

watch(
  () => props.active,
  (active) => {
    if (active) load()
  },
  { immediate: true },
)

const billing = computed(() => store.state.billing)
const managedBy = computed(() => store.state.billingManagedBy)
const error = computed(() => store.state.billingError)
const loadFailed = computed(() => Boolean(error.value) && !billing.value)
const plan = computed(() => billing.value?.plan)
const trial = computed(() => billing.value?.trial)
const description = computed(() => {
  if (managedBy.value) return __('Plan and payments for this site.')
  return trial.value ? __('Your free trial and plan.') : __('Your plan, next payment and invoices.')
})
const daysLeft = computed(() => {
  const days = trial.value?.days_left ?? 0
  if (days <= 0) return __('Ends today')
  return days === 1 ? __('1 day left') : __('{0} days left', [days])
})

const isAddingPayment = computed(() => flow.value === 'profile' || flow.value === 'payment')

const stepLabel = (step: Step) =>
  steps.value.length > 1 ? __('Step {0} of {1}', [steps.value.indexOf(step) + 1, steps.value.length]) : ''

// Kept here, because the trial is gone once the card converts it.
const chosenPlan = ref<PlanOption | null>(null)

const openSteps = (firstSteps: Step[]) => {
  replaceError.value = ''
  chosenPlan.value = null
  // Invoice details sit on the payment step, so there is no separate billing details step.
  steps.value = [...firstSteps]
  if (!billing.value?.payment_method) steps.value.push('payment')
  flow.value = steps.value[0]
}

const startUpgrade = () => openSteps(['plan'])

const closeFlow = () => {
  trackUpgrade('closed', { step: flow.value })
  flow.value = ''
}

watch(flow, (step) => {
  if (step === 'plan' || step === 'payment') trackUpgrade('step_viewed', { step })
})

// The new card is added first, so a paid site is never left without a way to pay.
const changeCard = () => {
  replacingCard.value = billing.value?.payment_method?.name || ''
  if (!replacingCard.value) return openSteps([])

  replaceError.value = ''
  steps.value = ['payment']
  flow.value = 'payment'
}

const nextStep = (current: Step) => {
  const next = steps.value[steps.value.indexOf(current) + 1] || ''
  // Saving another country can move the team to USD.
  flow.value = next === 'credit' && !(billing.value && canAddCredit(billing.value)) ? '' : next
}

const onPlanChosen = async (plan: PlanOption) => {
  chosenPlan.value = plan
  if (!billing.value?.payment_method) return nextStep('plan')

  // A team whose card is already active converts as soon as the plan fits its spending limit.
  await store.loadBilling(true)
  flow.value = billing.value?.trial ? '' : 'moving'
}

const finishPayment = async () => {
  flow.value = ''
  toast.success(__('Payment method added.'))

  await removeReplacedCard()
  await store.loadBilling(true)
  if (chosenPlan.value && !billing.value?.trial) flow.value = 'moving'
}

const removeReplacedCard = async () => {
  const replaced = replacingCard.value
  replacingCard.value = ''
  if (!replaced) return

  try {
    await removePaymentMethod(replaced)
  } catch (exception) {
    replaceError.value = getErrorMessage(exception)
  }
}

// A pending move also shows after the dialog reopens, for example when the card was added in a new tab.
const isMoving = computed(
  () => flow.value === 'moving' || (!flow.value && Boolean(billing.value?.plan_change?.progress_url)),
)
const movingPlan = computed(() => chosenPlan.value?.title || billing.value?.plan_change?.plan || '')

const editDetails = () => {
  steps.value = ['profile']
  flow.value = 'profile'
}

const changePlan = () => {
  steps.value = []
  flow.value = 'plan'
}

const changePlanUrl = computed(() => store.state.accountLinks?.change_plan)

const addCredit = () => {
  replacingCard.value = ''
  replaceError.value = ''
  steps.value = billing.value?.profile_complete ? ['credit'] : ['profile', 'credit']
  flow.value = steps.value[0]
}

const invoicePayment = useInvoicePayment(async () => {
  await Promise.all([store.loadInvoices(), store.loadBilling(true)])
})
</script>

<template>
  <Panel
    :title="__('Billing')"
    :description="description"
    :loading="!billing && !managedBy && !error"
    :error="loadFailed ? error : ''"
    :error-title="__(`Couldn't load billing`)"
    @retry="load"
  >
    <div
      v-if="managedBy"
      class="flex min-h-64 flex-col items-center justify-center rounded-6 border border-dashed border-outline-gray-3 px-6 py-12 text-center"
    >
      <div
        class="flex size-10 items-center justify-center rounded-6 bg-surface-gray-2 text-ink-gray-5"
      >
        <span class="lucide-wallet size-4" aria-hidden="true" />
      </div>

      <p class="mt-4 text-base-medium text-ink-gray-8">
        {{ __('{0} manages billing for this site', [managedBy]) }}
      </p>

      <p class="mt-1 max-w-sm text-p-sm text-ink-gray-5">
        {{ __('Your plan, payments and invoices are handled by {0}. Contact them to make a change.', [managedBy]) }}
      </p>
    </div>

    <div
      v-else-if="!plan"
      class="flex min-h-64 flex-col items-center justify-center rounded-6 border border-dashed border-outline-gray-3 px-6 py-12 text-center"
    >
      <div
        class="flex size-10 items-center justify-center rounded-6 bg-surface-gray-2 text-ink-gray-5"
      >
        <span class="lucide-wallet size-4" aria-hidden="true" />
      </div>

      <p class="mt-4 text-base-medium text-ink-gray-8">
        {{ __("Billing isn't available for this site yet") }}
      </p>

      <p class="mt-1 max-w-sm text-p-sm text-ink-gray-5">
        {{ __(
            "This site isn't connected to a billing account, or the connection isn't ready.",
          ) }}
      </p>

      <Button
        class="mt-5"
        icon-right="lucide-arrow-up-right"
        :disabled="!changePlanUrl"
        :label="__('View plans')"
        @click="openExternal(changePlanUrl)"
      />

      <ErrorMessage :message="store.state.accountLinksError" class="mt-2" />
    </div>

    <div v-else-if="billing" class="space-y-4">
      <ErrorMessage :message="loadFailed ? '' : error" />
      <ErrorMessage :message="paymentSetupError" />

      <TrialCard
        v-if="trial"
        :trial="trial"
        :is-upgrading="Boolean(flow)"
        @upgrade="startUpgrade"
      />

      <section
        v-if="chosenPlan && isAddingPayment"
        class="flex items-center gap-3 rounded-6 border border-outline-gray-1.5 p-3"
      >
        <div class="min-w-0 flex-1">
          <p class="text-sm text-ink-gray-5">{{ __("Upgrading to") }}</p>
          <p class="mt-0.5 text-base-medium text-ink-gray-8">
            {{ chosenPlan.title }}
            <span class="tabular-nums text-ink-gray-6">· {{ chosenPlan.price }}</span>
          </p>
        </div>

        <Button :label="__('Change plan')" @click="flow = 'plan'" />
      </section>

      <BillingProfileCard
        v-if="flow === 'profile'"
        :store="store"
        :step="stepLabel('profile')"
        @close="closeFlow"
        @saved="nextStep('profile')"
      />

      <AddPaymentCard
        v-else-if="flow === 'payment'"
        :store="store"
        :step="stepLabel('payment')"
        :can-add-credit="canAddCredit(billing)"
        @close="closeFlow"
        @added="finishPayment"
        @add-credit="addCredit"
      />

      <AddCreditCard
        v-else-if="flow === 'credit'"
        :billing="billing"
        :payment="invoicePayment"
        :step="stepLabel('credit')"
        @close="flow = ''"
      />

      <ChangePlanCard
        v-if="flow === 'plan'"
        :store="store"
        :step="stepLabel('plan')"
        @close="closeFlow"
        @chosen="onPlanChosen"
      />

      <PlanMoveCard v-else-if="isMoving" :store="store" :plan="movingPlan" />

      <PlanCard v-else-if="!isAddingPayment && trial" :name="__('Free trial')" :subtitle="plan.subtitle">
        <template v-if="trial.state !== 'Ended'" #aside>
          <Tooltip :text="__('Ends on {0}', [formatDate(trial.ends_on)])">
            <span
              tabindex="0"
              class="cursor-default rounded-4 text-base tabular-nums text-ink-gray-7 underline decoration-outline-gray-3 decoration-dotted underline-offset-4"
            >
              {{ daysLeft }}
            </span>
          </Tooltip>
        </template>

        <AiCreditsMeter v-if="billing.ai_credits" :credits="billing.ai_credits">
          <Button v-if="!flow" :label="__('Upgrade')" @click="startUpgrade" />
        </AiCreditsMeter>
      </PlanCard>

      <template v-if="!trial && !flow && !isMoving">
        <BillingNotice
          :billing="billing"
          :invoices="store.state.invoices"
          :payment="invoicePayment"
          :billing-url="store.state.accountLinks?.billing"
          @add-credit="addCredit"
          @change-card="changeCard"
        />

        <BillingSummary
          :billing="billing"
          @add-credit="addCredit"
          @change-plan="changePlan"
          @change-card="changeCard"
          @edit-details="editDetails"
        />

        <ErrorMessage :message="replaceError" />

        <InvoiceList
          class="pt-3"
          :invoices="store.state.invoices"
          :error="store.state.invoicesError"
          :payment="invoicePayment"
          @retry="store.loadInvoices"
        />
      </template>
    </div>
  </Panel>
</template>
