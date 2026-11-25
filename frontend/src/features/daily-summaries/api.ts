import { apiClient, unwrapApi } from '../../lib/axios'
import type { DailySummary, PaginatedData } from '../../types/api'

export async function getDailySummaries(
  page = 1,
  pageSize = 20,
): Promise<PaginatedData<DailySummary>> {
  const response = await apiClient.get('/daily-summaries', {
    params: { page, page_size: pageSize },
  })
  return unwrapApi<PaginatedData<DailySummary>>(response)
}

export async function getDailySummary(dateStr: string): Promise<DailySummary> {
  const response = await apiClient.get(`/daily-summaries/${dateStr}`)
  return unwrapApi<DailySummary>(response)
}

export async function triggerDailySummary(dateStr?: string): Promise<{ task_id: string }> {
  const response = await apiClient.post('/tasks/summarize', undefined, {
    params: { target_date: dateStr || undefined },
  })
  return unwrapApi<{ task_id: string }>(response)
}

export async function triggerAllDailySummaries(): Promise<{
  earliest_date: string
  latest_date: string
  target_dates: string[]
  queued_count: number
  skipped_count: number
  task_ids: string[]
  skipped_dates: string[]
}> {
  const response = await apiClient.post('/daily-summaries/generate-all')
  return unwrapApi<{
    earliest_date: string
    latest_date: string
    target_dates: string[]
    queued_count: number
    skipped_count: number
    task_ids: string[]
    skipped_dates: string[]
  }>(response)
}
