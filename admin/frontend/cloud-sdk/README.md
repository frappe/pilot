# @frappe/cloud-sdk

Use Cloud Settings in a Frappe app. The SDK provides typed API calls and a ready-to-use settings dialog. It works in Desk, React, Vue, and plain browser pages.

Use the shared dialog for a consistent Cloud Settings experience across apps. If your app needs its own UI, use the API calls without the dialog.

## Requirements

- A Pilot-managed Frappe site with the Cloud Settings server APIs.
- A signed-in user with the System Manager role.
- The site's session cookie. Write calls also need `frappe.csrf_token` or `window.csrf_token`.

The server checks access on every call. The browser does not receive Pilot or Central credentials.

## Install

```sh
npm install @frappe/cloud-sdk
```

The package holds the API calls and a small loader. It does not hold the UI. When you first open the dialog, the loader imports the UI from the site's Pilot server, at the `esm/` path next to the script URL in `bundle.js` of `get_context`. Each panel then loads when it is first shown. So a Pilot update changes the UI in every app, and your app does not need a new release. You do not need to add Vue, Frappe UI, or a stylesheet to your app.

The browser must reach the Pilot server, and the page's Content Security Policy must allow scripts from it. If the UI does not load, `openCloudSettings()` rejects with a message that says so.

The dialog uses the Inter font. If the page does not load Inter, the dialog adds it to the page the first time it opens.

## Open Cloud Settings

Show your button only when `isCloudSettingsAvailable()` returns `true`. Call `openCloudSettings()` when the user clicks it.

```ts
import { isCloudSettingsAvailable, openCloudSettings, closeCloudSettings } from '@frappe/cloud-sdk'

const available = await isCloudSettingsAvailable()

async function openSettings() {
  try {
    await openCloudSettings({ panels: ['billing', 'domains', 'advanced'] })
  } catch (error) {
    // Show this message in your app's alert or error component.
    console.error(error instanceof Error ? error.message : 'Could not open Cloud Settings.')
  }
}

// Call this when the host page or component is removed.
closeCloudSettings()
```

In React, use `onClick={openSettings}`. In Vue, use `@click="openSettings"`. In a plain page, use `button.addEventListener('click', openSettings)`. Disable the button while the dialog opens.

Availability is asynchronous. It returns `false` for an unavailable site or a permission denial. A connection error rejects the call. Handle that error in your app too. Importing the package is safe during server rendering. Opening the dialog requires a browser.

## Select panels and appearance

```ts
await openCloudSettings({
  panels: ['billing', 'domains'],
  tab: 'domains',
  theme: 'auto',
  onClose: () => console.log('Cloud Settings closed'),
})
```

