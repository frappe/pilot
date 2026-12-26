import { expect, test, type Page } from '@playwright/test'

const PROGRESS_URL = '/tests/host.html?progress=1'

// These follow Central's billing_api responses, which Pilot and Frappe pass through unchanged.
const trial = (state: 'Active' | 'Ended') => ({
  state,
  ends_on: '2026-10-21',
  days_left: state === 'Active' ? 5 : 0,
  deletes_on: '2026-10-28',
})

const billing = ({ onTrial = 'Active' as 'Active' | 'Ended' | null, hasCard = false, profileComplete = true } = {}) => ({
  currency: 'USD',
  plan: { name: 'Starter', subtitle: '1 vCPU · 2 GB RAM · 25 GB disk', specs: {} },
  estimate: { amount: '$0.00', note: 'Due Nov 1 · 16d left' },
  credit: { amount: '$0.00', note: 'Available credit', warning: false },
  payment_method: hasCard ? { name: 'pm-1', label: 'Visa •••• 4242' } : null,
  profile_complete: profileComplete,
  trial: onTrial ? trial(onTrial) : null,
})

const plans = (sufficient = true) => ({
  currency: 'USD',
  provider: 'Scaleway',
  region: 'Paris',
  current: 'starter',
  sufficient,
  plans: [
    { name: 'starter', title: 'Starter', subtitle: '1 vCPU · 2 GB RAM · 25 GB disk', price: '$18/mo', is_current: true },
    { name: 'pro', title: 'Pro', subtitle: '2 vCPU · 4 GB RAM · 40 GB disk', note: 'Up to 200 users', price: '$36/mo', is_current: false },
  ],
})

const trialPlans = () => ({
  message: {
    currency: 'USD',
    provider: 'Scaleway',
    region: 'Paris',
    current: null,
    selected: 'starter',
    sufficient: true,
    plans: [
      { name: 'starter', title: 'Starter', subtitle: '0.5 vCPU · 2 GB RAM · 40 GB SSD', price: '$20/mo', is_current: false },
      { name: 'pro', title: 'Pro', subtitle: '1 vCPU · 4 GB RAM · 80 GB SSD', price: '$40/mo', is_current: false },
    ],
  },
})

// A team that reaches the payment step with its invoice details already filled in.
const completeProfile = () => ({
  message: {
    currency: 'USD', legal_name: 'Acme Inc', email: '', address_line1: '1 Main St', city: 'Austin', state: '',
    country: 'United States', pincode: '', gstin: '', supported_currencies: ['USD', 'INR'],
  },
})

const upgrade = {
  get_plan_options: trialPlans,
  change_plan: () => ({ message: { queued: false, resized: false, progress_url: null } }),
  get_billing_profile: completeProfile,
  save_billing_profile: () => ({ message: { saved: true } }),
}

const razorpayCard = () => ({ message: [{ name: 'Razorpay', label: 'Razorpay', adapter_key: 'Razorpay', method_types: ['Card'] }] })

// A Razorpay Checkout that opens nothing, for tests that stop once it is asked to open.
async function stubRazorpay(page: Page) {
  await page.route('https://checkout.razorpay.com/v1/checkout.js', (route) =>
    route.fulfill({ contentType: 'application/javascript', body: 'window.Razorpay = class { on() {} open() {} }' }),
  )
}

const savedProfile = (calls: { method: string; form: URLSearchParams }[]) =>
  calls.filter((call) => call.method === 'save_billing_profile').at(-1)?.form

async function chooseTrialPlan(page: Page) {
  await page.getByRole('button', { name: 'Upgrade' }).click()
  await page.getByRole('button', { name: 'Continue', exact: true }).click()
}

type Responses = Record<string, (form: URLSearchParams) => { status?: number; message?: unknown; body?: object }>

async function openBilling(page: Page, responses: Responses) {
  const calls: { method: string; form: URLSearchParams }[] = []
  await page.route('**/api/method/**', async (route) => {
    const method = new URL(route.request().url()).pathname.split('.').pop()!
    const form = new URLSearchParams(route.request().postData() || '')
    calls.push({ method, form })
    // Central lists invoices as an array, empty for a site that has none.
    const answer = responses[method]?.(form) ?? { message: method === 'get_invoices' ? [] : {} }
    await route.fulfill({ status: answer.status ?? 200, json: answer.body ?? { message: answer.message } })
  })
  await page.goto('/tests/host.html')
  await page.evaluate(async () => {
    const { mountCloudSettings } = await import('/src/cloud-settings/runtime.ts')
    mountCloudSettings({ enabled: true, site_name: 'example.test' }, { panels: ['billing'] })
  })
  return calls
}

const accountLinks = () => ({
  message: { url: 'https://cloud.example.test', billing: '', change_plan: 'https://cloud.example.test/plans', server: '' },
})

const stripeOnly = () => ({ message: [{ name: 'Stripe', label: 'Stripe', adapter_key: 'Stripe', method_types: ['Card'] }] })

const emptyProfile = () => ({
  message: { currency: '', legal_name: '', email: '', address_line1: '', city: '', state: '', country: '', pincode: '', gstin: '', supported_currencies: ['USD', 'INR'] },
})

test('an active trial shows the days left above the plan, with one primary action', async ({ page }) => {
  await openBilling(page, { get_billing: () => ({ message: billing() }), get_account_url: accountLinks })

  await expect(page.getByText('Your free trial ends in 5 days')).toBeVisible()
  await expect(page.getByText(/This trial runs on Frappe Cloud until .+\. Upgrade to keep your site running\./)).toBeVisible()
  await expect(page.getByText(/credit/i)).toHaveCount(0)
  await expect(page.getByText('Free trial', { exact: true })).toBeVisible()
  await expect(page.getByText('Starter')).toHaveCount(0)
  await expect(page.getByRole('button', { name: 'Upgrade' })).toHaveCount(1)
  await expect(page.getByRole('button', { name: 'Change plan' })).toHaveCount(0)
  await expect(page.getByText('Estimated this cycle')).toHaveCount(0)
  await expect(page.getByText(/sleeps/)).toHaveCount(0)
})

