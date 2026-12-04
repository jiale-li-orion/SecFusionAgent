import { useQuery } from '@tanstack/react-query'
import { ArrowUpRight, ChevronRight, ScanLine, Workflow } from '../ui/icons'
import { Link } from 'react-router-dom'
import { Button } from '../ui/button'
import type { AcceptedTurnDraft } from './useQuestionRecovery'
import { SearchSources } from './SearchSources'
import { DecisionReport } from '../DecisionReport'
import { getDecision, getInvestigation, type QuestionSessionTurn } from '../../lib/api/investigations'
import { useI18n } from '../../lib/i18n'
import { archivedChatNote, conversationalText, conversationSteps, ownsSubstantiveCase, readerObjectText } from '../../lib/conversationPresentation'
import type { OpenEvidence } from '../../lib/decisionPresentation'
import { displayUnknowns } from '../../lib/investigationPresentation'

function routeLabel(task: string, text: (zh: string, en: string) => string) {
  if (task === 'lookup') return text('事实核对', 'Fact check')
  if (task === 'retrieve') return text('证据检索', 'Evidence search')
  return text('持续调查', 'Investigation')
}

function caseStateCopy(status: string, text: (zh: string, en: string) => string) {
  if (status === 'resolved') return { headline: text('调查已完成', 'Investigation completed'), label: text('已完成', 'Resolved') }
  if (status === 'active') return { headline: text('调查正在收集与核验证据', 'Investigation is collecting and checking evidence'), label: text('运行中', 'Active') }
  if (status === 'waiting') return { headline: text('调查正在等待证据或后续指令', 'Investigation is waiting for evidence or the next instruction'), label: text('等待中', 'Waiting') }
  if (status === 'created') return { headline: text('调查已创建，等待执行', 'Investigation created and awaiting execution'), label: text('已创建', 'Created') }
  if (status === 'closed') return { headline: text('调查已关闭', 'Investigation closed'), label: text('已关闭', 'Closed') }
  if (status === 'cancelled') return { headline: text('调查已取消', 'Investigation cancelled'), label: text('已取消', 'Cancelled') }
  return { headline: text('调查已停止，请查看执行轨迹', 'Investigation stopped; inspect the execution trace'), label: text('已停止', 'Stopped') }
}

export function QuestionBubble({ question, createdAt }: { question: string; createdAt?: string }) {
  const { language } = useI18n()
  const time = createdAt ? new Date(createdAt) : null
  return <div className="qa-question">{time && Number.isFinite(time.getTime()) && <small>
    <time dateTime={createdAt} title={time.toLocaleString(language === 'zh' ? 'zh-CN' : 'en-US')}>{time.toLocaleTimeString(language === 'zh' ? 'zh-CN' : 'en-US', { hour: '2-digit', minute: '2-digit' })}</time>
  </small>}<p>{question}</p></div>
}
export function AcceptedTurnOutput({ draft, hasDecision, reasoning, onEvidence }: { draft?: AcceptedTurnDraft | null; hasDecision: boolean; reasoning?: string | null; onEvidence: OpenEvidence }) {
  const { text } = useI18n()
  const analysis = reasoning || draft?.reasoning
  return <>
    {!hasDecision && draft?.preview && <details className="qa-interrupted-draft" open>
      <summary>{text('未核验草稿', 'Unverified draft')}</summary><p className="qa-draft-text">{draft.preview}</p>
    </details>}
    {!hasDecision && draft?.search && <SearchSources receipt={draft.search} onEvidence={onEvidence} />}
    {analysis && <details className="qa-reasoning"><summary>{text('本回合的模型分析过程', 'Model reasoning for this turn')}</summary><pre>{analysis}</pre></details>}
  </>
}

