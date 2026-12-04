import { Link } from 'react-router-dom'
import { useI18n } from '../../lib/i18n'
import { productTerm } from '../../lib/productVocabulary'
import { seconds } from '../../lib/observatoryPresentation'
import type { ModelPurposeUsage, ObservatoryActivity } from '../../lib/api'
import './window-activity.css'

const purposes: Record<string, [string, string]> = {
  'product.query_intent': ['问答意图解析', 'Question intent'],
  'm6.web_source_selection': ['网页摘要选读', 'Web excerpt selection'],
  'm6.decision': ['研判与作答', 'Decision and answer'],
  'm5.investigation_plan': ['调查规划', 'Investigation planning'],
  'm3.semantic_extract': ['材料语义提取', 'Document extraction'],
  'm3.normative_extract': ['规范条款提取', 'Standards extraction'],
  'm6.public_briefing': ['公开情报编写', 'Public brief drafting'],
  'm6.editorial_revision': ['编研修订', 'Editorial revision'],
  'm6.editorial_review': ['编研审核', 'Editorial review'],
}

function sumCounts(counts: Record<string, number>) {
  return Object.values(counts).reduce((sum, count) => sum + count, 0)
}

function PurposeTable({ rows }: { rows: ModelPurposeUsage[] }) {
  const { language, text } = useI18n()
  const fmt = (value: number | null) => value === null ? '—' : value.toLocaleString(language)
  if (!rows.length) return <p className="window-activity-note">{text(
    '所选时段内，你可见的任务尚无模型调用记录。',
    'No model attempts were recorded for visible tasks during this window.',
  )}</p>
  const charged = rows.reduce((sum, row) => sum + row.cost_receipts, 0)
  return <>
    <div className="window-usage-scroll" tabIndex={0} role="region" aria-label={text('按用途统计的模型调用', 'Model calls by purpose')}>
      <table className="window-usage-table">
        <caption>{text('模型用量 · 按已回传的输入和输出 token 排序', 'Model usage · ranked by reported input and output tokens')}</caption>
        <thead><tr>{[
          text('用途', 'Purpose'), text('调用 / 重试', 'Calls / retries'), text('输入', 'Input'),
          text('输出', 'Output'), text('其中缓存输入', 'Cached input'), text('用量覆盖', 'Usage coverage'),
          text('耗时 P95', 'Latency P95'),
        ].map(label => <th key={label} scope="col">{label}</th>)}</tr></thead>
        <tbody>{rows.map(row => <tr key={row.purpose}>
          <th scope="row">{purposes[row.purpose] ? text(...purposes[row.purpose]) : row.purpose}</th>
          <td>{fmt(row.attempts)} / {fmt(row.retries)}</td><td>{fmt(row.input_tokens)}</td>
          <td>{fmt(row.output_tokens)}</td><td title={text(`${row.cache_metered_attempts} 次回传缓存读数`, `Cache reported on ${row.cache_metered_attempts} calls`)}>{fmt(row.cached_input_tokens)}</td>
          <td>{row.metered_attempts} / {row.attempts}</td>
          <td title={text(`${row.latency_samples} 次有耗时读数`, `${row.latency_samples} latency samples`)}>{row.p95_latency_ms === null ? '—' : seconds(row.p95_latency_ms / 1000)}</td>
        </tr>)}</tbody>
      </table>
    </div>
    <p className="window-activity-note">{text(
      '覆盖为同时回传输入、输出 token 的调用数 / 全部调用数。横线表示该字段没有读数。',
      'Coverage counts calls with both input and output tokens over all calls. A dash means the field was unreported.',
    )} {charged ? text(`提供方回传 ${charged} 笔金额回执。`, `Provider charge receipts: ${charged}.`) :
      text('提供方尚未回传金额。', 'The provider has not reported monetary charges.')}</p>
  </>
}

export function WindowActivity({ activity, failed }: { activity?: ObservatoryActivity; failed: boolean }) {
  const { language, text } = useI18n()
  const account = activity?.account
  const count = (n: number) => n.toLocaleString(language)
  const stamp = (instant: string) => new Intl.DateTimeFormat(language, {
    month: 'short', day: 'numeric', hour: '2-digit', minute: '2-digit',
  }).format(new Date(instant))
  return <section className="window-activity" aria-labelledby="window-activity-heading">
    <header><h2 id="window-activity-heading">{text('交付与运行开销', 'Delivery and runtime cost')}</h2>
      {activity && <span>{stamp(activity.starts_at)} – {stamp(activity.ends_at)}</span>}</header>
    {!activity ? <p role="status">{failed ? text('本时段读数暂不可用，可使用上方刷新。', 'Window readings unavailable. Use Refresh to retry.') : text('正在读取本时段数据…', 'Loading window readings…')}</p> : <>
      <dl className="window-levels">
        <div><dt><small>L0</small>{text('业务交付', 'Delivery')}</dt><dd>{count(activity.public_evidence_artifacts)}</dd>
          <p>{text('新增公开证据附件', 'New public evidence artifacts')}{account && text(` · 本人回答 ${count(account.delivered_answers)}`, ` · My answers ${count(account.delivered_answers)}`)}</p></div>
        <div><dt><small>L1</small>{text('服务投递', 'Delivery queues')}</dt><dd>{count(activity.outbox_deliveries)}</dd>
          <p>{text(`业务事件 · 任务事件 ${count(activity.task_event_deliveries)}`, `Outbox events · Task events ${count(activity.task_event_deliveries)}`)}</p></div>
        <div><dt><small>L2</small>{text('任务执行', 'Tasks')}</dt><dd>{account ? count(sumCounts(account.runs_by_status)) : '—'}</dd>
          <p>{account ? text(`新建任务 · 预算停止 ${account.budget_stops} · 超时 ${account.deadline_stops}`, `Created · Budget stops ${account.budget_stops} · Deadlines ${account.deadline_stops}`) : text('登录后可见', 'Sign-in required')}</p></div>
        <div><dt><small>L3</small>{text('模型调用', 'Model calls')}</dt><dd>{account ? count(account.model_by_purpose.reduce((sum, row) => sum + row.attempts, 0)) : '—'}</dd>
          <p>{account ? text(`其中重试 ${account.model_by_purpose.reduce((sum, row) => sum + row.retries, 0)} 次`, `Includes ${account.model_by_purpose.reduce((sum, row) => sum + row.retries, 0)} retries`) : text('登录后可见', 'Sign-in required')}</p></div>
        <div><dt><small>L4</small>{text('采集与能力', 'Collection and tools')}</dt><dd>{count(sumCounts(activity.public_acquisitions_by_status))}</dd>
          <p>{text('公开源采集启动', 'Public source runs started')}{account && text(` · 能力调用 ${count(account.capability_calls)}`, ` · Tool calls ${count(account.capability_calls)}`)}</p></div>
      </dl>
      {account ? <PurposeTable rows={account.model_by_purpose} /> : <p className="window-activity-note"><Link to="/auth?returnTo=%2Fobservatory">{text('登录查看任务与模型用量', 'Sign in to inspect task and model usage')}</Link></p>}
      {account && Object.keys(account.runs_by_status).length > 0 && <p className="window-activity-note">
        {text('时段内新建任务的当前状态', 'Current status of tasks created in this window')} · {Object.entries(account.runs_by_status).map(([state, n]) => `${productTerm(state, text)} ${n}`).join(' · ')}
      </p>}
    </>}
  </section>
}
