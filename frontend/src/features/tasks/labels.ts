import type { TFunction } from 'i18next'

export function taskTypeLabel(value: string, t: TFunction): string {
  if (value === '') {
    return t('tasks.status_all')
  }
  if (value === 'session_build') {
    return t('tasks.task_session_build')
  }
  if (value === 'session_analysis') {
    return t('tasks.task_session_analysis')
  }
  if (value === 'daily_summary_generation') {
    return t('tasks.task_daily_summary_generation')
  }
  return t('tasks.task_other')
}