export function ConversationTurn({ turn, active, sessionId, reasoning, acceptedDraft, onSelect, onEvidence }: { turn: QuestionSessionTurn; active: boolean; sessionId: string; reasoning: string | null; acceptedDraft?: AcceptedTurnDraft | null; onSelect: () => void; onEvidence: OpenEvidence }) {
  const { text, language } = useI18n()
  const decision = useQuery({ queryKey: ['question-turn-decision', turn.decision_ref], queryFn: () => getDecision(turn.decision_ref!), enabled: Boolean(turn.decision_ref), staleTime: Infinity, retry: false })
  const caseId = turn.investigation_ref?.replace(/^case:/, '')
  const investigation = useQuery({ queryKey: ['question-case', caseId], queryFn: () => getInvestigation(caseId!), enabled: Boolean(caseId), retry: false, refetchInterval: query => ['active', 'waiting'].includes(query.state.data?.status ?? '') ? 5000 : false })
  const caseReport = ownsSubstantiveCase(decision.data, investigation.data)
  const simple = !caseReport && decision.data && Boolean(archivedChatNote(decision.data, turn.question, turn.turn_index > 1, language) || conversationalText(decision.data, language, turn.question))
  const showProcess = conversationSteps(decision.data).length > 0 || (!simple && Boolean(turn.context_id || caseId || decision.data?.citations.length || decision.isError))
  const caseState = caseStateCopy(investigation.data?.status ?? 'created', text)
  const unknownCount = investigation.data ? displayUnknowns(investigation.data).length : 0
  return <article className={`qa-turn ${active ? 'active' : ''}`} data-turn-index={turn.turn_index} data-simple={simple || undefined} data-short-question={[...turn.question.trim()].length <= 4 || undefined}>
    <QuestionBubble question={turn.question} createdAt={turn.created_at} />
    <div className="qa-answer"><div className="qa-answer-meta"><span><span className="qa-assistant-avatar"><ScanLine size={17} /></span>SecFusion</span>{showProcess && <Button title={routeLabel(turn.task_kind, text)} variant="outline" size="sm" className="qa-process-button" onClick={onSelect}><Workflow size={14} />{text('查看过程', 'View process')}<ChevronRight size={13} /></Button>}</div>
      {decision.isLoading && turn.decision_ref && <p className="qa-muted">{text('正在恢复研判…', 'Restoring decision…')}</p>}
      {decision.isError && <button className="qa-retry" onClick={() => void decision.refetch()}>{text('研判读取失败 · 重试', 'Decision failed · Retry')}</button>}
      {decision.data && <DecisionReport decision={decision.data} onEvidence={onEvidence} dialogue question={turn.question} caseReport={caseReport} isFollowUp={turn.turn_index > 1} />}
      <AcceptedTurnOutput draft={acceptedDraft} hasDecision={Boolean(decision.data)} reasoning={reasoning} onEvidence={onEvidence} />
      {caseId && !turn.decision_ref && investigation.isLoading && <p className="qa-muted">{text('正在恢复调查状态…', 'Restoring investigation state…')}</p>}
      {caseId && !simple && investigation.isError && <button className="qa-retry" onClick={() => void investigation.refetch()}>{text('调查状态读取失败 · 重试', 'Investigation status failed · Retry')}</button>}
      {caseId && turn.decision_ref && !simple && investigation.data && <Link className="qa-linked-case" to={`/investigations?case=${caseId}&session=${sessionId}`}>{text('查看关联调查', 'View related investigation')}<ArrowUpRight size={13} /></Link>}
      {investigation.data && !turn.decision_ref && <div className={`qa-case-result state-${investigation.data.status}`}>
        <strong>{caseState.headline}</strong>
        {!turn.decision_ref && <p>{investigation.data.latest_decision ? text('本回合没有单独归档的报告。打开调查现场可查看当前进展。', 'This turn has no separately archived report. Open the case for current progress.') : readerObjectText(investigation.data.goal, language)}</p>}
        <div>
          <span>{caseState.label}</span>
          <span>{investigation.data.confirmed_findings.length} {text('已确认', 'confirmed')}</span>
          {unknownCount > 0 && <span>{unknownCount} {text('尚未确认', 'unknown')}</span>}
          {investigation.data.open_evidence_needs.length > 0 && <span>{investigation.data.open_evidence_needs.length} {text('待补证据', 'open needs')}</span>}
        </div>
        <Link to={`/investigations?case=${caseId}&session=${sessionId}`}>{investigation.data.latest_decision ? text('打开调查报告', 'Open investigation report') : text('查看调查进展', 'View investigation progress')}<ArrowUpRight size={13} /></Link>
      </div>}
      {!turn.decision_ref && !turn.investigation_ref && <p className="qa-muted">{text('本回合没有持久研判或调查引用。', 'No durable decision or case reference for this turn.')}</p>}
    </div>
  </article>
}
