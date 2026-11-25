import { apiClient, unwrapApi } from '../../lib/axios'
import type { ChatAskResponse, ChatHistoryItem, PaginatedData } from '../../types/api'

const ASK_TIMEOUT_MS = 120_000

export async function askQuestion(question: string): Promise<ChatAskResponse> {
  const response = await apiClient.post('/chat/ask', { question }, { timeout: ASK_TIMEOUT_MS })
  return unwrapApi<ChatAskResponse>(response)
}

export async function getChatHistory(
  page = 1,
  pageSize = 20,
): Promise<PaginatedData<ChatHistoryItem>> {
  const response = await apiClient.get('/chat/history', {
    params: { page, page_size: pageSize },
  })
  return unwrapApi<PaginatedData<ChatHistoryItem>>(response)
}
