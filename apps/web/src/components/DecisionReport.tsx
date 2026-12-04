import { archivedChatNote, conversationalText, hasSubstantiveReport, readerObjectText, savedReply } from '../lib/conversationPresentation'
import { readerAnswerFields } from '../lib/decisionFields'
import { decisionEvidenceRefs, decisionLead, decisionOutcome, decisionOutcomeLabel, type OpenEvidence } from '../lib/decisionPresentation'
import { decisionSearchReceipt, previousSearchSources } from '../lib/questionSources'
import { SearchSources } from './questions/SearchSources'
import { EvidenceCitation } from './questions/EvidenceCitation'
import type { DecisionView } from '../lib/api'
import { useI18n } from '../lib/i18n'

type Props = { decision: DecisionView; onEvidence: OpenEvidence; dialogue?: boolean; question?: string; caseReport?: boolean; isFollowUp?: boolean }
export function DecisionReport({ decision, onEvidence, dialogue = false, question = '', caseReport = false, isFollowUp = false }: Props) {
  const { text, language } = useI18n()
  const refs = decisionEvidenceRefs(decision)
  const outcome = decisionOutcome(decision)
  const search = decisionSearchReceipt(decision)
  const display = (value: string) => dialogue ? readerObjectText(value, language) : value
  const archive = dialogue ? archivedChatNote(decision, question, isFollowUp, language) : null
  const conversation = dialogue && !caseReport ? conversationalText(decision, language, question) : null
  if (conversation && !archive) {
    const previous = previousSearchSources(decision)
    const previousByUrl = new Map(previous?.sources.map(item => [item.url, item]))
    const linked = (value: string) => value.split(/(https:\/\/[^\s]+)/g).map((part, index) => {
      const item = previousByUrl.get(part) ?? previousByUrl.get(`${part}/`)
      return item ? <a key={index} href={item.url} title={item.title} target="_blank" rel="noopener noreferrer">{new URL(item.url).hostname}</a> : part
    })
    return <div className="decision-report qa-conversation-copy" data-outcome={outcome}>
      {conversation.map((paragraph, index) => <p key={index}>{previous ? linked(display(paragraph)) : display(paragraph)}</p>)}
      {search && <SearchSources receipt={search} onEvidence={onEvidence} />}
      {previous && !conversation.some(value => previous.sources.some(item => value.includes(item.url))) && <SearchSources receipt={previous} previous onEvidence={onEvidence} />}
    </div>
  }

  const gap = outcome === 'missing' || outcome === 'unverified' || outcome === 'needs_target'
  const searchSources = new Map(search?.sources.map(item => [item.evidence_ref, item]))
  const sourceRefs = new Map(decision.citations.map(item => [item.evidence_ref, item.source_ref]))
  const citations = (items: string[], inline = false) => {
    if (!items.length) return null
    const Tag = inline ? 'span' : 'div'
    return <Tag className={inline ? 'decision-report-citations qa-inline-citations' : 'decision-report-citations'}>{[...new Set(items)].map(ref => <EvidenceCitation key={ref} evidenceRef={ref} index={refs.indexOf(ref)} sourceRef={sourceRefs.get(ref)} searchSource={searchSources.get(ref)} onOpen={onEvidence} inline />)}</Tag>
  }
  if (archive) return <div className="decision-report qa-conversation-copy" data-outcome="needs_target">
    <p>{archive.message}</p>
    {(archive.excerpts.length > 0 || refs.length > 0 || search) && <details className="decision-report-sources"><summary>{archive.excerpts.length ? text('查看历史词典摘录', 'View the archived dictionary excerpt') : text('查看当时留存的材料', 'View retained material')}</summary>
      {archive.excerpts.map(value => <p key={value}>{display(value)}</p>)}{citations(refs)}{search && <SearchSources receipt={search} onEvidence={onEvidence} />}
    </details>}
  </div>
  const prose = (value: string, evidence: string[], lead = false) => {
    const body = display(value)
    if (!dialogue) return <><p>{body}</p>{!gap && citations(evidence)}</>
    const first = lead ? body.match(/^[^\n]*?(?:[。！？]|[.!?](?=\s|$)|(?=\n|$))/u)?.[0] : ''
    return <p>{first ? <><strong className="qa-answer-first-sentence">{first}</strong>{body.slice(first.length)}</> : body}{!gap && citations(evidence, true)}</p>
  }
  const summary = decisionLead(decision)
  const paragraphs = dialogue ? (decision.report_paragraphs ?? []).filter(p =>
    p.text !== summary?.text || p.evidence_refs.some(ref => !summary.evidence_refs.includes(ref)),
  ) : []
  const narrative = [...(summary ? [summary] : []), ...paragraphs]
  const textAlreadyShown = new Set(narrative.map(item => item.text.trim()))
  const conclusions = decision.conclusions.filter(item => !dialogue || (!narrative.length && !textAlreadyShown.has(item.statement.trim())))
  for (const item of conclusions) textAlreadyShown.add(item.statement.trim())
  const fallback = dialogue && !narrative.length ? savedReply(decision).filter(value => !textAlreadyShown.has(value)) : []
  for (const item of fallback) textAlreadyShown.add(item)
  const fields = readerAnswerFields(decision.answer, text)
  const inlineRefs = new Set([...narrative.flatMap(item => item.evidence_refs), ...conclusions.flatMap(item => item.evidence_refs)])
  const boundaries = [
    { label: text('来源分歧', 'Source disagreements'), items: decision.conflicts, tone: 'conflict' },
    { label: text('待核实', 'Open questions'), items: decision.unknowns, tone: 'unknown' },
    { label: text('判断前提', 'Assumptions'), items: decision.assumptions, tone: 'assumption' },
  ].map(section => ({...section, items:[...new Set(section.items.map(item => item.trim()))].filter(item => item && !/^[a-z][a-z\d]*(_[a-z\d]+)+$/.test(item) && (!dialogue || !textAlreadyShown.has(item)))})).filter(section=>section.items.length)
  const substantive = hasSubstantiveReport(decision, caseReport)
  const reportLink = substantive && (!dialogue || !gap)
  const hasProse = Boolean(narrative.length || fallback.length || conclusions.length)
  const emptyReply = dialogue && !hasProse && !fields.length && !boundaries.length && !refs.length && !search
  const fieldValues = <dl className="decision-answer-fields">{fields.map(item => <div key={item.key}><dt>{item.label}</dt><dd>{display(item.values.join(' · '))}</dd></div>)}</dl>

  return <div className="decision-report" data-outcome={outcome}>
    {dialogue && outcome !== 'answered' && <p className="decision-outcome">{decisionOutcomeLabel(outcome, text)}</p>}
    {summary && <section className="decision-report-narrative" aria-label={text('摘要', 'Summary')}>{prose(summary.text, summary.evidence_refs, true)}</section>}
    {paragraphs.length > 0 && <section className="decision-report-narrative" aria-label={text('回答正文', 'Answer')}>
      {paragraphs.map((p, i) => <div className="decision-report-paragraph" key={i}>{prose(p.text, p.evidence_refs, !summary && i === 0)}</div>)}
    </section>}
    {fallback.map((value, index) => <div className="decision-report-narrative" key={value}>{prose(value, [], index === 0)}</div>)}
    {conclusions.length > 0 && <div className="decision-report-conclusions">{conclusions.map((item,index) => <article key={index}>
      <small>{conclusionLabel(item.type, text)}</small>{prose(item.statement, item.evidence_refs, !narrative.length && !fallback.length && index === 0)}
    </article>)}</div>}
    {fields.length > 0 && (dialogue && hasProse ? <details className="decision-report-facts"><summary>{text('关键字段', 'Key fields')}</summary>{fieldValues}</details> : fieldValues)}
    {emptyReply && <p className="qa-muted">{text('本回合没有留存可展示的答复正文。', 'No displayable reply text was retained for this turn.')}</p>}
    {boundaries.map(section => <section className={`decision-report-boundary boundary-${section.tone}`} key={section.tone}>
      <h3>{section.label}</h3><ul>{section.items.map((item, i)=><li key={i}>{display(item)}</li>)}</ul>
    </section>)}
    {dialogue && !gap && citations(refs.filter(ref => !inlineRefs.has(ref)))}
    {dialogue && search && (!gap || !refs.length) && <SearchSources receipt={search} onEvidence={onEvidence} />}
    {refs.length > 0 && (!dialogue || gap) && <details className="decision-report-sources"><summary>{text(`已核对的来源 · ${refs.length}`, `Sources checked · ${refs.length}`)}</summary>{citations(refs)}</details>}
    {reportLink && <div className="decision-report-footer"><a href={`/api/v1/decisions/${encodeURIComponent(decision.decision_id)}/report.html`} target="_blank" rel="noopener noreferrer">{text('打开完整报告', 'Open full report')}</a></div>}
    {!dialogue && substantive && <details className="decision-report-coordinate"><summary>{text('研判坐标', 'Decision coordinates')}</summary><dl>
      <dt>ID</dt><dd>{decision.decision_id}</dd><dt>REV</dt><dd>{decision.case_revision}</dd>
      <dt>STOP</dt><dd>{decision.stop_reason}</dd><dt>TIME</dt><dd>{new Date(decision.created_at).toLocaleString(language === 'zh' ? 'zh-CN' : 'en-US')}</dd>
    </dl></details>}
  </div>
}
function conclusionLabel(kind: string, text: (zh: string, en: string) => string) {
  const labels: Record<string, [string, string]> = { fact: ['事实', 'Fact'], inference: ['推断', 'Inference'], recommendation: ['建议', 'Recommendation'] }
  return labels[kind] ? text(...labels[kind]) : text('结论', 'Finding')
}