test('a site whose billing another team manages names that team and loads nothing else', async ({ page }) => {
  const calls = await openBilling(page, {
    get_billing: () => ({ message: { managed_by: 'Acme Partners' } }),
    get_account_url: accountLinks,
  })

  await expect(page.getByText('Acme Partners manages billing for this site')).toBeVisible()
  await expect(page.getByText('Your plan, payments and invoices are handled by Acme Partners. Contact them to make a change.')).toBeVisible()
  await expect(page.getByRole('button', { name: 'Change plan' })).toHaveCount(0)
  expect(calls.map((call) => call.method)).not.toContain('reconcile_payment_setup')
  expect(calls.map((call) => call.method)).not.toContain('get_invoices')
})

test('an ended trial names the deletion date', async ({ page }) => {
  await openBilling(page, { get_billing: () => ({ message: billing({ onTrial: 'Ended' }) }), get_account_url: accountLinks })

  await expect(page.getByText('Your free trial has ended')).toBeVisible()
  await expect(page.getByText(/Your site on Frappe Cloud is stopped\. Upgrade before .+ to keep it and its data\./)).toBeVisible()
})

test('an upgrade picks the plan first, with the cheapest one selected', async ({ page }) => {
  const calls = await openBilling(page, {
    get_billing: () => ({ message: billing() }),
    get_account_url: accountLinks,
    ...upgrade,
    get_payment_gateways: stripeOnly,
  })

  await page.getByRole('button', { name: 'Upgrade' }).click()
  await expect(page.getByText('Step 1 of 2')).toBeVisible()
  await expect(page.getByRole('heading', { name: 'Choose your plan' })).toBeVisible()
  await expect(page.getByRole('radio', { name: /Starter/ })).toBeChecked()
  await expect(page.getByText(/Larger plans permanently increase/)).toHaveCount(0)

  await page.getByRole('radio', { name: /Pro/ }).check()
  await page.getByRole('button', { name: 'Continue', exact: true }).click()

  await expect(page.getByText('Step 2 of 2')).toBeVisible()
  await expect(page.getByText('Upgrading to', { exact: true })).toBeVisible()
  await expect(page.getByText('· $40/mo')).toBeVisible()
  expect(calls.find((call) => call.method === 'change_plan')?.form.get('plan')).toBe('pro')
})

test('an upgrade asks for invoice details and payment in one step after the plan', async ({ page }) => {
  const calls = await openBilling(page, {
    get_billing: () => ({ message: billing({ profileComplete: false }) }),
    get_account_url: accountLinks,
    ...upgrade,
    get_billing_profile: emptyProfile,
    get_payment_gateways: stripeOnly,
    create_payment_method_checkout: () => ({ message: { checkout_url: 'https://checkout.example.test/1', reference: 'ref-1' } }),
  })
  await page.evaluate(() => {
    window.open = () => null
  })

  await chooseTrialPlan(page)
  await expect(page.getByText('Step 2 of 2')).toBeVisible()
  await expect(page.getByRole('button', { name: 'Upgrade' })).toHaveCount(0)

  await page.getByRole('button', { name: 'Continue with Stripe' }).click()
  await expect(page.getByText('Enter the name to show on invoices.')).toBeVisible()
  expect(calls.some((call) => call.method === 'create_payment_method_checkout')).toBe(false)

  await page.getByLabel('Name on invoices').fill('Acme Inc')
  await page.getByLabel('Country').fill('United States')
  await page.getByLabel('Address').fill('1 Main St')
  await page.getByLabel('City').fill('Austin')
  await page.getByRole('button', { name: 'Continue with Stripe' }).click()

  await expect(page.getByRole('button', { name: 'Check status' })).toBeVisible()
  await expect(page.getByText('UPI')).toHaveCount(0)
  expect(savedProfile(calls)?.get('currency')).toBe('USD')
  expect(savedProfile(calls)?.get('address_line1')).toBe('1 Main St')
})

test('India asks for the state and PIN code and offers GSTIN', async ({ page }) => {
  await openBilling(page, {
    get_billing: () => ({ message: billing({ profileComplete: false }) }),
    get_account_url: accountLinks,
    ...upgrade,
    get_billing_profile: emptyProfile,
    get_payment_gateways: stripeOnly,
  })

  await chooseTrialPlan(page)
  await expect(page.getByText('I have a GSTIN')).toHaveCount(0)

  await page.getByLabel('Country').fill('India')
  await page.getByText('I have a GSTIN').click()
  await expect(page.getByRole('textbox', { name: /^GSTIN/ })).toBeVisible()
  await expect(page.getByRole('textbox', { name: /^State/ })).toBeVisible()
  await expect(page.getByRole('textbox', { name: /^PIN code/ })).toBeVisible()
})

