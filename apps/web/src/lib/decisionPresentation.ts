import type { DecisionView } from './api/investigations'
import type { SearchSource } from './questionSources'

export type OpenEvidence = (evidenceRef: string, citationNumber?: number, searchSource?: SearchSource) => void
type Translate = (zh: string, en: string) => string

/** Older partial Decisions can have a cited finding and no separately written summary. */
export function decisionLead(decision: DecisionView) {
  if (decision.report_summary) return decision.report_summary
  if (decision.stop_reason !== 'partial_evidence' && decision.stop_reason !== 'partial') return null
  const paragraph = (decision.report_paragraphs ?? []).find(item => item.evidence_refs.length && item.text.trim())
  if (paragraph) return paragraph
  const fact = decision.conclusions.find(item => item.type === 'fact' && item.evidence_refs.length && item.statement.trim())
  return fact ? { text: fact.statement, evidence_refs: fact.evidence_refs } : null
}

/** Number a single immutable report in reading order across its product surfaces. */
export function decisionEvidenceRefs(decision: DecisionView): string[] {
  return [...new Set([
    ...(decisionLead(decision)?.evidence_refs ?? []),
    ...(decision.report_paragraphs ?? []).flatMap(paragraph => paragraph.evidence_refs),
    ...decision.conclusions.flatMap(conclusion => conclusion.evidence_refs),
    ...decision.citations.map(citation => citation.evidence_ref),
  ])]
}

export type DecisionOutcome = 'answered' | 'guidance' | 'partial' | 'missing' | 'unverified' | 'needs_target'

/** Timing and task lifecycle do not determine the coverage of a saved answer. */
export function decisionOutcome(decision: DecisionView): DecisionOutcome {
  switch (decision.stop_reason) {
    case 'methodology_guidance': return 'guidance'
    case 'no_bound_investigation_target': return 'needs_target'
    case 'evidence_validation_failed': return 'unverified'
    case 'insufficient_evidence':
    case 'evidence_insufficient': return 'missing'
    case 'partial':
    case 'partial_evidence': {
      const hasSupportedFinding = decision.conclusions.some(item => item.statement.trim() && item.evidence_refs.length)
        || [decision.report_summary, ...(decision.report_paragraphs ?? [])].some(item => item?.text.trim() && item.evidence_refs.length)
      return hasSupportedFinding ? 'partial' : 'missing'
    }
    default: return 'answered'
  }
}

export function decisionOutcomeLabel(outcome: DecisionOutcome, text: Translate): string {
  switch (outcome) {
    case 'guidance': return text('通用说明', 'General guidance')
    case 'partial': return text('已形成部分结论', 'Partial findings')
    case 'missing': return text('证据不足', 'Evidence needed')
    case 'unverified': return text('引用待核验', 'Verification needed')
    case 'needs_target': return text('请明确调查对象', 'Specify a target')
    case 'answered': return text('结论已形成', 'Decision ready')
  }
}
