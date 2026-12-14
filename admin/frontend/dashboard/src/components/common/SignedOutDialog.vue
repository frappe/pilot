<script setup lang="ts">
import { Button, Dialog } from 'frappe-ui'

const signInAgain = () => {
  const redirect = `${window.location.pathname}${window.location.search}`
  window.location.assign(`/login?redirect=${encodeURIComponent(redirect)}`)
}
</script>

<template>
  <Dialog
    open
    size="sm"
    :dismissible="false"
    :show-close-button="false"
  >
    <div class="flex flex-col items-center pt-1 text-center">
      <span class="grid size-10 place-items-center rounded-6 bg-surface-gray-2">
        <span class="lucide-lock-keyhole size-5 text-ink-gray-6" aria-hidden="true" />
      </span>

      <h2 class="mt-4 text-xl-semibold text-ink-gray-8">Your session ended</h2>

      <p class="mt-2 text-base text-ink-gray-6">
        Sign in again to pick up where you left off.
      </p>

      <Button variant="solid" class="mt-6 w-full" label="Sign in again" @click="signInAgain" />
    </div>
  </Dialog>
</template>