test('with lists from Central, country and an Indian state are picked from dropdowns', async ({ page }) => {
  const calls = await openBilling(page, {
    get_billing: () => ({ message: billing({ profileComplete: false }) }),
    get_account_url: accountLinks,
    ...upgrade,
    get_billing_profile: () => ({
      message: { ...emptyProfile().message, countries: ['India', 'United States'], india_states: ['Karnataka', 'Maharashtra'] },
    }),
    get_payment_gateways: stripeOnly,
    create_payment_method_checkout: () => ({ message: { checkout_url: 'https://checkout.example.test/1', reference: 'ref-1' } }),
  })
  await page.evaluate(() => {
    window.open = () => null
  })

  await chooseTrialPlan(page)
  await page.getByLabel('Name on invoices').fill('Acme Pvt Ltd')
  await page.getByLabel('Address').fill('1 MG Road')
  const country = page.getByRole('button', { name: /^Country/ })
  const state = page.getByRole('button', { name: /^State/ })

  // The search starts empty, so typing finds a new country even with one already chosen.
  await country.click()
  await page.keyboard.type('Ind')
  await page.getByRole('option', { name: 'India', exact: true }).click()
  await state.click()
  await page.getByRole('option', { name: 'Karnataka', exact: true }).click()
  await country.click()
  await page.keyboard.type('United')
  await page.getByRole('option', { name: 'United States', exact: true }).click()
  await expect(page.getByRole('button', { name: /^State/ })).toHaveCount(0)
  await country.click()
  await page.keyboard.type('Ind')
  await page.getByRole('option', { name: 'India', exact: true }).click()
  await expect(state).not.toContainText('Karnataka')
  await state.click()
  await page.getByRole('option', { name: 'Karnataka', exact: true }).click()
  await page.getByLabel('PIN code').fill('560001')
  await page.getByLabel('City').fill('Bengaluru')
  await page.getByRole('button', { name: 'Continue with Stripe' }).click()

  await expect(page.getByRole('button', { name: 'Check status' })).toBeVisible()
  const saved = savedProfile(calls)
  expect(saved?.get('country')).toBe('India')
  expect(saved?.get('state')).toBe('Karnataka')
  expect(saved?.get('pincode')).toBe('560001')
  expect(saved?.get('currency')).toBe('INR')
})

test('a held mouse click picks a country and a calling code', async ({ page }) => {
  await openBilling(page, {
    get_billing: () => ({ message: billing({ profileComplete: false }) }),
    get_account_url: accountLinks,
    ...upgrade,
    get_billing_profile: () => ({ message: { ...emptyProfile().message, countries: ['India', 'United States'] } }),
    get_payment_gateways: razorpayCard,
  })
  await chooseTrialPlan(page)

  // A person holds the button for a moment, so focus reaches the option before the click selects it.
  const pick = async (trigger: string, option: RegExp) => {
    await page.getByRole('button', { name: new RegExp(`^${trigger}`) }).click()
    await page.getByRole('option', { name: option }).first().click({ delay: 100 })
  }

  await pick('Country', /^India$/)
  await expect(page.getByRole('button', { name: /^Country/ })).toContainText('India')
  await pick('Code', /\+44/)
  await expect(page.getByRole('button', { name: /^Code/ })).toContainText('+44')
})

test('a paid site moves to a bigger plan and opens the progress page', async ({ page }) => {
  const calls = await openBilling(page, {
    get_billing: () => ({ message: billing({ onTrial: null, hasCard: true }) }),
    get_account_url: accountLinks,
    ...upgrade,
    get_plan_options: () => ({ message: plans() }),
    change_plan: () => ({ message: { subscription: 'sub-1', queued: true, resized: true, action: 'ra-1', progress_url: PROGRESS_URL } }),
  })

  await page.getByRole('button', { name: 'Change plan' }).click()
  await expect(page.getByText('Current')).toBeVisible()
  await expect(page.getByRole('radio', { name: /Pro/ })).toHaveAccessibleName('Pro Up to 200 users')
  await expect(page.getByRole('radio', { name: /Starter/ })).toHaveAccessibleName('Starter Current')
  await expect(page.getByRole('button', { name: 'Choose a plan' })).toBeDisabled()

  await page.getByRole('radio', { name: /Pro/ }).check()
  await expect(page.getByText('Your site goes offline for a few minutes while it moves to Pro. A progress page brings you back when it is ready.')).toBeVisible()
  await page.getByRole('button', { name: 'Move to Pro' }).click()

  await expect(page).toHaveURL(/progress=1/)
  expect(calls.find((call) => call.method === 'change_plan')?.form.get('plan')).toBe('pro')
})

test('a plan change without a progress page says it has started', async ({ page }) => {
  await openBilling(page, {
    get_billing: () => ({ message: billing({ onTrial: null, hasCard: true }) }),
    get_account_url: accountLinks,
    ...upgrade,
    get_plan_options: () => ({ message: plans() }),
    change_plan: () => ({ message: { queued: true, resized: true, progress_url: null } }),
  })

  await page.getByRole('button', { name: 'Change plan' }).click()
  await page.getByRole('radio', { name: /Pro/ }).check()
  await page.getByRole('button', { name: 'Move to Pro' }).click()

  await expect(page.getByText('Your plan change has started. Your site restarts in a few minutes.')).toBeVisible()
})

test("Central's refusal shows beside the plan list", async ({ page }) => {
  await openBilling(page, {
    get_billing: () => ({ message: billing({ onTrial: null, hasCard: true }) }),
    get_account_url: accountLinks,
    ...upgrade,
    get_plan_options: () => ({ message: plans() }),
    change_plan: () => ({
      status: 417,
      body: { exc_type: 'ValidationError', _server_messages: JSON.stringify([JSON.stringify({ message: "Add a payment method to change this site's plan." })]) },
    }),
  })

  await page.getByRole('button', { name: 'Change plan' }).click()
  await page.getByRole('radio', { name: /Pro/ }).check()
  await page.getByRole('button', { name: 'Move to Pro' }).click()

  await expect(page.getByText("Add a payment method to change this site's plan.")).toBeVisible()
  await expect(page).not.toHaveURL(/progress=1/)
})

