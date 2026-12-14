import { expect, test } from '@playwright/test'

const firstSite = async (page) => {
  const res = await page.request.get('/api/v1/database/sites')
  const sites = await res.json()

  return sites.find((site) => !site.name.startsWith('e2e-')).name
}

test('Shows server-wide size', async ({ page }) => {
  await page.goto('/database/analyzer')

  await expect(page.getByText('Server-wide')).toBeVisible()
  await expect(page.getByText('Total size')).toBeVisible()
})

test('Shows table sizes for a site', async ({ page }) => {
  const site = await firstSite(page)

  await page.goto('/database/analyzer')
  await page.getByRole('combobox').filter({ hasText: 'All databases' }).click()
  await page.getByRole('option', { name: site, exact: true }).click()
  await page.getByPlaceholder('Search tables').fill('tabDocType')

  await expect(page.getByRole('cell', { name: 'tabDocType', exact: true })).toBeVisible()
})

test('Kills a running query', async ({ page }) => {
  const site = await firstSite(page)
  const query = `SELECT SLEEP(${60 + (Date.now() % 60)})`
  page.request.post('/api/v1/database/queries', { data: { site, query, read_only: true } }).catch(() => {})

  await expect
    .poll(async () => (await page.request.get('/api/v1/database/processlist')).text())
    .toContain(query)

  await page.goto('/database/analyzer/processes')

  const row = page.getByRole('row').filter({ hasText: query })
  await row.getByRole('button', { name: 'Kill' }).click()
  await page.getByRole('dialog', { name: 'Kill database process' }).getByRole('button', { name: 'Kill process' }).click()

  await expect(row).toBeHidden()
})
