import { apiClient, unwrapApi } from '../../lib/axios'
import type { OnboardingStatus, VideoPathValidateResponse } from '../../types/api'
export { getHomeOptions, getHomeProfile, saveHomeProfile } from '../home-profile/api'
export {
  createVideoSource as createOnboardingVideoSource,
  testVideoSource,
} from '../video-sources/api'

export async function getOnboardingStatus(): Promise<OnboardingStatus> {
  const response = await apiClient.get('/onboarding/status')
  return unwrapApi<OnboardingStatus>(response)
}

export async function validateVideoPath(path: string): Promise<VideoPathValidateResponse> {
  const response = await apiClient.post('/video-sources/validate-path', { path })
  return unwrapApi<VideoPathValidateResponse>(response)
}
