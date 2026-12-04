import { useI18n } from '../../lib/i18n'
import type { SearchReceipt } from '../../lib/questionSources'
import type { OpenEvidence } from '../../lib/decisionPresentation'
import type { ReceiptState } from './useQuestionRecovery'
import { SearchSources } from './SearchSources'

type Props = {
  draft: string; reasoning: string; phase: string; receipt: SearchReceipt | null
  reasoningOpen: boolean; onReasoningOpen: (open: boolean) => void; onEvidence: OpenEvidence
  receiptState: ReceiptState; checking: boolean; hasFailureRecord: boolean; onRecover: () => void
}
export function StreamedDecisionDraft({draft, reasoning, reasoningOpen, onReasoningOpen, phase, receipt, onEvidence, receiptState, checking, hasFailureRecord, onRecover}: Props) {
  const { text } = useI18n()
  const ended = phase === 'failed' || phase === 'stopped' || phase === 'interrupted'
  if (ended) {
    const terminal = receiptState === 'failed' || (phase === 'failed' && receiptState !== 'pending')
    const status = phase === 'stopped' ? text('已停止接收', 'Receiving stopped') : terminal ? text('本次执行未完成', 'This run did not finish') : text('回答连接中断', 'Connection interrupted')
    const progress = checking ? text('正在查找已保存的结果', 'Checking for a saved result')
      : receiptState === 'pending' ? text('请求已受理，等待归档', 'Request accepted, awaiting a saved result') : ''
    const action = terminal ? hasFailureRecord ? text('查看失败记录', 'View the failed run') : text('编辑提问', 'Edit question')
      : receiptState === 'missing' ? text('重试这次提问', 'Retry this question') : text('恢复回答', 'Recover answer')
    return <div className="qa-answer qa-stream qa-interruption" data-phase={phase} data-receipt={receiptState}>
      <p className="qa-stream-status" role="status">{status}{progress ? ' · ' + progress : ''}</p>
      {(draft || reasoning || receipt) && <details className="qa-interrupted-draft" open>
        <summary>{text('未核验草稿', 'Unverified draft')}</summary>
        {draft && <p className="qa-draft-text">{draft}</p>}
        {reasoning && <details className="qa-reasoning" open={reasoningOpen} onToggle={event => onReasoningOpen(event.currentTarget.open)}><summary>{text('模型分析过程','Model reasoning')}</summary><pre>{reasoning}</pre></details>}
        {receipt && <SearchSources receipt={receipt} onEvidence={onEvidence} />}
      </details>}
      <button type="button" className="qa-retry" disabled={checking} onClick={onRecover}>{action}</button>
    </div>
  }
  const status = draft ? text('正在生成回答', 'Writing the answer') : reasoning ? text('正在分析问题', 'Analyzing the question')
    : phase === 'connecting' ? text('正在连接', 'Connecting') : text('正在准备回答', 'Preparing the answer')
  return <div className="qa-answer qa-stream" data-phase={phase}>
    <div className="qa-stream-status" role="status"><i className="qa-live-dot" />{status}</div>
    {receipt && <SearchSources receipt={receipt} onEvidence={onEvidence} />}
    {reasoning && <details open={reasoningOpen} onToggle={event => onReasoningOpen(event.currentTarget.open)} className="qa-reasoning">
      <summary>{text('模型分析过程', 'Model reasoning')}</summary><pre aria-live="off">{reasoning}</pre>
    </details>}
    {draft && <div className="qa-draft-text" aria-live="off">{draft}<span className="qa-caret" /></div>}
    {draft && <small className="qa-draft-label">{text('草稿 · 正在等待引用校验', 'Draft · awaiting source checks')}</small>}
  </div>
}
