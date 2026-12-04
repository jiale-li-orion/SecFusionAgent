import { productFetch } from './request'
import type { ObservatoryWindow } from '../observatoryPresentation'

export type SystemDependency = {
  component: string
  status: string
  latency_ms: number | null
  detail_code: string | null
}

export type SystemBacklog = {
  pending_count: number
  oldest_pending_at: string | null
}

export type SystemWorkerProbe = {
  status: 'healthy' | 'degraded' | 'unavailable'
  scope: string
  checked_at: string
  completed_at: string
  failure_code: string | null
  workers: Array<{ name: string; availability: string; ping_responded: boolean; queue_response_received: boolean; queue_names: string[]; checked_at: string; failure_code: string | null }>
  queues: Array<{ queue_name: string; availability: 'available' | 'unobserved' | 'unknown'; consumer_names: string[]; checked_at: string; failure_code: string | null }>
}

export type SystemOverview = {
  generated_at: string
  overall: string
  dependencies: SystemDependency[]
  outbox: SystemBacklog
  task_event_delivery: SystemBacklog
  task_event_stream_pending: number | null
  runtime_policy_status: string
  model_provider_status: string
  worker_probe?: SystemWorkerProbe | null
  measurement_boundaries: Record<string, string>
}

export async function getSystemOverview(): Promise<SystemOverview> {
  const response = await fetch('/api/v1/observatory/system')
  if (!response.ok) throw new Error(`System overview read failed (${response.status})`)
  return response.json() as Promise<SystemOverview>
}

export type ModelPurposeUsage = {
  purpose: string
  attempts: number
  retries: number
  metered_attempts: number
  cache_metered_attempts: number
  input_tokens: number | null
  output_tokens: number | null
  cached_input_tokens: number | null
  p95_latency_ms: number | null
  latency_samples: number
  cost_receipts: number
}

export type ObservatoryActivity = {
  window: ObservatoryWindow
  starts_at: string
  ends_at: string
  public_evidence_artifacts: number
  outbox_deliveries: number
  task_event_deliveries: number
  public_acquisitions_by_status: Record<string, number>
  account: {
    delivered_answers: number
    runs_by_status: Record<string, number>
    budget_stops: number
    deadline_stops: number
    capability_calls: number
    model_by_purpose: ModelPurposeUsage[]
  } | null
}

export async function getObservatoryActivity(window: ObservatoryWindow, signal?: AbortSignal): Promise<ObservatoryActivity> {
  const response = await productFetch(`/api/v1/observatory/activity?window=${window}`, { signal, cache: 'no-store' })
  if (!response.ok) throw new Error(`Activity read failed (${response.status})`)
  return response.json() as Promise<ObservatoryActivity>
}
