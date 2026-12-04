import { retainedDocumentTitle } from '../../lib/retainedTitle'
import type { SearchSource } from '../../lib/questionSources'
import { SearchSourceDetail } from '../questions/SearchSources'
import { useRef } from 'react'
import * as Dialog from '@radix-ui/react-dialog'
import { useQuery } from '@tanstack/react-query'
import { motion, useReducedMotion } from 'motion/react'
import { BrainCircuit, Link2, Orbit, X } from '../ui/icons'
import { useNavigate } from 'react-router-dom'
import { evidenceBoundObjectIds, EvidenceReadError, getEvidence, type EvidenceDetail } from '../../lib/api'
import { evidenceFieldLabel, evidenceValueLabel, formatValue } from '../../lib/intelligencePresentation'
import { useI18n } from '../../lib/i18n'
import { Button } from '../ui/button'
import { SourceIdentity } from '../ui/source-identity'
import { useUiThemeClass } from '../ui/theme'

export function EvidenceOverlay({ evidenceRef, citationNumber, searchSource, onClose }: { evidenceRef: string; citationNumber?: number; searchSource?: SearchSource; onClose: () => void }) {
  const { text } = useI18n()
  const themeClass = useUiThemeClass()
  const previousFocus = useRef<HTMLElement | null>(null)
  const reduceMotion = Boolean(useReducedMotion())
  const web = evidenceRef.startsWith('web-result:')
  const search = searchSource?.evidence_ref === evidenceRef ? searchSource : null
  const query = useQuery({
    enabled: !web,
    queryKey: ['evidence-overlay', evidenceRef],
    queryFn: () => getEvidence(evidenceRef),
    retry: (failures, error) => failures < 1 && (!(error instanceof EvidenceReadError) || error.status >= 500),
  })
  const item = query.data
  const unavailable = query.error instanceof EvidenceReadError && [403, 404, 410].includes(query.error.status)
  return <Dialog.Root open onOpenChange={open => { if (!open) onClose() }}><Dialog.Portal>
    <Dialog.Overlay className={`evidence-dialog-overlay ${themeClass}`}/>
    <Dialog.Content asChild onOpenAutoFocus={() => {
      previousFocus.current = document.activeElement instanceof HTMLElement ? document.activeElement : null
    }} onCloseAutoFocus={event => {
      event.preventDefault()
      const target = previousFocus.current?.isConnected ? previousFocus.current : document.getElementById('product-main')
      target?.focus({ preventScroll: true })
    }}><motion.aside
      className={`investigation-evidence-lens ${themeClass}`}
      initial={reduceMotion ? false : { opacity: 0, x: 12 }}
      animate={{ opacity: 1, x: 0 }}
      exit={reduceMotion ? undefined : { opacity: 0, x: 12 }}
      transition={{ duration: reduceMotion ? 0 : .22, ease: [0, 0, .2, 1] }}
    >
      <Dialog.Title className="sr-only">{text('证据查看', 'Evidence inspector')}</Dialog.Title>
      <Dialog.Description className="sr-only">{text('核对原始来源、证据内容及其定位。', 'Inspect the original source, evidence and locator.')}</Dialog.Description>
      <div className="overlay-head">
        <div><small>{citationNumber ? `[${citationNumber}] ` : ''}{web ? text('联网搜索摘要', 'Web search snippet') : text('来源证据', 'Source evidence')}</small>{search ? <strong>{new URL(search.url).hostname}</strong> : item ? <SourceIdentity source={item.source.source_id} url={item.observation.canonical_url}/> : query.isLoading && <strong>{text('读取中…', 'Loading…')}</strong>}</div>
        <Dialog.Close asChild><Button variant="ghost" size="icon" aria-label={text('关闭证据', 'Close evidence')}><X/></Button></Dialog.Close>
      </div>
      {web ? search ? <SearchSourceDetail item={search} /> : <p className="inspector-empty">{text('请从这条回答的搜索摘要打开对应来源。', 'Open this source from the saved answer.')}</p> : item ? <EvidenceTrace item={item} /> : <div className="inspector-empty"><Orbit size={30} />{query.isError ? <><strong>{unavailable ? text('此引用版本暂不可查看', 'Cited version unavailable') : text('来源暂时无法读取', 'Source temporarily unreachable')}</strong><p>{unavailable ? text('当前可公开查阅的材料中没有这个版本。', 'This version is unavailable in the publicly accessible material.') : text('可以重新读取来源。', 'Retry to load the source.')}</p><button className="evidence-read-retry" onClick={() => void query.refetch()}>{text('重新读取', 'Retry')}</button></> : text('正在读取原始证据…', 'Reading original evidence…')}</div>}
    </motion.aside></Dialog.Content>
  </Dialog.Portal></Dialog.Root>
}

