<script setup lang="ts">
import { computed } from 'vue'
import {
  Button,
  Combobox,
  ErrorMessage,
  Password,
  Radio,
  RadioGroup,
  Select,
  Skeleton,
  Spinner,
  TextInput,
} from 'frappe-ui'

import CodeBlock from '@/components/common/CodeBlock.vue'
import TaskStream from '@/components/tasks/TaskStream.vue'

import { useSetup } from '@/composables/setup/useSetup'

const {
  currentStep,
  errorMessage,
  isSubmitting,
  isProductionHandoff,
  isDone,
  pilotCommand,
  streamUrl,
  streamStatus,
  dbType,
  dbUser,
  dbPassword,
  dbMode,
  dbModeOptions,
  dbHost,
  dbPort,
  dbPortPlaceholder,
  appRepo,
  appBranch,
  country,
  countryOptions,
  rootUserPlaceholder,
  dbTypeOptions,
  branchOptions,
  validatingFramework,
  frameworkIsValid,
  stepSequence,
  stepNumber,
  isConfiguring,
  isInstalling,
  isLastConfigStep,
  modalWidthClass,
  stepTitle,
  stepSubtitle,
  goToNextStep,
  goToPreviousStep,
  startSetup,
  backToConfiguration,
  updateStreamStatus,
  onStreamDone,
  failInstall,
} = useSetup()

const activeDot = computed(() => (isConfiguring.value ? stepNumber.value - 1 : 3))

const dotClass = (index: number) => {
  if (index === activeDot.value) return 'w-5 bg-surface-gray-7'

  return index < activeDot.value ? 'w-1.5 bg-surface-gray-5' : 'w-1.5 bg-surface-gray-3'
}

const submit = () => (isLastConfigStep.value ? startSetup() : goToNextStep())
</script>

<template>
  <div class="flex justify-center px-4 pt-[12vh] pb-10 min-h-screen">
    <form class="flex flex-col w-full" :class="modalWidthClass" @submit.prevent="submit">
      <div class="flex items-center gap-1.5">
        <span
          v-for="index in 4"
          :key="index"
          class="rounded-full h-1.5 transition-all duration-200"
          :class="dotClass(index - 1)"
        />
      </div>

      <h1 class="mt-8 text-3xl-semibold text-ink-gray-9">{{ stepTitle }}</h1>
      <p v-if="stepSubtitle" class="mt-2 text-ink-gray-6 text-p-base">{{ stepSubtitle }}</p>

      <div class="mt-8">
        <div v-if="currentStep === 'loading'" class="flex flex-col gap-4">
          <Skeleton class="rounded-4 w-16 h-3" />
          <Skeleton class="rounded-4 h-7" />
        </div>

        <div v-if="currentStep === 'country'" class="flex flex-col gap-4">
          <Combobox
            v-model="country"
            label="Country"
            :options="countryOptions"
            placeholder="Search countries…"
          />
          <ErrorMessage v-show="errorMessage" :message="errorMessage" />
        </div>

        <div v-else-if="currentStep === 'database'" class="flex flex-col gap-5">
          <Select v-model="dbType" side="bottom" label="Engine" :options="dbTypeOptions" />

          <RadioGroup v-model="dbMode" padded size="md" class="-mx-3">
            <Radio
              v-for="option in dbModeOptions"
              :key="option.value"
              :value="option.value"
              :label="option.label"
              :description="option.description"
            />
          </RadioGroup>

          <template v-if="dbMode === 'external'">
            <div class="flex gap-3">
              <TextInput
                v-model="dbHost"
                class="flex-1"
                label="Host"
                required
                placeholder="db.example.com"
              />

              <TextInput
                v-model="dbPort"
                class="w-24"
                label="Port"
                :placeholder="dbPortPlaceholder"
              />
            </div>

            <TextInput
              v-model="dbUser"
              label="Root username"
              required
              :placeholder="rootUserPlaceholder"
            />

            <Password
              v-model="dbPassword"
              label="Root password"
              required
              placeholder="password"
              autocomplete="off"
              data-lpignore="true"
              data-1p-ignore
              data-bwignore
            />
          </template>

          <ErrorMessage v-show="errorMessage" :message="errorMessage" />
        </div>

        <div v-else-if="currentStep === 'customize'" class="flex flex-col gap-4">
          <Combobox
            v-model="appBranch"
            label="Frappe branch"
            :options="branchOptions"
            trigger="button"
            placeholder="Search or type a branch…"
          >
            <template #item-typed-branch="{ query }">Use branch “{{ query }}”</template>
          </Combobox>

          <TextInput v-model="appRepo" label="Frappe repository" required />

          <ErrorMessage v-if="errorMessage" :message="errorMessage" />

          <span
            v-else-if="validatingFramework"
            class="flex items-center gap-2 text-ink-gray-5 text-sm"
          >
            <Spinner class="size-3.5" />
            Checking repository
          </span>

          <span
            v-else-if="frameworkIsValid"
            class="flex items-center gap-1.5 text-ink-green-6 text-sm"
          >
            <span class="size-3.5 lucide-check" aria-hidden="true" />
            Found frappe
          </span>
        </div>

        <div v-show="isInstalling" class="flex flex-col gap-3">
          <ErrorMessage v-if="errorMessage" :message="errorMessage" />

          <span v-else class="flex items-center gap-2 text-ink-gray-8 text-base">
            <Spinner class="size-4 text-ink-gray-5" />
            {{ streamStatus }}
          </span>

          <TaskStream
            ref="terminal"
            :url="streamUrl"
            :guard-hidden-tab="true"
            @line="updateStreamStatus"
            @done="onStreamDone"
            @error="failInstall('Lost connection to the setup process.')"
          />
        </div>

        <div v-if="isDone && isProductionHandoff" class="flex flex-col gap-2">
          <span class="flex items-center gap-2 text-ink-gray-8 text-base">
            <Spinner class="size-4 text-ink-gray-5" />
            Finishing production setup
          </span>

          <p class="text-ink-gray-6 text-p-sm">This page reloads once your bench is live.</p>
        </div>

        <div v-if="isDone && !isProductionHandoff" class="flex flex-col gap-4">
          <div class="flex flex-col gap-1.5">
            <span class="text-ink-gray-6 text-sm">Develop locally</span>
            <CodeBlock :code="`${pilotCommand} start`" />
          </div>

          <div class="flex flex-col gap-1.5">
            <span class="text-ink-gray-6 text-sm">Deploy to production</span>
            <CodeBlock
              :code="`${pilotCommand} setup production --admin-domain <your-domain> --tls --letsencrypt-email <you@example.com>`"
            />
          </div>

          <p class="text-ink-gray-5 text-p-sm">This page reloads once the bench starts.</p>
        </div>
      </div>

      <template v-if="isConfiguring">
        <Button
          class="mt-8 w-full"
          type="submit"
          variant="solid"
          size="md"
          :loading="isSubmitting"
          :disabled="isLastConfigStep && !frameworkIsValid"
          :label="
            isLastConfigStep
              ? 'Set up bench'
              : currentStep === 'database' && dbMode === 'external'
                ? 'Verify credentials'
                : 'Next'
          "
        />

        <Button
          v-if="stepNumber > 1"
          class="mt-2 w-full"
          variant="ghost"
          size="md"
          label="Back"
          @click="goToPreviousStep"
        />
      </template>

      <Button
        v-if="isInstalling && errorMessage"
        class="mt-8 w-full"
        variant="subtle"
        size="md"
        label="Back to configuration"
        @click="backToConfiguration"
      />
    </form>
  </div>
</template>
