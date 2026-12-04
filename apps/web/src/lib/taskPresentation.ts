import type { AgentTaskSummary } from './api/agents'
import { investigationStopMessage, runtimeTaskLabel } from './investigationPresentation'

type Translate = (zh: string, en: string) => string

export function taskTitle(task: AgentTaskSummary, text: Translate) {
  if (task.goal) return task.goal
  const label = runtimeTaskLabel(task.task_kind, text)
  return label === task.task_kind.replaceAll('_', ' ') ? text('任务执行', 'Task execution') : label
}

export function taskOutcome(task: AgentTaskSummary, text: Translate) {
  if (task.status === 'failed' || task.status === 'timed_out') return text('执行失败', 'Failed')
  if (task.stop_reason === 'no_eligible_enrichment_operator') return text('暂无适用的补全操作', 'No applicable enrichment')
  if (['completed', 'succeeded'].includes(task.status) && task.stop_reason === 'partial_evidence') return text('已形成部分结论', 'Partial findings')
  if (['completed', 'succeeded'].includes(task.status) && task.stop_reason === 'evidence_insufficient') return text('证据仍不足', 'Evidence insufficient')
  const labels: Record<string, [string, string]> = {
    submitted: ['已接收', 'Accepted'], queued: ['排队中', 'Queued'], running: ['执行中', 'In progress'],
    waiting_input: ['等待补充信息', 'Awaiting input'], waiting_dependency: ['等待证据或依赖', 'Awaiting evidence or dependencies'],
    completed: ['已完成', 'Completed'], succeeded: ['已完成', 'Completed'], canceled: ['已取消', 'Cancelled'],
    cancelled: ['已取消', 'Cancelled'], blocked: ['执行受阻', 'Blocked'],
  }
  return labels[task.status] ? text(...labels[task.status]) : text('查看执行状态', 'Review execution state')
}

export function taskResult(task: AgentTaskSummary, text: Translate) {
  if (task.stop_reason === 'partial_evidence') return text('本轮仅形成部分结论，仍有证据缺口。打开原始会话或调查查看已确认内容与待核实事项。', 'Only partial conclusions were reached; evidence gaps remain. Open the original conversation or investigation to review confirmed findings and unresolved questions.')
  if (task.stop_reason === 'evidence_insufficient') return text('现有证据不足以支持完整结论。打开原始会话或调查查看需要补充的证据。', 'The available evidence is insufficient for a complete conclusion. Open the original conversation or investigation to review the missing evidence.')
  if (task.result_available && ['completed', 'succeeded'].includes(task.status)) return text('本轮结果已保存，可打开原始会话或调查查看。', 'The result is saved. Open the original conversation or investigation to read it.')
  if (task.status === 'waiting_input') return text('需要补充信息。打开原始会话或调查查看缺口。', 'More input is needed. Open the original conversation or investigation to review the gap.')
  if (task.status === 'waiting_dependency') return text('正在等待证据或关联任务的结果。', 'Waiting for evidence or a related task result.')
  if (task.stop_reason) return investigationStopMessage(task.stop_reason, text)
  return taskOutcome(task, text)
}

export type TaskAttentionGroup = { key: string; task: AgentTaskSummary; count: number; kind: 'failure' | 'waiting' | 'blocked' }

/** Only real lineage joins a family; a shared role or similar title is not a link. */
export function taskAttentionGroups(tasks: AgentTaskSummary[], asOf: string): TaskAttentionGroup[] {
  const parents = new Map(tasks.map(task => [task.run_id, task.run_id]))
  const root = (id: string): string => {
    const parent = parents.get(id)
    if (!parent || parent === id) return id
    const result = root(parent)
    parents.set(id, result)
    return result
  }
  for (const task of tasks) {
    for (const ref of [task.parent_run_id, task.predecessor_run_id]) {
      if (ref && parents.has(ref)) parents.set(root(task.run_id), root(ref))
    }
  }
  const cutoff = Date.parse(asOf) - 24 * 60 * 60 * 1000
  const groups = new Map<string, TaskAttentionGroup>()
  for (const task of tasks) {
    const failed = ['failed', 'timed_out'].includes(task.status)
    const waiting = ['waiting_input', 'waiting_dependency'].includes(task.status)
    if (!failed && !waiting && task.status !== 'blocked') continue
    if (!failed && task.stop_reason === 'no_eligible_enrichment_operator') continue
    if (!waiting && Date.parse(task.updated_at) < cutoff) continue
    const kind = failed ? 'failure' : waiting ? 'waiting' : 'blocked'
    const key = `${task.case_id || root(task.run_id)}:${kind}:${task.stop_reason || task.status}`
    const current = groups.get(key)
    if (current) {
      current.count += 1
      if (task.updated_at > current.task.updated_at) current.task = task
    } else groups.set(key, { key, task, count: 1, kind })
  }
  return [...groups.values()].sort((a, b) => b.task.updated_at.localeCompare(a.task.updated_at))
}

