<script setup lang="ts">
import { trackUpgrade } from '../telemetry'
import { useTranslation } from '../translation'
import { getBillingProfile, saveBillingProfile } from '@frappe/cloud-sdk/api'
import type { BillingProfile } from '@frappe/cloud-sdk'
import { Checkbox, Combobox, ErrorMessage, TextInput } from 'frappe-ui'
import { computed, onMounted, reactive, ref, watch } from 'vue'
import { useErrorMessage } from '../store'
import PanelSkeleton from './PanelSkeleton.vue'

const __ = useTranslation()
const getErrorMessage = useErrorMessage()
const emit = defineEmits<{ countryChanged: [country: string] }>()

const form = reactive({ legal_name: '', country: '', gstin: '', address: '', city: '', state: '', pincode: '' })
type Field = keyof typeof form

const profile = ref<BillingProfile | null>(null)
const hasGstin = ref(false)
const errors = reactive<Partial<Record<Field, string>>>({})
const error = ref('')

const isIndia = computed(() => form.country.trim() === 'India')

// Central bills India in INR and every other country in USD, and keeps a currency once money moves in it.
const currency = computed(() => (profile.value?.currency_locked ? profile.value.currency : isIndia.value ? 'INR' : 'USD'))
const isCurrencyUnsupported = computed(() => {
  const supported = (profile.value?.supported_currencies || []).map((option) => (typeof option === 'string' ? option : option.value))
  return Boolean(profile.value) && !supported.includes(currency.value)
})

// One address line: a second line saved earlier, or one from the GST portal, joins the first.
const joinLines = (details: Partial<BillingProfile>) =>
  [details.address_line1, details.address_line2].filter(Boolean).join(', ')

onMounted(async () => {
  try {
    const saved = await getBillingProfile()
    Object.assign(form, {
      legal_name: saved.legal_name || '',
      country: saved.country || '',
      gstin: saved.gstin || '',
      address: joinLines(saved),
      city: saved.city || '',
      state: saved.state || '',
      pincode: saved.pincode || '',
    })
    hasGstin.value = Boolean(saved.gstin)
    profile.value = saved
  } catch (exception) {
    error.value = getErrorMessage(exception)
  }
})

// A message goes away as soon as its field has a value.
watch(form, () => {
  for (const field of Object.keys(errors) as Field[]) if (String(form[field]).trim()) delete errors[field]
})

const changeCountry = async (value: unknown) => {
  form.country = String(value || '')
  form.state = ''
  if (await saveProfile()) emit('countryChanged', form.country)
}

// What Central needs before it adds a payment method, plus the state and PIN code of an Indian tax invoice.
const check = () => {
  const required: [Field, string][] = [
    ['legal_name', __('Enter the name to show on invoices.')],
    ['address', __('Enter your address.')],
    ['city', __('Enter your city.')],
    ['country', __('Choose your country.')],
  ]
  if (isIndia.value) required.push(['pincode', __('Enter your PIN code.')], ['state', __('Choose your state.')])
  if (hasGstin.value) required.push(['gstin', __('Enter your GSTIN.')])

  for (const field of Object.keys(errors) as Field[]) delete errors[field]
  for (const [field, message] of required) if (!String(form[field]).trim()) errors[field] = message
  if (isIndia.value && form.pincode && form.pincode.length !== 6) errors.pincode = __('Enter a 6-digit PIN code.')
  if (Object.keys(errors).length) trackUpgrade('details_invalid', { fields: Object.keys(errors), country: form.country })
  return !Object.keys(errors).length
}

const saveProfile = async () => {
  error.value = ''
  const { address, ...fields } = form
  try {
    await saveBillingProfile({
      ...fields,
      address_line1: address,
      address_line2: '',
      currency: currency.value,
      gstin: hasGstin.value ? form.gstin.trim().toUpperCase() : '',
    })
    return true
  } catch (exception) {
    error.value = getErrorMessage(exception)
    trackUpgrade('details_rejected', { country: form.country })
    return false
  }
}

const save = async () => check() && (await saveProfile())

defineExpose({ save })
</script>

<template>
  <PanelSkeleton v-if="!profile && !error" />

  <!-- Rows wrap on the width they get, so the form also fits a narrow inline embed. -->
  <div v-else class="space-y-4">
    <div class="grid grid-cols-[repeat(auto-fit,minmax(12rem,1fr))] gap-4">
      <TextInput
        v-model="form.legal_name"
        :label="__('Name on invoices')"
        :error="errors.legal_name"
        autocomplete="organization"
        required
      />
      <Combobox
        v-if="profile?.countries?.length"
        trigger="button"
        :model-value="form.country || null"
        :label="__('Country')"
        :placeholder="__('Choose a country')"
        :options="profile.countries"
        :error="errors.country"
        required
        @update:model-value="changeCountry"
      />
      <TextInput
        v-else
        v-model="form.country"
        :label="__('Country')"
        :error="errors.country"
        autocomplete="country-name"
        required
        @change="changeCountry(form.country)"
      />
    </div>

    <template v-if="isIndia">
      <Checkbox v-model="hasGstin" :label="__('I have a GSTIN')" />
      <div v-if="hasGstin" class="grid grid-cols-[repeat(auto-fill,minmax(16rem,1fr))] gap-4">
        <TextInput
          v-model="form.gstin"
          :label="__('GSTIN')"
          :placeholder="__('27AAPFU0939F1ZV')"
          :error="errors.gstin"
          maxlength="15"
          autocapitalize="characters"
          spellcheck="false"
          required
        />
      </div>
    </template>

    <TextInput
      v-model="form.address"
      :label="__('Address')"
      :placeholder="__('Building, street, area')"
      :error="errors.address"
      autocomplete="street-address"
      required
    />

    <div v-if="isIndia" class="grid grid-cols-[repeat(auto-fit,minmax(9rem,1fr))] gap-4">
      <TextInput
        v-model="form.pincode"
        :label="__('PIN code')"
        :error="errors.pincode"
        autocomplete="postal-code"
        inputmode="numeric"
        maxlength="6"
        required
      />
      <TextInput
        v-model="form.city"
        :label="__('City')"
        :error="errors.city"
        autocomplete="address-level2"
        required
      />
      <Combobox
        v-if="profile?.india_states?.length"
        trigger="button"
        :model-value="form.state || null"
        :label="__('State')"
        :placeholder="__('Choose a state')"
        :options="profile.india_states"
        :error="errors.state"
        required
        @update:model-value="(value) => (form.state = String(value || ''))"
      />
      <TextInput
        v-else
        v-model="form.state"
        :label="__('State')"
        :error="errors.state"
        autocomplete="address-level1"
        required
      />
    </div>

    <div v-else class="grid grid-cols-[repeat(auto-fit,minmax(12rem,1fr))] gap-4">
      <TextInput
        v-model="form.city"
        :label="__('City')"
        :error="errors.city"
        autocomplete="address-level2"
        required
      />
      <TextInput
        v-model="form.pincode"
        :label="__('Postal code')"
        autocomplete="postal-code"
      />
    </div>

    <p v-if="isCurrencyUnsupported" class="text-p-sm text-ink-amber-8">
      {{ __("Billing in {0} is not set up yet. Contact support to add a payment method.", [currency]) }}
    </p>
    <ErrorMessage :message="error" />
  </div>
</template>
