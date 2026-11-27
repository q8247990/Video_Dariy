import { apiClient, unwrapApi } from '../../lib/axios'
import type { PaginatedData, TaskRunItem } from '../../types/api'

export type TaskRunQuery = {
  page: number
  pageSize: number
  taskType: string
  status: string
}

export async function getTaskRuns(query: TaskRunQuery): Promise<PaginatedData<TaskRunItem>> {
  const response = await apiClient.get('/tasks/runs', {
    params: {
      page: query.page,
      page_size: query.pageSize,
      task_type: query.taskType.trim() || undefined,
      status: query.status.trim() || undefined,
    },
  })
  return unwrapApi<PaginatedData<TaskRunItem>>(response)
}

export async function deleteTaskRun(id: number): Promise<Record<string, never>> {
  const response = await apiClient.delete(`/tasks/runs/${id}`)
  return unwrapApi<Record<string, never>>(response)
}

export async function stopTaskRun(id: number): Promise<{ task_run_id: number; status: string }> {
  const response = await apiClient.post(`/tasks/runs/${id}/stop`)
  return unwrapApi<{ task_run_id: number; status: string }>(response)
}

export async function retryTaskRun(id: number): Promise<{ task_id: string }> {
  const response = await apiClient.post(`/tasks/runs/${id}/retry`)
  return unwrapApi<{ task_id: string }>(response)
}