| Option | Purpose |
| --- | --- |
| `panels` | Select which panels to show. Omit it or use an empty array to show all. Unknown names are ignored. This option does not change permissions. |
| `tab` | Select the first panel. The default is the first visible panel. |
| `theme` | Use `auto`, `light`, or `dark`. Auto follows `html[data-theme="dark"]` or `html.dark`. |
| `translate` | Supply `(message, values?) => string`. The default uses Frappe's translation catalog and replaces numbered values. |
| `onClose` | Run a callback after the dialog closes. |
| `context` | Supply a `CloudContext`. Without it, the SDK reads the current site's context. |
| `target` | Render the panels inside this element instead of a dialog. See [Mount inline](#mount-inline). |
| `app` | Name the app that serves this page, such as `crm`. When the user uninstalls that app from the Marketplace panel, the page no longer exists, so Cloud Settings sends the user to `/desk`. Omit it in Desk. |

Panel names: `billing`, `marketplace`, `analytics`, `domains`, `backups`, `usage`, `site-config`, `maintenance`, and `advanced`.

The dialog uses Espresso components. On a phone, it fills the viewport and has a panel selector. It keeps clear of the notch and the home indicator when the page sets `viewport-fit=cover` in its viewport meta tag. On a desktop, it has a sidebar. Its styles, menus, dialogs, alerts, and toasts stay inside a shadow root. Closing removes the UI and returns focus to the button. Opening again replaces the current dialog. Closing also cancels a pending open.

## Mount inline

An app with its own settings page can show the panels inside it. Pass the element to fill as `target`. The panels fill its height, so give the element one. With one panel, the UI has no sidebar and no panel selector, so the app's own navigation stays the only one. With several panels, the sidebar shows inside the element.

```ts
await openCloudSettings({ target: document.querySelector('#cloud-settings'), panels: ['billing'] })

// Call this when the host page or component is removed.
closeCloudSettings()
```

Opening again, inline or as a dialog, replaces the mounted UI. Menus, dialogs, and toasts stay inside the element's shadow root.

The inline UI is in the tab order, so Tab moves from the host page into the panels. A host can show the inline UI inside its own modal. Then Esc, or a click outside the open Cloud menu or dialog, closes it and also the host modal. To prevent this, ignore the modal's close while `fc-cloud-settings[overlay-open]` exists. The element has this attribute while a Cloud menu or dialog is open.

```ts
const isCloudOverlayOpen = () => !!document.querySelector('fc-cloud-settings[overlay-open]')
```

```vue
<Dialog :open="show" @update:open="(open) => (open || !isCloudOverlayOpen()) && (show = open)">
```

## Use API calls without the dialog

You can build your own pages, panels, or controls with the API calls. The `/api` import does not load the shared UI. Your app controls the layout and handles loading, empty states, errors, and success feedback.

```ts
import { getBilling, getDomains } from '@frappe/cloud-sdk/api'

const billing = await getBilling()
const domains = await getDomains()
```

The root import and `/api` export the same API calls and TypeScript models. Use `/api` when you only need data.

Build your own UI on the read calls, for example a plan badge or a banner. For changes, open the dialog on the right panel, such as `openCloudSettings({ tab: 'billing' })`. The action calls follow the dialog's flows, and their steps can change between versions. Payment setup is an example.

| Area | Read calls | Action calls |
| --- | --- | --- |
| Site | `getContext`, `getAccountUrl`, `getTask` | None |
| Billing | `getBilling`, `getPlanOptions`, `getBillingProfile`, `getPaymentGateways`, `getInvoices`, `getInvoicePdf` | Change plan, save profile, set up or remove a payment method, reconcile setup, pay an invoice (`createInvoiceCheckout`, then `getCheckoutStatus`), create the server's AI key, set its monthly limit |
| Apps | `getMarketplaceApps` | Install, uninstall, update |
| Domains | `getDomains` | Read DNS records, add, remove, set primary |
| Backups | `getBackups`, `getBackupDownloadLinks` | Create, delete |
| Monitoring | `getAnalytics`, `getUptime`, `getStorage` | Refresh storage |
| Site config | `getSiteConfig` | Update config |
| Maintenance | None | Clear cache, migrate |

Requests use the current origin and session. They time out after 30 seconds. The SDK does not retry write calls.

`getBilling` returns `next_bill`: this site's server's share of the team's next bill, with `amount`, `subtotal`, `tax`, `tax_type`, `charge_on`, `days_left`, the `lines` behind it, and `blockers`, the reasons the team's charge would fail. Show a warning only for a blocker. `getInvoices` returns this server's share of each team invoice, newest first. `has_pdf` and `can_pay` are true only when the invoice covers this server alone, because the invoice PDF and its payment cover the whole team. `getInvoicePdf(invoice)` returns `{ filename, content }`, with the PDF as base64.

When someone else, such as a partner, pays for the site's server, `getBilling` returns only `{ managed_by }`, the name of the team that manages billing. The Billing panel then shows who manages billing instead of the plan, the Advanced panel does not link to the Frappe Cloud account, and the other billing calls fail. An app can still open `openCloudSettings({ tab: 'billing' })`, and the user sees who to contact. Cloud Settings is open to every System Manager on the site, so on any other server each of them can change billing. Give System Manager only to people who may manage billing.

`changePlan(plan)` returns `{ queued, resized, progress_url }`. A new size stops the site for a few minutes. When `progress_url` is set, open it: the page lives on Central and brings the user back when the site is ready. During a free trial, the call resizes nothing: Central keeps the plan, and the site moves to it when a payment method converts the trial. `getPlanOptions` then lists the paid plans the trial may move to, with `selected` set to the plan it moves to. `getBilling` returns `plan_change.progress_url` while a plan change runs, such as that move.

`getBilling` returns `ai_credits` when the server has an AI key: its `state`, its `window` (`Total` for a trial key, `Monthly` for a key of the team), its `cap` in US dollars and the amount `spent`. `can_add_ai_key` is true when the server is paid and has no live AI key of its team. `createAiKey()` then gives the server a key with the plan's AI credits as its monthly cap, and returns `{ cap }`. It fails when the plan comes with no AI credits. The key goes to every site on the server and never to the browser. The Billing panel calls it without a prompt when `ai_credits` is empty, and shows a Create new key button when the team removed the key, where `ai_credits.state` is `Ended`. `setAiCreditCap(cap)` sets the monthly cap of the key, in whole US dollars from 1, and returns `{ cap }`. Central refuses a cap that the team's plan does not allow. Both calls need a site whose Frappe version forwards the `ai-key` route to Pilot. An older site refuses them.

## Handle feedback and errors

| State | Dialog behavior |
| --- | --- |
| Loading | Show a skeleton in the panel. |
| No data | Show an empty message and the next available action. |
| Load failed | Show an error in the panel with a Try again button. |
| Form or action failed | Show the error beside the form or action. |
| Action running | Show a loading button and disable conflicting actions. |
| Action complete | Refresh the data or show a short success toast. |
| Task still running | Show a background status message. Closing the UI stops polling, not the server task. |

Direct API calls and errors before the dialog opens belong to your app. Catch `CloudSettingsError` and show its `message`. It also has `status`, `serverMessages`, and `excType`. Status `0` means a network failure. Messages are plain text.

## Use the Desk bundle

Pilot serves two builds of the same UI under `/embed/cloud-settings/`:

| Path | Format | Used by |
|---|---|---|
| `cloud-settings.js` | One classic script | Desk, through `frappe.cloudSettings.show(context, options)`. It also exposes `window.FrappeCloudSettings` with the same availability, open, and close methods. |
| `esm/cloud-settings.js` and `esm/chunks/` | ES module with a chunk per panel | The npm package |

Both entry files revalidate on every load, so a Pilot update takes effect at once. Chunk names contain a content hash, so the browser caches them for a year. The ES files are sent with `Access-Control-Allow-Origin: *`, because a site imports them from the Pilot origin.

## What needs a release

| Change | Release |
|---|---|
| Anything inside the dialog, such as copy, layout, fields, or flows that use existing calls | Pilot update |
| New data in a response | Central deploy. The Frappe proxy passes responses through. |
| A new or renamed call the dialog makes | Frappe release, because the whitelisted proxy methods live in Frappe |
| The public API of this package: `openCloudSettings` options, panel names, `isCloudSettingsAvailable`, or the typed calls in `@frappe/cloud-sdk/api` | New version of this package, then an upgrade in each app |

## Release

Raise `version` in `package.json` and `package-lock.json` in a pull request. When it merges into `develop`, the `Publish Cloud SDK` workflow tests, builds and publishes that version to npm. It skips a version that npm already has. Run the workflow by hand to publish the current version again after a failed run.

npm trusts the workflow through trusted publishing, so the repository holds no npm token. A package maintainer sets this once on npmjs.com: in the `@frappe/cloud-sdk` settings, add a GitHub Actions trusted publisher for the repository `frappe/pilot` and the workflow `cloud-sdk-publish.yml`.

## Build and test

Run `npm test` and `npm run build` in this package. Run `npm run build` in `admin/frontend/in-app-embed` to build both Pilot outputs into `admin/backend/static/in-app-embed/cloud-settings/`. That build also checks that the ES runtime exports its methods, contains its styles, and loads panels on demand.

To run browser regression tests, install the dependencies in `admin/frontend/dashboard` and `admin/frontend/in-app-embed`, then build this package and the in-app embed. Run `npx playwright install chromium` and `npx playwright test --config cloud-settings.config.ts` from `admin/frontend/dashboard`. The tests check that the SDK loads the UI from Pilot and loads a panel only when it is shown, dialog cleanup, custom feedback translations, task cancellation and resume, and the phone layout. `cloud-settings-billing.spec.ts` checks the billing tab: the trial notice and its states, the billing details and payment steps during a trial, the country and Indian state lists, a card that fails verification, the plan list, the move to the progress page, and the refusal, spending limit and retry states. `cloud-settings-marketplace.spec.ts` checks that a trial keeps the app it is for, the backup offer before an uninstall, the move to Desk after the host app is removed, the logo and position of a task card, and that app details wait for the pointer to move. CI runs these tests in the MariaDB browser job.

To test all panels with sample data, build this package and the in-app embed. Run `python3 -m http.server 8123` from the repository root. Open `http://localhost:8123/admin/frontend/cloud-sdk/tests/embed.html`. No real payment or site action runs in this fixture.

To test billing without host metadata, run this from the Pilot repository:

```sh
.venv/bin/python -m scripts.cloud_settings_simulator --bench-root /path/to/local/bench
```

Use a local development site that has the server APIs and a button to open the dialog. Set that site's `pilot_endpoint` to `http://127.0.0.1:8003`, then clear its cache. Keep its existing site token. Sign in as a System Manager and open Billing. The simulation controls are at `http://127.0.0.1:8124`. Save the sample profile, complete the local checkout, then click Check status. To test the trial flow, choose **Start a free trial** on the controls page: Billing then shows an open trial with no invoices, and a completed checkout converts it. **End the free trial** shows a trial that ended without converting. When the trial converts to a bigger plan, Billing shows the move, then sends the browser to a simulated progress page, which returns to the site when the move ends. Start the simulator with `--trial-app <app>` to name the app the trial is for, as Central does. The Marketplace panel then keeps that app installed until the trial converts. The simulation answers as Central does: the country and GST state lists come from the bench's Frappe and Central apps, an address in India bills in INR through Razorpay and every other country in USD through Stripe, and a trial offers only the paid plans. Razorpay Checkout needs real Razorpay keys, so the simulation stops at that step. You can reset the data or simulate an API failure. State stays in memory. Billing makes no real charges. Other Pilot operations still use the real local bench. Stop the simulator and restore the original endpoint when finished.
