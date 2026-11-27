import { expect, test } from '@playwright/test'
import type { APIResponse, Page } from '@playwright/test'
import type { Provider } from '../src/types/api'

declare const process: { env: Record<string, string | undefined> }

const ADMIN_USER = process.env.HM_ADMIN_USER ?? 'admin'
const ADMIN_PASS = process.env.HM_ADMIN_PASS ?? '123456'

type ProviderFlags = {
  enabled?: boolean
  is_default_vision?: boolean
}

async function login(page: Page): Promise<void> {
  await page.goto('/login')
  await page.getByLabel('用户名').fill(ADMIN_USER)
  await page.getByLabel('密码').fill(ADMIN_PASS)
  await page.getByRole('button', { name: '登录', exact: true }).click()
  await expect(page).toHaveURL(/\/dashboard/)
}

async function authHeaders(page: Page): Promise<{ Authorization: string }> {
  const token = await page.evaluate(() => localStorage.getItem('hm_token'))
  if (!token) throw new Error('missing auth token after login')
  return { Authorization: `Bearer ${token}` }
}

async function responseData<T>(response: APIResponse): Promise<T> {
  const body = await response.json()
  if (!response.ok() || body.code !== 0) {
    throw new Error(`provider API failed: HTTP ${response.status()}, code ${body.code}`)
  }
  return body.data as T
}

async function listProviders(page: Page): Promise<Provider[]> {
  const response = await page.request.get('/api/v1/providers?page=1&page_size=100', {
    headers: await authHeaders(page),
  })
  const data = await responseData<{ list: Provider[] }>(response)
  return data.list
}

async function createVisionProvider(page: Page, name: string): Promise<Provider> {
  const response = await page.request.post('/api/v1/providers', {
    headers: await authHeaders(page),
    data: {
      provider_name: name,
      api_base_url: 'https://example.com/v1',
      api_key: 'e2e-defaults-key',
      model_name: 'e2e-defaults-model',
      timeout_seconds: 30,
      retry_count: 0,
      enabled: true,
      supports_vision: true,
      supports_qa: false,
      supports_tool_calling: false,
      is_default_vision: false,
      is_default_qa: false,
    },
  })
  return responseData<Provider>(response)
}

async function updateProvider(
  page: Page,
  provider: Provider,
  flags: ProviderFlags,
): Promise<Provider> {
  const response = await page.request.put(`/api/v1/providers/${provider.id}`, {
    headers: await authHeaders(page),
    data: {
      provider_name: provider.provider_name,
      api_base_url: provider.api_base_url,
      model_name: provider.model_name,
      ...flags,
    },
  })
  return responseData<Provider>(response)
}

async function deleteProvider(page: Page, provider: Provider): Promise<void> {
  const response = await page.request.delete(`/api/v1/providers/${provider.id}`, {
    headers: await authHeaders(page),
  })
  await responseData<Record<string, never>>(response)
}

async function openEditor(page: Page, providerName: string): Promise<void> {
  const row = page.locator('table.table tbody tr').filter({ hasText: providerName })
  await expect(row).toHaveCount(1)
  await row.getByRole('button', { name: '编辑', exact: true }).click()
  await expect(page.locator('.dialog h3')).toHaveText('编辑模型服务')
}

test('PUT 默认视觉标志在重载后持久化，并重置先前默认的 sibling', async ({ page }) => {
  test.setTimeout(90_000)
  await login(page)
  const originalProviders = await listProviders(page)
  const originalDefaults = originalProviders.filter((provider) => provider.is_default_vision)
  const suffix = Date.now()
  const created: Provider[] = []

  try {
    const providerA = await createVisionProvider(page, `e2e-default-a-${suffix}`)
    created.push(providerA)
    const providerB = await createVisionProvider(page, `e2e-default-b-${suffix}`)
    created.push(providerB)
    await updateProvider(page, providerA, { is_default_vision: true })

    await page.goto('/providers')
    await expect(page.locator('table.table')).toBeVisible()
    await openEditor(page, providerB.provider_name)

    const defaultVision = page
      .locator('.dialog')
      .getByLabel('设为视觉模型', { exact: true })
    await expect(defaultVision).not.toBeChecked()
    await defaultVision.check()
    const updateResponse = page.waitForResponse(
      (response) =>
        response.request().method() === 'PUT' &&
        response.url().endsWith(`/api/v1/providers/${providerB.id}`),
    )
    await page.getByRole('button', { name: '保存修改', exact: true }).click()
    expect((await updateResponse).status()).toBe(200)
    await expect(page.locator('.dialog-mask')).toHaveCount(0)

    await page.reload()
    await expect(page.locator('table.table')).toBeVisible()
    await openEditor(page, providerB.provider_name)
    await expect(
      page.locator('.dialog').getByLabel('设为视觉模型', { exact: true }),
    ).toBeChecked()
    await page.getByRole('button', { name: '取消', exact: true }).click()

    await openEditor(page, providerA.provider_name)
    await expect(
      page.locator('.dialog').getByLabel('设为视觉模型', { exact: true }),
    ).not.toBeChecked()
    await page.getByRole('button', { name: '取消', exact: true }).click()

    const persisted = await listProviders(page)
    expect(
      persisted.find((provider) => provider.id === providerB.id)?.is_default_vision,
    ).toBe(true)
    expect(
      persisted.find((provider) => provider.id === providerA.id)?.is_default_vision,
    ).toBe(false)
  } finally {
    for (const provider of created) {
      await updateProvider(page, provider, { enabled: false, is_default_vision: false })
    }
    for (const provider of originalDefaults) {
      await updateProvider(page, provider, { is_default_vision: true })
    }
    for (const provider of [...created].reverse()) {
      await deleteProvider(page, provider)
    }
  }
})