test('a spending limit blocks a bigger plan and says why', async ({ page }) => {
  await openBilling(page, {
    get_billing: () => ({ message: billing({ onTrial: null, hasCard: true }) }),
    get_account_url: accountLinks,
    ...upgrade,
    get_plan_options: () => ({ message: plans(false) }),
  })

  await page.getByRole('button', { name: 'Change plan' }).click()
  await page.getByRole('radio', { name: /Pro/ }).check()

  await expect(page.getByText('Your spending limit does not allow a bigger plan. Raise it in Frappe Cloud.')).toBeVisible()
  await expect(page.getByRole('button', { name: 'Move to Pro' })).toBeDisabled()
})

test('a failed plan list offers a retry, and Check more plans opens Central', async ({ page }) => {
  let attempts = 0
  await openBilling(page, {
    get_billing: () => ({ message: billing({ onTrial: null, hasCard: true }) }),
    get_account_url: accountLinks,
    ...upgrade,
    get_plan_options: () => (++attempts === 1 ? { status: 503, body: {} } : { message: plans() }),
  })

  await page.getByRole('button', { name: 'Change plan' }).click()
  await page.getByRole('button', { name: 'Try again' }).click()
  await expect(page.getByText('Current')).toBeVisible()

  // Record the link instead of opening it; the test domain does not exist.
  await page.evaluate(() => {
    window.open = (url) => ((window as unknown as { opened: unknown }).opened = String(url)) && null
  })
  await page.getByRole('button', { name: 'Check more plans', exact: true }).click()
  expect(await page.evaluate(() => (window as unknown as { opened: string }).opened)).toBe('https://cloud.example.test/plans')
})

test('India requires the state, PIN code and a phone, and the currency follows the country', async ({ page }) => {
  await stubRazorpay(page)
  const calls = await openBilling(page, {
    get_billing: () => ({ message: billing({ profileComplete: false }) }),
    get_account_url: accountLinks,
    ...upgrade,
    get_billing_profile: emptyProfile,
    get_payment_gateways: razorpayCard,
    add_payment_method: () => ({ message: { key_id: 'rzp_test', order_id: 'order_1', customer_id: 'cust_1', payment_method: 'pm-1', prefill: {} } }),
  })

  await chooseTrialPlan(page)
  await expect(page.getByLabel('Currency')).toHaveCount(0)

  await page.getByLabel('Name on invoices').fill('Acme Pvt Ltd')
  await page.getByLabel('Country').fill('India')
  await page.getByLabel('Address').fill('1 MG Road')
  await page.getByLabel('City').fill('Bengaluru')
  await page.getByRole('button', { name: 'Continue with Razorpay' }).click()

  await expect(page.getByText('Choose your state.')).toBeVisible()
  await expect(page.getByText('Enter your PIN code.')).toBeVisible()
  expect(calls.some((call) => call.method === 'add_payment_method')).toBe(false)

  await page.getByRole('textbox', { name: /^State/ }).fill('Karnataka')
  await page.getByRole('textbox', { name: /^PIN code/ }).fill('560001')
  await page.getByRole('button', { name: 'Continue with Razorpay' }).click()
  await expect(page.getByText('Enter a phone number. Razorpay needs it to save a card.')).toBeVisible()

  await page.getByRole('textbox', { name: /Phone/ }).fill('9876543210')
  await page.getByRole('button', { name: 'Continue with Razorpay' }).click()

  await expect.poll(() => calls.some((call) => call.method === 'add_payment_method')).toBe(true)
  expect(savedProfile(calls)?.get('currency')).toBe('INR')
})

test('a trial held by the spending limit says why and offers no payment action', async ({ page }) => {
  await openBilling(page, {
    get_billing: () => ({ message: { ...billing({ hasCard: true }), trial: { ...trial('Active'), held: true } } }),
    get_account_url: accountLinks,
    ...upgrade,
  })

  await expect(page.getByText('Your site is still on the free trial')).toBeVisible()
  await expect(page.getByText(/above your spending limit\. Choose a smaller plan, or contact support to raise the limit\./)).toBeVisible()
  await expect(page.getByRole('button', { name: 'Choose a plan' })).toHaveCount(1)
  await expect(page.getByRole('button', { name: 'Add payment method' })).toHaveCount(0)
})

test('Razorpay checkout takes clicks while the settings dialog is open', async ({ page }) => {
  await page.route('https://checkout.razorpay.com/v1/checkout.js', (route) =>
    route.fulfill({
      contentType: 'application/javascript',
      body: `window.Razorpay = class {
        constructor(options) { this.options = options }
        on() {}
        open() {
          const root = document.createElement('div')
          root.className = 'razorpay-container'
          root.style.cssText = 'position:fixed;inset:0;z-index:2147483647;background:#fff;padding:24px'
          root.innerHTML = '<label>Card number <input id="rzp-card"></label><button type="button" id="rzp-pay">Pay</button><button type="button" id="rzp-close">Close checkout</button>'
          root.querySelector('#rzp-close').onclick = () => { root.remove(); this.options.modal.ondismiss() }
          document.body.append(root)
        }
      }`,
    }),
  )
  await openBilling(page, {
    get_billing: () => ({ message: billing() }),
    get_account_url: accountLinks,
    ...upgrade,
    get_payment_gateways: () => ({ message: [{ name: 'Razorpay', label: 'Razorpay', adapter_key: 'Razorpay', method_types: ['Card'] }] }),
    add_payment_method: () => ({ message: { key_id: 'rzp_test', order_id: 'order_1', customer_id: 'cust_1', payment_method: 'pm-1', prefill: {} } }),
  })

  await chooseTrialPlan(page)
  await page.getByLabel('Phone').fill('9876543210')
  await page.getByRole('button', { name: 'Continue with Razorpay' }).click()

  await expect.poll(() => page.evaluate(() => getComputedStyle(document.body).pointerEvents)).toBe('none')
  const card = page.locator('#rzp-card')
  await card.click()
  await expect(card).toBeFocused()
  await expect(page.getByRole('heading', { name: 'Invoice and payment' })).toBeVisible()
  await page.locator('#rzp-pay').click()

  await page.locator('#rzp-close').click()
  await expect(page.getByRole('button', { name: 'Continue with Razorpay' })).toBeEnabled()
  await expect.poll(() => page.evaluate(() => document.getElementById('razorpay-checkout-clicks') !== null)).toBe(false)
})