type TaskDetail = import('./api/agents').AgentTaskDetail
type TaskEvent = TaskDetail['events'][number]

export function modelFailureMessage(code: string | null | undefined, text: Translate) {
  const labels: Record<string, [string,string]> = {
    invalid_json: ['模型返回的文本无法解析为 JSON。', 'The model returned text that could not be parsed as JSON.'],
    invalid_output: ['模型输出未通过所需的结构校验。', 'The model output did not match the required structure.'],
    output_limit: ['模型输出达到长度上限，结果未完整返回。', 'The model reached its output limit before returning a complete result.'],
    timeout: ['模型调用超过等待时限。', 'The model call exceeded its deadline.'],
    rate_limited: ['模型服务暂时限制了请求频率。', 'The model provider rate-limited the request.'],
    payment_required: ['模型服务的可用额度不足。', 'The model provider reported insufficient credit.'],
    unavailable: ['模型服务暂时不可达。', 'The model provider could not be reached.'],
    rejected: ['模型服务拒绝了这次请求。', 'The model provider rejected the request.'],
    cancelled: ['模型调用发出后已取消。', 'The model call was cancelled after dispatch.'],
    other: ['模型调用失败，回执没有可公开的细分原因。', 'The model call failed without a public classification.'],
  }
  return code && labels[code] ? text(...labels[code]) : null
}

function taskStopDetail(code: string | null, text: Translate): string | null {
  if (!code) return null
  if (code === 'planner_invalid_output' || code === 'unexpected_runtime_error:ModelProviderMalformedOutputError') return text('规划模型未返回可执行的结构化计划，本轮未能进入下一步。', 'The planner did not return a valid executable plan, so this run could not proceed.')
  if (code === 'planner_timeout') return text('规划模型在允许的重试后仍超过等待时限，本轮停在已保存的进展。', 'The planner still exceeded its deadline after the allowed retries. Progress was retained.')
  if (code === 'planner_rate_limited') return text('模型服务仍在限流，允许的规划重试已用完。', 'The model provider continued to rate-limit the planner after its allowed retries.')
  if (code === 'planner_provider_unavailable') return text('模型服务在允许的重试后仍不可用，规划未能继续。', 'The model provider remained unavailable after the allowed retries, so planning stopped.')
  if (code === 'planner_output_limit') return text('规划模型达到输出长度上限，下一步计划没有完整返回。', 'The planner reached its output limit before the next step was complete.')
  if (['provider_payment_required','model_provider_payment_required','question_model_payment_required'].includes(code)) return modelFailureMessage('payment_required', text)
  if (['deadline_reached','deadline_exceeded','question_deadline_exceeded','investigation_timeout','time_budget_exhausted','wall_clock_budget_exhausted'].includes(code)) return text('任务达到执行时限。', 'The task reached its execution deadline.')
  if (['budget_exhausted','agent_turn_budget_exhausted','tool_call_budget_exhausted','model_token_budget_exhausted','enrichment_round_budget_exhausted'].includes(code)) return text('任务达到已分配的执行额度。', 'The task exhausted its allocated execution budget.')
  if (['source_unavailable','source_unreachable','provider_unavailable'].includes(code)) return text('所需的外部来源暂时不可达。', 'The required external source was unavailable.')
  if (['evidence_validation_failed','question_decision_rejected','state_patch_rejected'].includes(code)) return text('本轮建议的结论或引用未通过证据核验。', 'The proposed conclusion or its citations did not pass evidence validation.')
  if (['no_progress','no_eligible_enrichment_operator','evidence_contract_unmet','partial_evidence','evidence_insufficient','insufficient_evidence'].includes(code)) return investigationStopMessage(code,text)
  return null
}

