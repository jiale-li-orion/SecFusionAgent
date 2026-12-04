import type { SearchReceipt, SearchSource } from '../../lib/questionSources'
import type { OpenEvidence } from '../../lib/decisionPresentation'
import { useI18n } from '../../lib/i18n'

export function SearchSources({ receipt, previous = false, onEvidence }: { receipt: SearchReceipt; previous?: boolean; onEvidence: OpenEvidence }) {
  const { text } = useI18n()
  const status = receipt.phase === 'searching' ? text('正在搜索公开来源…', 'Searching public sources…')
    : receipt.phase === 'unavailable' ? text('本次联网搜索暂不可用。', 'Web search was unavailable for this turn.') : null
  if (!receipt.sources.length) return <p className="qa-search-status" role={status ? 'status' : undefined}>{status ?? text('联网搜索没有返回可展示的来源。', 'Web search returned no displayable sources.')}</p>
  const count = receipt.sources.length
  const label = previous || receipt.origin === 'prior_decision' ? text(`上轮留存的来源 · ${count} 条`, `Previous sources · ${count}`) : receipt.origin === 'citation_archive' ? text(`引用的网页摘要 · ${count} 条`, `Cited web snippets · ${count}`) : text(`搜索摘要 · ${count} 条`, `Search snippets · ${count}`)
  return <>{status && <p className="qa-search-status" role="status">{status}</p>}<details className="qa-search-sources"><summary>{label}</summary>
    <ul>{receipt.sources.map(item => <li key={item.evidence_ref}>
      {previous ? <a href={item.url} target="_blank" rel="noopener noreferrer">{item.title}</a> : <button type="button" onClick={() => onEvidence(item.evidence_ref, undefined, item)}>{item.title}</button>}
      <small>{new URL(item.url).hostname}</small>
    </li>)}</ul>
  </details></>
}

export function SearchSourceDetail({ item }: { item: SearchSource }) {
  const { text } = useI18n()
  return <div className="overlay-body qa-search-detail" data-evidence-ref={item.evidence_ref}>
    <small>{item.fromPrevious ? text('沿用上轮的网页摘要', 'Web snippet retained from the previous answer') : text('该回合留存的搜索摘要', 'Search snippet retained for this turn')}</small><h3>{item.title}</h3>
    {item.snippet && <p>{item.snippet}</p>}
    <a href={item.url} target="_blank" rel="noopener noreferrer">{text('在原站阅读', 'Read at original source')} · {new URL(item.url).hostname}</a>
    {item.date && <time>{item.date}</time>}
  </div>
}