test('Razorpay explains its mandate limit for a card and for UPI', async ({ page }) => {
  await openBilling(page, {
    get_billing: () => ({ message: billing() }),
    get_account_url: accountLinks,
    ...upgrade,
    get_billing_profile: () => ({ message: { ...emptyProfile().message, currency: 'INR', country: 'India', phone: '+91 9876543210' } }),
    get_payment_gateways: () => ({ message: [{ name: 'Razorpay', label: 'Razorpay', adapter_key: 'Razorpay', method_types: ['Card', 'UPI Autopay'] }] }),
  })

  await chooseTrialPlan(page)
  await expect(page.getByText('Razorpay shows a high limit. We charge only your monthly bill and refund the ₹1 setup payment.')).toBeVisible()
  await page.getByText('UPI Autopay', { exact: true }).click()
  await expect(page.getByText('Razorpay asks you to approve payments up to your spending limit.')).toBeVisible()
})

test('Razorpay needs a phone number before it opens', async ({ page }) => {
  const calls = await openBilling(page, {
    get_billing: () => ({ message: billing() }),
    get_account_url: accountLinks,
    ...upgrade,
    get_payment_gateways: () => ({ message: [{ name: 'Razorpay', label: 'Razorpay', adapter_key: 'Razorpay', method_types: ['Card', 'UPI Autopay'] }] }),
  })

  await chooseTrialPlan(page)
  await expect(page.getByText('UPI Autopay', { exact: true })).toBeVisible()
  await page.getByRole('button', { name: 'Continue with Razorpay' }).click()

  await expect(page.getByText('Enter a phone number. Razorpay needs it to save a card.')).toBeVisible()
  expect(calls.some((call) => call.method === 'add_payment_method')).toBe(false)
})

test('Razorpay takes the phone from the billing profile', async ({ page }) => {
  await openBilling(page, {
    get_billing: () => ({ message: billing() }),
    get_account_url: accountLinks,
    ...upgrade,
    get_billing_profile: () => ({ message: { ...emptyProfile().message, country: 'India', phone: '+91 9876543210' } }),
    get_payment_gateways: () => ({ message: [{ name: 'Razorpay', label: 'Razorpay', adapter_key: 'Razorpay', method_types: ['Card'] }] }),
  })

  await chooseTrialPlan(page)
  await expect(page.getByRole('button', { name: 'Continue with Razorpay' })).toBeVisible()
  await expect(page.getByRole('textbox', { name: /Phone/ })).toHaveCount(0)
})

test('a card that Central activates on return shows without Check status', async ({ page }) => {
  let reconciled = false
  await openBilling(page, {
    get_billing: () => ({ message: reconciled ? billing({ onTrial: null, hasCard: true }) : billing() }),
    get_account_url: accountLinks,
    ...upgrade,
    reconcile_payment_setup: () => {
      reconciled = true
      return { message: { activated: 1 } }
    },
  })

  await expect(page.getByText('Visa •••• 4242')).toBeVisible()
  await expect(page.getByText(/Cannot read properties/)).toHaveCount(0)
})

test('a card that fails verification says so and offers a fresh start', async ({ page }) => {
  await openBilling(page, {
    get_billing: () => ({ message: billing() }),
    get_account_url: accountLinks,
    ...upgrade,
    get_payment_gateways: stripeOnly,
    create_payment_method_checkout: () => ({ message: { checkout_url: 'https://checkout.example.test/1', reference: 'ref-1' } }),
    confirm_payment_method_checkout: () => ({
      message: { status: 'Failed', active: false, message: 'We could not verify this card. Try another card.' },
    }),
  })
  await page.evaluate(() => {
    window.open = () => null
  })

  await chooseTrialPlan(page)
  await page.getByRole('button', { name: 'Continue with Stripe' }).click()
  await page.getByRole('button', { name: 'Check status' }).click()

  await expect(page.getByText('We could not verify this card. Try another card.')).toBeVisible()
  await expect(page.getByRole('button', { name: 'Check status' })).toHaveCount(0)
  await expect(page.getByRole('button', { name: 'Continue with Stripe' })).toBeEnabled()
})

test('a payment method that converts the trial opens the progress page of its move', async ({ page }) => {
  let converted = false
  const moving = { ...billing({ onTrial: null, hasCard: true }), plan_change: { progress_url: PROGRESS_URL } }
  await openBilling(page, {
    get_billing: () => ({ message: converted ? moving : billing() }),
    get_account_url: accountLinks,
    ...upgrade,
    get_payment_gateways: stripeOnly,
    create_payment_method_checkout: () => ({ message: { checkout_url: 'https://checkout.example.test/1', reference: 'ref-1' } }),
    confirm_payment_method_checkout: () => {
      converted = true
      return { message: { status: 'Active', active: true } }
    },
  })
  await page.evaluate(() => {
    window.open = () => null
  })

  await chooseTrialPlan(page)
  await page.getByRole('button', { name: 'Continue with Stripe' }).click()
  await page.getByRole('button', { name: 'Check status' }).click()

  await expect(page).toHaveURL(/progress=1/)
})

