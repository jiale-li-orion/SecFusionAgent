import type { DecisionView } from './api/investigations'

export type SearchSource = {
  evidence_ref: string
  source_ref: string
  title: string
  url: string
  snippet: string
  date?: string | null
  fromPrevious?: boolean
}
export type SearchReceipt = {
  phase: 'searching' | 'completed' | 'unavailable'
  source_count?: number
  sources: SearchSource[]
  error_code?: string
  origin?: 'current_search' | 'prior_decision' | 'citation_archive'
}

function record(value: unknown): value is Record<string, unknown> {
  return typeof value === 'object' && value !== null && !Array.isArray(value)
}

function source(value: unknown): SearchSource | null {
  if (!record(value) || typeof value.evidence_ref !== 'string' || !value.evidence_ref.startsWith('web-result:') || typeof value.url !== 'string') return null
  let url: URL
  try { url = new URL(value.url) } catch { return null }
  if (url.protocol !== 'https:' || url.username || url.password) return null
  return {
    evidence_ref: value.evidence_ref,
    source_ref: typeof value.source_ref === 'string' ? value.source_ref : url.href,
    title: typeof value.title === 'string' && value.title.trim() ? value.title : url.hostname,
    url: url.href,
    snippet: typeof value.snippet === 'string' ? value.snippet : '',
    date: typeof value.date === 'string' ? value.date : null,
  }
}

export function searchReceipt(value: unknown): SearchReceipt | null {
  if (!record(value) || !['searching', 'completed', 'unavailable'].includes(String(value.phase))) return null
  const sources = new Map<string, SearchSource>()
  for (const entry of Array.isArray(value.sources) ? value.sources : []) {
    const item = source(entry)
    if (item && !sources.has(item.evidence_ref)) sources.set(item.evidence_ref, item)
  }
  return {
    phase: value.phase as SearchReceipt['phase'],
    sources: [...sources.values()],
    source_count: typeof value.source_count === 'number' ? value.source_count : undefined,
    error_code: typeof value.error_code === 'string' ? value.error_code : undefined,
  }
}

/** Keep observed sources when a later search phase starts or returns no additional items. */
export function mergeSearchReceipts(previous: SearchReceipt | null | undefined, next: SearchReceipt): SearchReceipt {
  if (!previous?.sources.length) return next
  const items = new Map(previous.sources.map(item => [item.evidence_ref, item]))
  for (const item of next.sources) items.set(item.evidence_ref, item)
  return { ...next, sources: [...items.values()] }
}

export function previousSearchSources(decision: DecisionView): SearchReceipt | null {
  const previous = decision.answer.conversation_sources
  if (!record(previous) || !Array.isArray(previous.sources) || !previous.sources.length) return null
  return searchReceipt({ phase: 'completed', sources: previous.sources })
}

export function decisionSearchReceipt(decision: DecisionView): SearchReceipt | null {
  const saved = searchReceipt(decision.answer.web_search)
  const sources = new Map(saved?.sources.map(item => [item.evidence_ref, item]))
  for (const citation of decision.citations) {
    if (!citation.evidence_ref.startsWith('web-result:') || sources.has(citation.evidence_ref)) continue
    const item = source({ ...citation.locator, evidence_ref: citation.evidence_ref, source_ref: citation.source_ref })
    if (item) sources.set(item.evidence_ref, item)
  }
  if (!saved && !sources.size) return null
  const analysis = decision.answer.web_analysis
  const previous = record(analysis) && analysis.origin === 'prior_decision'
  const origin = previous ? 'prior_decision' : saved ? 'current_search' : 'citation_archive'
  return { ...saved, phase: saved?.phase ?? 'completed', origin, sources: [...sources.values()].map(item => previous ? { ...item, fromPrevious: true } : item) }
}
