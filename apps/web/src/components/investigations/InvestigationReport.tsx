import { useEffect, useId, useRef, useState } from 'react'
import { BadgeCheck, CircleAlert } from '../ui/icons'
import { DecisionReport } from '../DecisionReport'
import { evidenceNeedRoleLabel } from '../../lib/investigationPresentation'
import { decisionSearchReceipt } from '../../lib/questionSources'
import { SearchSources } from '../questions/SearchSources'
import { EvidenceCitation } from '../questions/EvidenceCitation'
import type { InvestigationView } from '../../lib/api/investigations'
import { useI18n } from '../../lib/i18n'
import { decisionEvidenceRefs, decisionLead, decisionOutcome, decisionOutcomeLabel } from '../../lib/decisionPresentation'
import './investigation-report.css'

export function InvestigationReport({
  investigation,
  onEvidence,
  onOpenNeeds,
}: {
  investigation: InvestigationView
  onEvidence: (ref: string) => void
  onOpenNeeds: () => void
}) {
  const { text, language } = useI18n()
  const [sourcesOpen, setSourcesOpen] = useState(false)
  const [summaryClipped, setSummaryClipped] = useState(false)
  const [expandedSummary, setExpandedSummary] = useState<string | null>(null)
  const summaryId = useId()
  const summaryRef = useRef<HTMLParagraphElement>(null)
  const decision = investigation.latest_decision
  const first = decision?.conclusions[0]
  const summary = decision ? decisionLead(decision) ?? decision.report_paragraphs?.[0]
    ?? (first?.type === 'fact' && first.evidence_refs.length ? { text: first.statement, evidence_refs: first.evidence_refs } : null) : null
  const summaryText = summary?.text
  const summaryExpanded = Boolean(summaryText && expandedSummary === summaryText)
  useEffect(() => {
    const paragraph = summaryRef.current
    if (!paragraph || summaryExpanded) return
    const measure = () => setSummaryClipped(paragraph.scrollHeight - paragraph.clientHeight > 1)
    const observer = new ResizeObserver(measure)
    observer.observe(paragraph)
    measure()
    return () => observer.disconnect()
  }, [summaryText, summaryExpanded])
  if (!decision) return null

  const needs = investigation.open_evidence_needs ?? []
  const pending = needs[0]
  const historical = Boolean(pending && decision.case_revision < investigation.revision)
  const paragraphs = decision.report_paragraphs ?? []
  const outcome = decisionOutcome(decision)
  const insufficient = outcome === 'missing' || outcome === 'unverified' || outcome === 'needs_target'
  const search = decisionSearchReceipt(decision)
  const searchSources = new Map(search?.sources.map(item => [item.evidence_ref, item]))
  const sourceRefs = new Map(decision.citations.map(item => [item.evidence_ref, item.source_ref]))
  const refs = decisionEvidenceRefs(decision)
  const cveId = investigation.goal.match(/\bCVE-\d{4}-\d{4,}\b/i)?.[0]
  const labels: Record<string, string> = {
    fact: text('已证实的事实', 'Verified fact'),
    inference: text('基于证据的推断', 'Evidence-based inference'),
    recommendation: text('建议', 'Recommendation'),
  }
  const summaryRefs = summary?.evidence_refs ?? []
  const sections = (paragraphs.length
    ? paragraphs.map(item => ({ ...item, label: null }))
    : decision.conclusions.map(item => ({ text: item.statement, evidence_refs: item.evidence_refs, label: labels[item.type] ?? item.type }))
  ).filter(item => item.text !== summary?.text || item.evidence_refs.some(ref => !summary.evidence_refs.includes(ref)))
  const boundaries = [
    { title: text('待核实', 'Open questions'), items: decision.unknowns },
    { title: text('来源之间的分歧', 'Where sources disagree'), items: decision.conflicts },
    { title: text('研判所依据的前提', 'Assumptions'), items: decision.assumptions },
  ].filter(item => item.items.length)

  const citations = (items: string[]) => (
    <div className="report-evidence">
      {[...new Set(items)].map(ref => (
        <EvidenceCitation key={ref} evidenceRef={ref} index={refs.indexOf(ref)} sourceRef={sourceRefs.get(ref)} searchSource={searchSources.get(ref)} onOpen={onEvidence} inline />
      ))}
    </div>
  )

  return (
    <article className="investigation-report" data-outcome={outcome} data-open-need={Boolean(pending)}>
      {pending && <section className="report-open-need" aria-label={text('当前待核验', 'Current verification need')}>
        <div>
          <h2>{text('当前待核验', 'Current verification need')}</h2>
          <button type="button" onClick={onOpenNeeds}>{text(`查看补证要求（${needs.length}）`, `View evidence needs (${needs.length})`)}</button>
        </div>
        {pending.required_source_roles.length > 0 && <strong>{text('所需来源', 'Required sources')} · {pending.required_source_roles.map(role => evidenceNeedRoleLabel(role, pending, investigation.goal, text)).join(' · ')}</strong>}
        <p>{pending.question}</p>
      </section>}
      <header className="report-masthead">
        <h2>{historical ? text('历史报告', 'Historical report') : text('调查报告', 'Investigation report')}{!historical && cveId ? ` · ${cveId}` : ''}</h2>
        {historical ? <span className="report-revision">{text(`调查修订 ${decision.case_revision}`, `Case revision ${decision.case_revision}`)}</span> : <span className="report-status" data-insufficient={insufficient}>
          {insufficient ? <CircleAlert size={16} /> : <BadgeCheck size={16} />}
          {decisionOutcomeLabel(outcome, text)}
        </span>}
      </header>
      <div className="report-body">
        {summary && <section className="report-summary" aria-label={text('结论摘要', 'Decision summary')}>
          <p id={summaryId} ref={summaryRef} className="report-summary-preview" data-expanded={summaryExpanded}>{summaryText}</p>
          {summaryRefs.length > 0 && citations(summaryRefs)}
          {(summaryClipped || summaryExpanded) && <button type="button" className="report-summary-toggle" aria-controls={summaryId} aria-expanded={summaryExpanded}
            onClick={() => setExpandedSummary(summaryExpanded ? null : summary.text)}>
            {summaryExpanded ? text('收起摘要', 'Collapse summary') : text('阅读完整摘要', 'Read full summary')}
          </button>}
        </section>}
        {insufficient && refs.length > 0 && summaryRefs.length === 0 && <section className="report-limits">
          <h3>{text('已核对的材料', 'Sources checked')}</h3>
          {citations(refs.slice(0, 3))}
        </section>}
        {sections.map((paragraph, index) => (
          <section className="report-paragraph" key={index}>
            {paragraph.label && <small className="report-finding-label">{paragraph.label}</small>}
            <p>{paragraph.text}</p>
            {paragraph.evidence_refs.length > 0 && citations(paragraph.evidence_refs)}
          </section>
        ))}
        {!summary && !sections.length && !boundaries.length && <p className="report-empty">
          {text('请展开下方的决策字段查看留存结果。', 'Open the decision fields to inspect the retained outcome.')}
        </p>}
        {boundaries.map(boundary => (
          <section className="report-boundary" key={boundary.title}>
            <h3>{boundary.title}</h3>
            {boundary.items.map((value, index) => <p key={index}>{value}</p>)}
          </section>
        ))}
      </div>
      {search && <SearchSources receipt={search} onEvidence={onEvidence} />}
      {refs.length > 0 && <details className="report-sources" onToggle={event => setSourcesOpen(event.currentTarget.open)}>
        <summary>{text('引用来源', 'Sources')} <span>{refs.length}</span></summary>
        {sourcesOpen && <div>{refs.map((ref, index) => <EvidenceCitation key={ref} evidenceRef={ref} index={index} searchSource={searchSources.get(ref)} onOpen={onEvidence} />)}</div>}
      </details>}
      <details className="report-audit">
        <summary>{text('决策字段与审计信息', 'Decision fields & audit details')} <span>REV {decision.case_revision}</span></summary>
        <p className="report-audit-date">{new Date(decision.created_at).toLocaleString(language === 'zh' ? 'zh-CN' : 'en-US')}</p>
        <DecisionReport decision={decision} onEvidence={onEvidence} />
      </details>
    </article>
  )
}