function EvidenceTrace({ item }: { item: EvidenceDetail }) {
  const { text, language } = useI18n()
  const navigate = useNavigate()
  const locator = Object.entries(item.locator).map(([key, value]) => key + '=' + String(value)).join(' · ') || 'root'
  const title = item.target.target_kind === 'document_chunk'
    ? retainedDocumentTitle(item.target.label, item.source.source_id, item.document_passages?.[0]?.text)
    : evidenceFieldLabel(item.target.label, text, item.source.source_id)
  const objectIds = evidenceBoundObjectIds(item)
  return <div className="overlay-body" data-evidence-ref={item.evidence_ref}>
    <div className="trace-hero">
      <div>
        <small>{item.document_passages?.length ? text('引用文档', 'Cited document') : text('证据指向', 'Evidence target')}</small>
        <strong>{title}</strong>
      </div>
    </div>
    {item.target.target_kind === 'claim' && item.target.detail.value !== undefined &&
      <div className="trace-statement">
        <small>{text('来源支持的断言', 'SOURCE-BOUND CLAIM')}</small>
        <p>{item.target.label === 'known_exploited' && typeof item.target.detail.value === 'boolean' ? item.target.detail.value ? text('该漏洞已有已知利用记录。', 'This vulnerability has a known exploitation record.') : text('该来源未将此漏洞标记为已知被利用。', 'This source does not mark this vulnerability as known to be exploited.') : item.target.label !== 'github_merged' && typeof item.target.detail.value === 'boolean' ? item.target.detail.value ? text('是', 'Yes') : text('否', 'No') : evidenceValueLabel(item.target.label, item.target.detail.value, text)}</p>
      </div>}
    {item.document_passages?.length > 0 &&
      <section className="evidence-document-passages">
        <header>
          <small>{text('原文节选', 'Source passages')}</small>
        </header>
        {item.document_passages.map((passage, index) =>
          <article key={passage.chunk_ref} title={passage.chunk_ref}>
            <span>{String(index + 1).padStart(2, '0')} / {passage.section ?? text('正文', 'BODY')}</span>
            <p>{passage.text}</p>
          </article>)}
      </section>}
    {item.observation.canonical_url && <Button asChild variant="outline" className="investigation-evidence-source"><a href={item.observation.canonical_url} target="_blank" rel="noreferrer"><Link2 size={15}/>{text('阅读原始来源', 'Read original source')}</a></Button>}
    {objectIds.length > 0 && <div className="evidence-object-links">
      <small>{text('相关档案', 'Related records')}</small>
      <div>{objectIds.map((objectId, index) =>
        <button key={objectId} onClick={() => navigate(`/intelligence?object=${encodeURIComponent(objectId)}&from=case`)}>
          <BrainCircuit size={11} />
          {index === 0 ? text('打开主体档案', 'OPEN SUBJECT DOSSIER') : text('打开关系对象', 'OPEN RELATED OBJECT')}
          <span className="mono" title={objectId}>{index === 0 ? compactEvidenceObjectRef(item.observation.external_object_id) : compactEvidenceObjectRef(objectId)}</span>
        </button>)}</div>
    </div>}
    <details className="evidence-technical-details">
      <summary>{text('溯源详情', 'Provenance details')}</summary>
      <TraceRow label={text('来源版本', 'Source version')} value={item.observation.external_revision ?? text('按内容哈希归档', 'Content-addressed version')} />
      <TraceRow label={text('系统发现时间', 'Observed by system')} value={new Date(item.observation.observed_at).toLocaleString(language === 'zh' ? 'zh-CN' : 'en-US')} />
      <TraceRow label={text('证据标识', 'Evidence reference')} value={item.evidence_ref}/>
      <TraceRow label={text('来源标识', 'Source ID')} value={item.source.source_id}/>
      <TraceRow label={text('来源家族', 'Source family')} value={item.source.source_family}/>
      <TraceRow label={text('权威范围', 'Authority scope')} value={item.source.authority_scope.join(' · ') || text('未指定', 'Unspecified')}/>
      <TraceRow label={text('目标记录', 'Target record')} value={formatValue(item.target.detail)}/>
      <TraceRow label={text('来源角色与类型', 'Source role and class')} value={`${item.source.source_role} / ${item.source.source_class}`}/>
      <TraceRow label={text('观测记录', 'Observation ID')} value={item.observation.observation_id}/>
      <TraceRow label={text('来源对象', 'External object ID')} value={item.observation.external_object_id}/>
      <TraceRow label={text('引用目标', 'Evidence target')} value={`${item.target.target_kind}: ${item.target.target_id}`}/>
      <TraceRow label={text('原始字段', 'Original field')} value={item.target.label}/>
      <TraceRow label={text('原文定位', 'Source locator')} value={locator}/>
      <TraceRow label={text('内容信任类型', 'Content trust class')} value={item.artifact?.trust_class ?? 'observation-bound'}/>
      <TraceRow label={text('内容哈希', 'Content hash')} value={item.observation.content_hash}/>
    </details>
  </div>
}

function compactEvidenceObjectRef(value: string) { return value.length > 30 ? `${value.slice(0, 14)}…${value.slice(-8)}` : value }

function TraceRow({ label, value }: { label: string; value: string }) { return <div className="trace-row"><small>{label}</small><strong>{value}</strong></div> }
