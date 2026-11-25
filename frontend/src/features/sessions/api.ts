import { apiClient, unwrapApi } from '../../lib/axios'
import type { PaginatedData, SessionPlayback, VideoSession } from '../../types/api'

export type SessionQuery = {
  page: number
  pageSize: number
  sourceId: string
  analysisStatus: string
  startTime?: string
  endTime?: string
}

export async function getSessions(query: SessionQuery): Promise<PaginatedData<VideoSession>> {
  const response = await apiClient.get('/sessions', {
    params: {
      page: query.page,
      page_size: query.pageSize,
      source_id: query.sourceId.trim() || undefined,
      analysis_status: query.analysisStatus.trim() || undefined,
      start_time: query.startTime?.trim() || undefined,
      end_time: query.endTime?.trim() || undefined,
    },
  })
  return unwrapApi<PaginatedData<VideoSession>>(response)
}

export async function getSessionPlayback(sessionId: number): Promise<SessionPlayback> {
  const response = await apiClient.get(`/media/sessions/${sessionId}/playback`)
  const playback = unwrapApi<SessionPlayback>(response)
  return {
    ...playback,
    playback_url: toApiMediaUrl(playback.playback_url),
    hls_url: toApiMediaUrl(playback.hls_url) ?? '',
    files: playback.files.map((file) => ({ ...file, stream_url: toApiMediaUrl(file.stream_url) })),
  }
}

function toApiMediaUrl(url: string | null): string | null {
  if (!url) {
    return null
  }
  return url.startsWith('/api/v1/') ? url : `/api/v1${url}`
}
