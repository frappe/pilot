<script setup lang="ts">
import { onBeforeUnmount, onMounted, ref } from 'vue'
import { useTranslation } from '../translation'

interface Props {
  clientSecret: string
  publishableKey: string
}

const props = defineProps<Props>()
const emit = defineEmits<{ failed: [message: string] }>()
const __ = useTranslation()

const STRIPE_SDK = 'https://js.stripe.com/v3/'

interface StripeCardElement {
  mount: (node: HTMLElement) => void
  destroy: () => void
}

interface StripeInstance {
  elements: () => { create: (type: 'card', options: { style: { base: { color: string } } }) => StripeCardElement }
  confirmCardSetup: (
    clientSecret: string,
    data: { payment_method: { card: StripeCardElement } },
  ) => Promise<{ error?: { message?: string; setup_intent?: { status: string } } }>
}

declare global {
  interface Window {
    Stripe?: (publishableKey: string) => StripeInstance
  }
}

const host = ref<HTMLElement | null>(null)
let stripe: StripeInstance | undefined
let card: StripeCardElement | undefined
let lightNode: HTMLElement | undefined

// Stripe refuses to mount inside a shadow root, and the embed renders in one. So the field
// mounts in a light DOM child of the shadow host, and a native slot shows it here.
const getMountNode = (place: HTMLElement) => {
  const root = place.getRootNode()
  if (!(root instanceof ShadowRoot)) return place

  const name = `stripe-card-${crypto.randomUUID()}`
  const slot = document.createElement('slot')
  slot.name = name
  place.append(slot)

  lightNode = document.createElement('div')
  lightNode.slot = name
  root.host.append(lightNode)
  return lightNode
}

const loadStripe = () =>
  new Promise<void>((resolve, reject) => {
    if (window.Stripe) return resolve()

    const script = document.createElement('script')
    script.src = STRIPE_SDK
    script.onload = () => resolve()
    script.onerror = () => reject(new Error(__('Could not load the Stripe card field.')))
    document.body.appendChild(script)
  })

onMounted(async () => {
  try {
    await loadStripe()
    if (!window.Stripe || !host.value) throw new Error(__('Could not load the Stripe card field.'))
    stripe = window.Stripe(props.publishableKey)
    card = stripe.elements().create('card', { style: { base: { color: getComputedStyle(host.value).color } } })
    card.mount(getMountNode(host.value))
  } catch (exception) {
    emit('failed', exception instanceof Error ? exception.message : String(exception))
  }
})

onBeforeUnmount(() => {
  card?.destroy()
  lightNode?.remove()
})

/** Confirms the card with Stripe. Returns Stripe's refusal, or an empty string when the card is saved. */
const confirm = async (): Promise<string> => {
  if (!stripe || !card) return __('The card field is not ready yet. Try again in a moment.')
  const { error } = await stripe.confirmCardSetup(props.clientSecret, { payment_method: { card } })
  // A retry after a lost answer finds the card already saved.
  if (!error || error.setup_intent?.status === 'succeeded') return ''

  if (error.setup_intent?.status === 'canceled') {
    const reason = __('This attempt was closed. Start again to add your card.')
    emit('failed', reason)
    return reason
  }

  return error.message || __('Your bank did not approve this. Try again or use another card.')
}

defineExpose({ confirm })
</script>

<template>
  <div class="space-y-2">
    <p class="text-p-sm text-ink-gray-5">{{ __("Card details") }}</p>
    <div ref="host" class="rounded border border-outline-gray-2 bg-surface-white px-3 py-2.5 text-ink-gray-8" />
  </div>
</template>