export function taskDetailPresentation(detail: TaskDetail, text: Translate) {
  const task=detail.task
  const attempts=[...detail.model_attempts].sort((a,b)=>a.started_at.localeCompare(b.started_at) || a.ordinal-b.ordinal)
  const last=attempts.at(-1)
  const failed=['failed','timed_out','blocked'].includes(task.status)
  const waiting=['waiting_input','waiting_dependency'].includes(task.status)
  const canceled=['cancelled','canceled'].includes(task.status)
  const success=['succeeded','completed'].includes(task.status)
  const retained=new Set([...detail.perceptions.flatMap(item=>item.evidence_refs),...(detail.context?.evidence_refs??[])])
  const stopped=taskStopDetail(task.stop_reason,text)
  const latestModelFailure=last && last.status==='failed' ? modelFailureMessage(last.failure_code,text) : null
  const failedCall=detail.capabilities.filter(item=>['failed','blocked'].includes(item.status)).at(-1)
  const failedPerception=detail.perceptions.filter(item=>item.status==='failed').at(-1)
  const operationCode = failedCall?.failure_code ?? failedPerception?.failure_class
  const operation = (failed || waiting) && (failedCall || failedPerception) ? taskStopDetail(operationCode ?? null, text)
    ?? text('有一项工具或感知操作返回失败，细节可在调用记录中查看。','A tool or retrieval operation failed. Its recorded details are available in the calls tab.') : null
  const title=task.goal?.trim() || detail.context?.query_intent?.original_text?.trim() || taskTitle(task,text)
  let reason=stopped
  let next: string | null=null
  if(canceled) {
    reason=text('任务已取消，执行在取消时结束。','The task was cancelled and execution ended at that point.')
    next=task.case_id || task.session_id ? text('可回看原会话或调查中已经保存的记录。','Review the records already saved in the conversation or case.') : null
  } else if(failed) {
    reason ??= latestModelFailure || (task.status==='timed_out' ? text('任务超过执行时限。','The task timed out.') : text('任务已停止，现有回执没有载明具体停止原因。','The task stopped without a more specific recorded cause.'))
    if(task.case_id) next=text('可打开关联调查，核对本轮之前已保存的材料与发现。','Open the associated investigation to review previously retained material and findings.')
    else if(task.session_id) next=text('可回到原会话，按已保存的上下文继续提问。','Return to the original conversation to continue with its saved context.')
  } else if(waiting) {
    reason ??= task.status==='waiting_input' ? text('等待补充信息后继续。','Additional input is needed to continue.') : text('任务正在等待证据或前置任务返回。','The task is waiting for evidence or a prerequisite task.')
    if(task.case_id) next=text('可在关联调查中查看具体的待补事项。','Open the associated investigation to see its outstanding needs.')
  } else if(success) reason ??= task.result_available ? text('任务已完成，结果已经保存。','The task completed and its result was saved.') : text('任务已完成。','The task completed.')
  else reason ??= taskResult(task,text)
  if (task.stop_reason === 'planner_rate_limited' || task.stop_reason === 'planner_provider_unavailable') next=text('服务恢复后可以重新提问，已有材料仍可回看。', 'When service resumes, a new request can be made. Retained material remains readable.')
  if (task.stop_reason === 'question_model_payment_required' || task.stop_reason === 'model_provider_payment_required') next=text('运行方恢复模型额度后可重新提问，已有材料仍可回看。', 'After the operator restores model credit, a new request can be made. Retained material remains readable.')
  const secondary=latestModelFailure && latestModelFailure!==reason ? latestModelFailure : null
  return {
    title,reason,next,secondary,
    kind:failed?'failure':waiting?'waiting':canceled?'cancelled':success?'completed':'running',
    modelCount:attempts.length,
    modelSucceeded:attempts.filter(item=>item.status==='succeeded').length,
    modelFailed:attempts.filter(item=>item.status==='failed').length,
    evidenceRefs:retained.size,
    eventCount:detail.events.length,
    operation,
  }
}

export function taskEventStages(events: TaskEvent[]) {
  const phase = (event: TaskEvent) => {
    if (['TaskCreated','TaskSubmitted','TaskStarted'].includes(event.event_type)) return 'start'
    if (['EvidenceFound','ContextUpdated','PerceptionCompleted','NeedContext'].includes(event.event_type)) return 'evidence'
    if (['KnowledgeChanged','InvestigationStateChanged','EnrichmentStateChanged','TaskPatched','Progress','ArtifactProduced'].includes(event.event_type)) return 'update'
    if (['TaskFailed','TaskBlocked','NeedInput','BudgetWarning','TaskCanceled','TaskCancelled','TaskCompleted'].includes(event.event_type)) return 'outcome'
    return 'other'
  }
  const groups: Array<{phase:string;events:TaskEvent[]}>=[]
  for (const event of [...events].sort((a,b)=>a.seq-b.seq)) {
    const current=phase(event)
    if(groups.at(-1)?.phase===current) groups[groups.length-1].events.push(event)
    else groups.push({phase:current,events:[event]})
  }
  return groups.reverse()
}

export function taskStageLabel(phase: string, text: Translate) {
  const labels: Record<string,[string,string]>={start:['受理与启动','Acceptance and start'],evidence:['检索与上下文','Retrieval and context'],update:['调查进展','Investigation progress'],outcome:['状态与停止','State and stop'],other:['其他执行记录','Other recorded actions']}
  return text(...labels[phase])
}