test('a move that is still running opens its progress page when billing opens again', async ({ page }) => {
  const moving = { ...billing({ onTrial: null, hasCard: true }), plan_change: { plan: 'Pro', progress_url: PROGRESS_URL } }
  await openBilling(page, { get_billing: () => ({ message: moving }), get_account_url: accountLinks })

  await expect(page).toHaveURL(/progress=1/)
})

test('upgrade steps go to Pulse only when the site shares usage data', async ({ page }) => {
  let pulseLoads = 0
  await page.route('https://pulse.m.frappe.cloud/**', (route) => {
    pulseLoads++
    return route.abort()
  })
  await openBilling(page, {
    get_billing: () => ({ message: billing({ profileComplete: false }) }),
    get_account_url: accountLinks,
    ...upgrade,
    get_billing_profile: emptyProfile,
    get_payment_gateways: stripeOnly,
    boot_config: () => ({ message: { enabled: false } }),
  })

  await chooseTrialPlan(page)
  await page.getByRole('button', { name: 'Continue with Stripe' }).click()
  await expect(page.getByText('Enter the name to show on invoices.')).toBeVisible()
  expect(pulseLoads).toBe(0)

  // Desk has its own telemetry, which already knows whether the site shares usage data.
  await page.evaluate(() => {
    const events: unknown[] = []
    Object.assign(window, { events, frappe: { telemetry: { capture: (...args: unknown[]) => events.push(args) } } })
  })
  await page.getByLabel('Name on invoices').fill('Acme Inc')
  await page.getByRole('button', { name: 'Continue with Stripe' }).click()

  const events = await page.evaluate(() => (window as unknown as { events: [string, string, Record<string, unknown>][] }).events)
  expect(events[0][0]).toBe('upgrade_details_invalid')
  expect(events[0][1]).toBe('cloud_settings')
  expect(events[0][2].fields).toEqual(['address', 'city', 'country'])
  expect(JSON.stringify(events)).not.toContain('Acme Inc')
})

test('a Razorpay card that Central refuses shows the reason, not a wait', async ({ page }) => {
  await page.route('https://checkout.razorpay.com/v1/checkout.js', (route) =>
    route.fulfill({
      contentType: 'application/javascript',
      body: `window.Razorpay = class {
        constructor(options) { this.options = options }
        on() {}
        open() { this.options.handler({ razorpay_payment_id: 'pay_1', razorpay_order_id: 'order_1', razorpay_signature: 'sig' }) }
      }`,
    }),
  )
  await openBilling(page, {
    get_billing: () => ({ message: billing() }),
    get_account_url: accountLinks,
    ...upgrade,
    get_billing_profile: () => ({ message: { ...completeProfile().message, phone: '+91 9876543210' } }),
    get_payment_gateways: razorpayCard,
    add_payment_method: () => ({ message: { key_id: 'rzp_test', order_id: 'order_1', customer_id: 'cust_1', payment_method: 'pm-1', prefill: {} } }),
    confirm_payment_method: () => ({
      message: { payment_method: 'pm-1', status: 'Failed', message: "This card can't be saved for auto-pay right now." },
    }),
  })

  await chooseTrialPlan(page)
  await page.getByRole('button', { name: 'Continue with Razorpay' }).click()

  await expect(page.getByText("This card can't be saved for auto-pay right now.")).toBeVisible()
  await expect(page.getByText(/saved but not active yet/)).toHaveCount(0)
})

test('a card network that Central routes to Stripe opens its card field in the page', async ({ page }) => {
  await page.route('https://js.stripe.com/v3/', (route) =>
    route.fulfill({
      contentType: 'application/javascript',
      body: `window.Stripe = (key) => ({
        elements: () => ({ create: () => ({
          mount(node) {
            if (node.getRootNode() instanceof ShadowRoot) throw new Error('Elements cannot be mounted in a ShadowRoot.')
            node.dataset.stripeKey = key
          },
          destroy() {},
        }) }),
        confirmCardSetup: async () => ({}),
      })`,
    }),
  )
  const calls = await openBilling(page, {
    get_billing: () => ({ message: billing() }),
    get_account_url: accountLinks,
    ...upgrade,
    get_billing_profile: () => ({ message: { ...completeProfile().message, phone: '+91 9876543210' } }),
    get_payment_gateways: () => ({
      message: [
        { name: 'Razorpay', label: 'Razorpay', adapter_key: 'Razorpay', method_types: ['Card'], card_setup: 'in_app', networks: ['visa', 'rupay'] },
        { name: 'Stripe', label: 'Stripe', adapter_key: 'Stripe', method_types: ['Card'], card_setup: 'in_app', networks: ['mastercard'] },
      ],
    }),
    add_payment_method: () => ({ message: { payment_method: 'pm-2', client_secret: 'seti_1_secret', publishable_key: 'pk_test_1' } }),
    confirm_payment_method: () => ({ message: { payment_method: 'pm-2', status: 'Active' } }),
  })

  await chooseTrialPlan(page)
  await expect(page.getByText('Visa, RuPay', { exact: true })).toBeVisible()
  await page.getByText('Mastercard', { exact: true }).click()
  await page.getByRole('button', { name: 'Continue with Stripe' }).click()

  await expect(page.getByText('Card details')).toBeVisible()
  await expect(page.locator('[data-stripe-key="pk_test_1"]')).toHaveCount(1)
  await page.getByRole('button', { name: 'Save card' }).click()

  await expect.poll(() => calls.find((call) => call.method === 'confirm_payment_method')?.form.get('payment_method')).toBe('pm-2')
  expect(calls.some((call) => call.method === 'create_payment_method_checkout')).toBe(false)
})

