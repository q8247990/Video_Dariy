import { act } from 'react'
import type { ReactNode } from 'react'
import { createRoot } from 'react-dom/client'
import type { Root } from 'react-dom/client'
import { I18nextProvider, initReactI18next } from 'react-i18next'
import i18next from 'i18next'
import type { i18n } from 'i18next'
import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { afterEach, beforeAll, describe, expect, it, vi } from 'vitest'
import zhCN from '../locales/zh-CN.json'
import type { Provider, ProviderCreate, ProviderUpdate } from '../types/api'
import { ProviderForm } from '../features/providers/ProviderForm'
import { ProvidersPage } from '../features/providers/ProvidersPage'

const apiMocks = vi.hoisted(() => ({
  createProvider: vi.fn(),
  deleteProvider: vi.fn(),
  getProviderDailyUsage: vi.fn(),
  getProviders: vi.fn(),
  testProvider: vi.fn(),
  updateProvider: vi.fn(),
}))

vi.mock('../features/providers/api', () => apiMocks)
vi.mock('../features/providers/SamplerCard', () => ({ SamplerCard: () => null }))

let translation: i18n
const mounted: { container: HTMLDivElement; root: Root }[] = []

function makeProvider(id: number, name: string, overrides: Partial<Provider> = {}): Provider {
  return {
    id,
    provider_name: name,
    api_base_url: 'https://example.com/v1',
    api_key: 'configured****',
    model_name: 'vision-model',
    timeout_seconds: 60,
    retry_count: 3,
    extra_config_json: null,
    enabled: true,
    supports_vision: true,
    supports_qa: true,
    supports_tool_calling: true,
    is_default_vision: false,
    is_default_qa: false,
    availability_status: 'unknown',
    availability_message: 'never tested',
    last_test_status: null,
    last_test_message: null,
    last_test_at: null,
    created_at: '2026-11-27T00:00:00Z',
    updated_at: '2026-11-27T00:00:00Z',
    ...overrides,
  }
}

async function flush(): Promise<void> {
  await act(async () => {
    await new Promise((resolve) => setTimeout(resolve, 0))
  })
}

async function mount(element: ReactNode): Promise<HTMLDivElement> {
  const container = document.createElement('div')
  document.body.appendChild(container)
  const root = createRoot(container)
  mounted.push({ container, root })
  await act(async () => {
    root.render(element)
  })
  return container
}

async function unmount(container: HTMLDivElement): Promise<void> {
  const index = mounted.findIndex((item) => item.container === container)
  if (index === -1) return
  const [item] = mounted.splice(index, 1)
  await act(async () => {
    item.root.unmount()
  })
  item.container.remove()
}

function withTranslation(element: ReactNode): ReactNode {
  return <I18nextProvider i18n={translation}>{element}</I18nextProvider>
}

function defaultVisionInput(container: HTMLElement): HTMLInputElement {
  const input = container.querySelector<HTMLInputElement>('input[name="is_default_vision"]')
  if (!input) throw new Error('default vision checkbox not found')
  return input
}

async function openEditor(container: HTMLDivElement, providerName: string): Promise<void> {
  const row = Array.from(container.querySelectorAll('tbody tr')).find((item) =>
    item.textContent?.includes(providerName),
  )
  const edit = Array.from(row?.querySelectorAll('button') ?? []).find(
    (button) => button.textContent === '编辑',
  )
  if (!edit) throw new Error(`edit button not found for ${providerName}`)
  await act(async () => {
    edit.click()
  })
}

async function submitForm(container: HTMLElement): Promise<void> {
  const form = container.querySelector('form.dialog-form')
  if (!form) throw new Error('provider form not found')
  await act(async () => {
    form.dispatchEvent(new Event('submit', { bubbles: true, cancelable: true }))
  })
}

beforeAll(async () => {
  translation = i18next.createInstance()
  await translation.use(initReactI18next).init({
    resources: { 'zh-CN': { translation: zhCN } },
    lng: 'zh-CN',
    interpolation: { escapeValue: false },
  })
})

afterEach(async () => {
  for (const item of [...mounted]) {
    await unmount(item.container)
  }
  vi.clearAllMocks()
})

describe('provider default flags', () => {
  it('reflects stored defaults and includes both flags in the update payload', async () => {
    const onSubmit = vi.fn<(payload: ProviderCreate | ProviderUpdate) => void>()
    const provider = makeProvider(1, 'Visual A', { is_default_vision: true })
    const container = await mount(
      withTranslation(
        <ProviderForm initialValue={provider} onCancel={vi.fn()} onSubmit={onSubmit} />,
      ),
    )

    const vision = defaultVisionInput(container)
    const qa = container.querySelector<HTMLInputElement>('input[name="is_default_qa"]')
    expect(vision.checked).toBe(true)
    expect(qa?.checked).toBe(false)

    await act(async () => {
      qa?.click()
    })
    await submitForm(container)

    expect(onSubmit).toHaveBeenCalledWith(
      expect.objectContaining({ is_default_vision: true, is_default_qa: true }),
    )
  })

  it('persists a new default across remount and shows the sibling reset', async () => {
    let providers = [
      makeProvider(1, 'Visual A', { is_default_vision: true }),
      makeProvider(2, 'Visual B'),
    ]
    apiMocks.getProviderDailyUsage.mockResolvedValue([])
    apiMocks.getProviders.mockImplementation(async () => ({
      list: providers.map((provider) => ({ ...provider })),
      pagination: { page: 1, page_size: 50, total: providers.length },
    }))
    apiMocks.updateProvider.mockImplementation(async (id: number, payload: ProviderUpdate) => {
      const current = providers.find((provider) => provider.id === id)
      if (!current) throw new Error('provider not found')
      const updated = { ...current, ...payload }
      providers = providers.map((provider) => {
        if (provider.id === id) return updated
        return {
          ...provider,
          is_default_vision: payload.is_default_vision ? false : provider.is_default_vision,
          is_default_qa: payload.is_default_qa ? false : provider.is_default_qa,
        }
      })
      return { ...updated }
    })

    const renderPage = () =>
      withTranslation(
        <QueryClientProvider client={new QueryClient({ defaultOptions: { queries: { retry: false } } })}>
          <ProvidersPage />
        </QueryClientProvider>,
      )

    let container = await mount(renderPage())
    await flush()
    await flush()
    expect(container.querySelectorAll('tbody tr')).toHaveLength(2)

    await openEditor(container, 'Visual B')
    const checkbox = defaultVisionInput(container)
    expect(checkbox.checked).toBe(false)
    await act(async () => {
      checkbox.click()
    })
    await submitForm(container)
    await flush()
    await flush()
    expect(apiMocks.updateProvider).toHaveBeenCalledWith(
      2,
      expect.objectContaining({ is_default_vision: true }),
    )

    await unmount(container)
    container = await mount(renderPage())
    await flush()
    await flush()

    await openEditor(container, 'Visual B')
    expect(defaultVisionInput(container).checked).toBe(true)
    await act(async () => {
      const cancel = Array.from(
        container.querySelectorAll<HTMLButtonElement>('.dialog-actions button'),
      ).find((button) => button.textContent === '取消')
      cancel?.click()
    })

    await openEditor(container, 'Visual A')
    expect(defaultVisionInput(container).checked).toBe(false)
  })
})
