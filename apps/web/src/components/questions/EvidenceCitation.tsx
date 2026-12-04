import { useQuery } from '@tanstack/react-query'
import { getEvidence } from '../../lib/api/intelligence'
import { useI18n } from '../../lib/i18n'
import { evidenceFieldLabel } from '../../lib/intelligencePresentation'
import { readableObjectTitle, sourceIdentity } from '../../lib/source-identity'
import { SourceIdentity } from '../ui/source-identity'
import type { SearchSource } from '../../lib/questionSources'
import type { OpenEvidence } from '../../lib/decisionPresentation'

/** Reads the cited version; never substitutes current object state for source evidence. */
export function EvidenceCitation({ evidenceRef, index, sourceRef, searchSource, onOpen, inline = false }: { evidenceRef: string; index: number; sourceRef?: string | null; searchSource?: SearchSource; onOpen: OpenEvidence; inline?: boolean }) {
  const { text } = useI18n()
  const sourceId = sourceRef?.match(/^source:([^:@]+)/)?.[1]
  const sourceUrl = sourceRef && /^https?:\/\//i.test(sourceRef) ? sourceRef : undefined
  const web = evidenceRef.startsWith('web-result:')
  const retainedPublisher = searchSource ? new URL(searchSource.url).hostname : sourceId || sourceUrl ? sourceIdentity(sourceId, sourceUrl).name : null
  const evidence = useQuery({ queryKey: ['evidence-overlay', evidenceRef], queryFn: () => getEvidence(evidenceRef), enabled: !web && (!inline || !retainedPublisher), staleTime: 60_000, retry: false })
  const item = evidence.data
  const open = () => onOpen(evidenceRef, index + 1, searchSource)
  if (inline) {
    const publisher = retainedPublisher ?? (item ? sourceIdentity(item.source.source_id, item.observation.canonical_url).name : text('来源', 'Source'))
    return <button type="button" className="report-citation" onClick={open} data-evidence-ref={evidenceRef}>
      <span>[{index + 1}]</span> {publisher}
    </button>
  }
  const label = item ? evidenceFieldLabel(item.target.label, text) : ''
  const title = searchSource?.title ?? (item ? readableObjectTitle(item.observation.external_object_id, item.observation.canonical_url, item.source.source_id) : text(`证据 ${index + 1}`, `Evidence ${index + 1}`))
  return <button type="button" className="qa-source-citation" data-evidence-ref={evidenceRef} onClick={open} title={text('查看原始证据', 'Inspect original evidence')}>
    <span className="qa-citation-index">{String(index + 1).padStart(2, '0')}</span>
    <span className="qa-citation-content">
      {item && <SourceIdentity source={item.source.source_id} url={item.observation.canonical_url}/>}
      <strong>{title}</strong>
      <small>{web ? searchSource?.fromPrevious ? text('上轮留存的网页摘要', 'Previously retained web snippet') : text('留存的网页摘要', 'Retained web snippet') : item ? label : evidence.isError ? text('摘要暂不可用，点击重试读取原始证据', 'Preview unavailable. Open to retry the source evidence.') : text('正在读取来源…', 'Loading source…')}</small>
    </span>

  </button>
}