test('Razorpay names a US$1 setup payment for a card billed in USD', async ({ page }) => {
  await openBilling(page, {
    get_billing: () => ({ message: billing() }),
    get_account_url: accountLinks,
    ...upgrade,
    get_payment_gateways: () => ({
      message: [{ name: 'Razorpay', label: 'Razorpay', adapter_key: 'Razorpay', method_types: ['Card'], card_setup: 'in_app', networks: ['visa'] }],
    }),
  })

  await chooseTrialPlan(page)
  await expect(page.getByText('Razorpay shows a high limit. We charge only your monthly bill and refund the US$1 setup payment.')).toBeVisible()
})

const cardGateway = (name: string, networks: string[]) => ({
  name, label: name, adapter_key: name, method_types: ['Card'], card_setup: 'in_app', networks,
})

// `confirm` is the body of confirmCardSetup in the Stripe.js stub.
async function openStripeCard(page: Page, confirm: string, responses: Responses = {}) {
  await page.route('https://js.stripe.com/v3/', (route) =>
    route.fulfill({
      contentType: 'application/javascript',
      body: `let attempts = 0
        window.Stripe = () => ({
          elements: () => ({ create: (type, options) => {
            document.body.dataset.cardColor = options.style.base.color
            return { mount() {}, destroy() {} }
          } }),
          confirmCardSetup: async () => { attempts++; ${confirm} },
        })`,
    }),
  )
  const calls = await openBilling(page, {
    get_billing: () => ({ message: billing() }),
    get_account_url: accountLinks,
    ...upgrade,
    get_payment_gateways: () => ({ message: [cardGateway('Razorpay', ['visa', 'rupay']), cardGateway('Stripe', ['mastercard'])] }),
    add_payment_method: () => ({ message: { payment_method: 'pm-2', client_secret: 'seti_1_secret', publishable_key: 'pk_test_1' } }),
    confirm_payment_method: () => ({ message: { payment_method: 'pm-2', status: 'Active' } }),
    ...responses,
  })

  await chooseTrialPlan(page)
  await page.getByText('Mastercard', { exact: true }).click()
  await page.getByRole('button', { name: 'Continue with Stripe' }).click()
  await expect(page.getByText('Card details')).toBeVisible()
  return calls
}

const callCount = (calls: { method: string }[], method: string) => calls.filter((call) => call.method === method).length

test('the Stripe card field takes its text colour from the page', async ({ page }) => {
  await openStripeCard(page, 'return {}')

  const color = await page.getByText('Card details').locator('xpath=following-sibling::div').evaluate((node) => getComputedStyle(node).color)
  await expect(page.locator('body')).toHaveAttribute('data-card-color', color)
  expect(color).not.toBe('rgb(0, 0, 0)')
})

test('a Stripe card whose confirmation was lost is confirmed again without a new setup', async ({ page }) => {
  let answers = 0
  const calls = await openStripeCard(
    page,
    `return attempts === 1 ? {} : { error: { message: 'A processing error occurred.', setup_intent: { status: 'succeeded' } } }`,
    { confirm_payment_method: () => (++answers === 1 ? { status: 500, body: {} } : { message: { payment_method: 'pm-2', status: 'Active' } }) },
  )
  await page.getByRole('button', { name: 'Save card' }).click()
  await expect(page.getByText('Something went wrong. Please try again.')).toBeVisible()
  await page.getByRole('button', { name: 'Save card' }).click()

  await expect.poll(() => callCount(calls, 'confirm_payment_method')).toBe(2)
  expect(callCount(calls, 'add_payment_method')).toBe(1)
})

test('a closed Stripe setup says so and offers a fresh start', async ({ page }) => {
  const calls = await openStripeCard(page, `return { error: { message: 'A processing error occurred.', setup_intent: { status: 'canceled' } } }`)
  await page.getByRole('button', { name: 'Save card' }).click()

  await expect(page.getByText('This attempt was closed. Start again to add your card.')).toBeVisible()
  await expect(page.getByRole('button', { name: 'Continue with Stripe' })).toBeEnabled()
  expect(callCount(calls, 'confirm_payment_method')).toBe(0)
})

test('an expired setup shows the reason from Central and offers a fresh start', async ({ page }) => {
  await openStripeCard(page, 'return {}', {
    confirm_payment_method: () => ({ message: { payment_method: 'pm-2', status: 'Expired', message: 'This setup expired. Start again to add it.' } }),
  })
  await page.getByRole('button', { name: 'Save card' }).click()

  await expect(page.getByText('This setup expired. Start again to add it.')).toBeVisible()
  await expect(page.getByRole('button', { name: 'Continue with Stripe' })).toBeEnabled()
})

test('the Card choice names only the networks a gateway takes now', async ({ page }) => {
  await openBilling(page, {
    get_billing: () => ({ message: billing() }),
    get_account_url: accountLinks,
    ...upgrade,
    get_payment_gateways: () => ({ message: [cardGateway('Razorpay', []), cardGateway('Stripe', ['visa', 'mastercard'])] }),
  })

  await chooseTrialPlan(page)
  await expect(page.getByText('Visa, Mastercard', { exact: true })).toBeVisible()
})

const PAY_WITH = [
  { instrument: 'Card', networks: ['visa', 'mastercard', 'rupay', 'diners'] },
  { instrument: 'UPI', networks: ['upi'] },
  { instrument: 'Netbanking', networks: [] },
]

