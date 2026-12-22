import { expect, test } from '@playwright/test'

test.beforeEach(async ({ page }) => {
  await page.goto('/sites')
  const site = page
    .getByRole('link')
    .filter({ has: page.getByRole('button', { name: 'Site actions' }) })
    .filter({ hasNotText: 'e2e-' })
  await site.first().click()

  await expect(page).toHaveURL(/\/sites\/.+/)
})

test('Opens on the overview', async ({ page }) => {
  await expect(page.getByRole('tab', { name: 'Overview' })).toHaveAttribute('aria-selected', 'true')
})

test('Shows the site apps', async ({ page }) => {
  await page.getByRole('tab', { name: 'Apps' }).click()

  await expect(page).toHaveURL(/\/apps$/)
  await expect(page.getByText('Frappe', { exact: true })).toBeVisible()
})

test('Switches tabs', async ({ page }) => {
  await page.getByRole('tab', { name: 'Backups' }).click()

  await expect(page).toHaveURL(/\/backups$/)
})

test('Opens site actions', async ({ page }) => {
  await page.getByRole('button', { name: 'Site actions' }).click()

  const menu = page.getByRole('menu', { name: 'Site actions' })
  await expect(menu.getByRole('menuitem', { name: 'Back up now' })).toBeVisible()
})
<<<<<<< HEAD
=======

test('Checks for app updates from site actions', async ({ page }) => {
  let checks = 0
  let results = 0

  await page.route('**/api/v1/apps/fetch', (route) =>
    route.fulfill({ status: 202, json: { task_id: `e2e-check-${++checks}` } }),
  )
  await page.route(/\/api\/v1\/tasks\/e2e-check-/, (route) => {
    const path = new URL(route.request().url()).pathname

    if (!path.endsWith('/output/content')) return route.fulfill({ json: { status: 'success' } })

    const updates = path.includes('e2e-check-1') ? {} : { frappe: { current: 'abc', target: 'def' } }

    results++

    return route.fulfill({ body: JSON.stringify(updates) })
  })

  await page.reload()
  await expect.poll(() => results).toBe(1)
  await expect(page.getByRole('button', { name: 'Update available' })).toBeHidden()

  await page.getByRole('button', { name: 'Site actions' }).click()
  await page.getByRole('menuitem', { name: 'Check for updates' }).click()

  await expect(page.getByText('Updates are available')).toBeVisible()
  await page.getByRole('button', { name: 'Update available' }).click()
  await expect(page.getByText('Updates every site on this bench')).toBeVisible()
})
>>>>>>> eb97be7 (fix(ui): hide backup sites option when nothing migrates (#1102))