const paidInRupees = (credit: object, blocker = 'no_settlement_source', overrides = {}) => ({
  message: {
    ...billing({ onTrial: null }),
    currency: 'INR',
    credit: { note: '', warning: true, available: false, amount: '₹ 0.00', pay_with: PAY_WITH, ...credit },
    next_bill: {
      amount: '₹ 4,177.20', subtotal: '₹ 3,540.00', tax: '₹ 637.20', tax_type: 'GST', charge_on: '2027-01-01', days_left: 9,
      lines: [], blockers: [{ code: blocker, title: '', fix: null }],
    },
    ...overrides,
  },
})

test('a team without enough credit adds some once, and the panel confirms it', async ({ page, context }) => {
  let paid = false
  await context.route('https://pay.example.test/**', (route) => route.fulfill({ body: 'checkout' }))
  const calls = await openBilling(page, {
    get_billing: () => paidInRupees(paid ? { amount: '₹ 5,000.00', available: true, warning: false } : {}),
    get_account_url: accountLinks,
    create_topup_checkout: () => ({ message: { reference: 'ref-1', checkout_url: 'https://pay.example.test/1' } }),
    get_checkout_status: () => ({ message: { status: paid ? 'paid' : 'pending' } }),
  })

  await expect(page.getByText(/^Add credit before/)).toBeVisible()
  await expect(page.getByText('Low credit')).toBeVisible()
  await page.getByRole('button', { name: 'Add credit' }).first().click()
  await expect(page.getByRole('img', { name: 'RuPay' })).toBeVisible()
  await page.getByRole('button', { name: 'Continue to payment' }).click()
  await expect(page.getByText('Enter an amount above ₹0.')).toBeVisible()
  expect(callCount(calls, 'create_topup_checkout')).toBe(0)

  await page.getByRole('button', { name: '₹ 5,000' }).click()
  await expect(page.getByRole('radio', { name: /Card/ })).toBeChecked()
  await page.getByRole('radio', { name: /Netbanking/ }).click()
  await page.keyboard.press('ArrowUp')
  await expect(page.getByRole('radio', { name: /UPI/ })).toBeFocused()
  await page.getByRole('button', { name: 'Continue to payment' }).click()
  await expect(page.getByText('Finish paying in the checkout tab')).toBeVisible()
  expect(calls.find((call) => call.method === 'create_topup_checkout')?.form.get('amount')).toBe('5000')
  expect(calls.find((call) => call.method === 'create_topup_checkout')?.form.get('instrument')).toBe('UPI')

  await page.getByRole('button', { name: 'Check payment' }).click()
  await expect(page.getByText(/We haven't received the payment yet/)).toBeVisible()
  paid = true
  await page.getByRole('button', { name: 'Check payment' }).click()
  await expect(page.getByText('Covers your next payment.')).toBeVisible()
  await expect(page.getByText('Finish paying in the checkout tab')).toHaveCount(0)
})

test('credit that covers the next payment asks for nothing', async ({ page }) => {
  await openBilling(page, {
    get_billing: () => paidInRupees({ amount: '₹ 9,000.00', available: true, warning: false }, 'no_active_method'),
    get_account_url: accountLinks,
  })

  await expect(page.getByText('Covers your next payment.')).toBeVisible()
  await expect(page.getByText(/^Add (a card|credit) before/)).toHaveCount(0)
  await expect(page.getByText('Low credit')).toHaveCount(0)
})

test('a refused top-up shows the reason in the form', async ({ page }) => {
  await openBilling(page, {
    get_billing: () => paidInRupees({ amount: '₹ 100.00', available: true }, 'on_session_mode'),
    get_account_url: accountLinks,
    create_topup_checkout: () => ({ status: 417, body: { _server_messages: JSON.stringify([JSON.stringify({ message: 'Payments are paused.' })]) } }),
  })

  await expect(page.getByText("Your credit won't cover your next payment")).toBeVisible()
  await page.getByRole('button', { name: 'Add credit' }).first().click()
  await page.getByRole('button', { name: '₹ 1,000', exact: true }).click()
  await page.getByRole('button', { name: 'Continue to payment' }).click()
  await expect(page.getByText('Payments are paused.')).toBeVisible()
})

test('adding credit asks for missing billing details first', async ({ page }) => {
  await openBilling(page, {
    get_billing: () => paidInRupees({}, 'no_settlement_source', { profile_complete: false }),
    get_account_url: accountLinks,
    get_billing_profile: () => ({ message: { ...completeProfile().message, currency: 'INR', country: 'India', state: 'Maharashtra', phone: '+91 9876543210' } }),
    save_billing_profile: () => ({ message: { saved: true } }),
  })

  await page.getByRole('button', { name: 'Add credit' }).first().click()
  await expect(page.getByText('Step 1 of 2')).toBeVisible()
  await page.getByRole('button', { name: /^(Save|Continue)/ }).click()
  await expect(page.getByText('Step 2 of 2')).toBeVisible()
  await expect(page.getByRole('button', { name: 'Continue to payment' })).toBeVisible()
})

test('an older Central that sends no choices still sells credit', async ({ page }) => {
  await openBilling(page, {
    get_billing: () => paidInRupees({ pay_with: undefined }),
    get_account_url: accountLinks,
  })

  await page.getByRole('button', { name: 'Add credit' }).first().click()
  await expect(page.getByRole('button', { name: 'Continue to payment' })).toBeVisible()
  await expect(page.getByRole('radio')).toHaveCount(0)
})

test('a team billed in USD is asked for a card, not credit', async ({ page }) => {
  await openBilling(page, {
    get_billing: () => paidInRupees({ amount: '$0.00' }, 'no_settlement_source', { currency: 'USD' }),
    get_account_url: accountLinks,
  })

  await expect(page.getByText(/^Add a card before/)).toBeVisible()
  await expect(page.getByRole('button', { name: 'Add credit' })).toHaveCount(0)
})
