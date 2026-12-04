import type { EvidenceNeedSummary } from './api/investigations'
import type { InvestigationFinding, InvestigationView, ProductRuntimeEvent } from './api'
import { rolePresentation } from './agentRuntimePresentation'

type Translate = (zh: string, en: string) => string

export const isLiveInvestigation = (status?: string) => status === 'created' || status === 'active' || status === 'waiting'

export function evidenceNeedRoleLabel(role: string, need: EvidenceNeedSummary, goal: string, text: Translate) {
  if (role === 'primary') {
    const asksForFixAdvisory = need.purpose === 'verify_fix_release' && /公告|advisory|bulletin/i.test(need.question)
    const asksForVendor = /厂商|维护者|vendor|maintainer/i.test(`${goal} ${need.question}`)
    return asksForFixAdvisory && asksForVendor ? text('厂商或维护者的一手公告', 'First-party vendor or maintainer advisory') : text('一手来源', 'Primary source')
  }
  const labels: Record<string, [string, string]> = {
    secondary: ['二手来源', 'Secondary source'], independent: ['独立来源', 'Independent source'],
    authoritative: ['权威来源', 'Authoritative source'],
  }
  return labels[role] ? text(...labels[role]) : role
}

export function runtimeActorLabel(roleId: string | null | undefined, text: Translate) {
  const role = roleId ? rolePresentation[roleId] : null
  return role ? text(role.cn, role.alias) : text('系统', 'Runtime')
}

export function runtimeTaskLabel(kind: string, text: Translate) {
  const labels: Record<string, [string, string]> = {
    lookup: ['事实查询', 'Fact lookup'], retrieve: ['证据检索', 'Evidence retrieval'],
    verify_version_fix: ['修复版本核验', 'Fix verification'], resolve_conflict: ['来源冲突核验', 'Conflict resolution'],
    investigate_relation: ['关联调查', 'Relation investigation'], investigate_incident: ['事件调查', 'Incident investigation'],
    watch_incident: ['事件守望', 'Incident watch'], research_insight: ['研究材料分析', 'Research analysis'],
    assess_normative_applicability: ['标准适用性分析', 'Standard applicability'], observe_live_asset: ['在线资产观测', 'Live asset observation'],
    enrichment: ['证据富化', 'Evidence enrichment'],
  }
  return labels[kind] ? text(...labels[kind]) : kind.replaceAll('_', ' ')
}

export function runtimeEventSummary(event: ProductRuntimeEvent, text: Translate) {
  if (event.source_kind === 'case_state') {
    const caseFallbacks: Record<string, [string, string]> = {
      'Finding confirmed': ['确认了一项事实。', 'Finding confirmed.'],
      'Confirmed finding retracted': ['撤回了一项已确认事实。', 'Confirmed finding retracted.'],
      'Tentative finding added': ['记录了一项待核验发现。', 'Tentative finding added.'],
      'Tentative finding removed': ['移除了一项待核验发现。', 'Tentative finding removed.'],
      'Evidence conflict opened': ['记录了证据冲突。', 'Evidence conflict opened.'],
      'Evidence conflict resolved': ['证据冲突已解决。', 'Evidence conflict resolved.'],
      'Unknown recorded': ['记录了未决问题。', 'Unknown recorded.'],
      'Unknown resolved': ['一项未决问题已解决。', 'Unknown resolved.'],
      'Hypothesis added': ['提出了待核验假设。', 'Hypothesis added.'],
      'Hypothesis rejected': ['排除了一项假设。', 'Hypothesis rejected.'],
      'New evidence need opened': ['记录了新的证据需求。', 'New evidence need opened.'],
      'Evidence need resolved': ['一项证据需求已满足。', 'Evidence need resolved.'],
      'Evidence attached': ['将证据加入调查。', 'Evidence attached.'],
      'Decision became available': ['已形成带引用的研判。', 'A cited decision is available.'],
      'Perception recorded': ['记录了新的观察。', 'Perception recorded.'],
    }
    return caseFallbacks[event.summary] ? text(...caseFallbacks[event.summary]) : event.summary
  }
  if (event.source_kind !== 'task') return event.summary
  const actions: Record<string, [string, string]> = {
    TaskCreated: ['已接收任务', 'accepted a task'], TaskStarted: ['开始执行', 'started work'],
    TaskPatched: ['更新执行状态', 'updated the task'], ContextUpdated: ['更新调查上下文', 'updated context'],
    EvidenceFound: ['完成一次证据读取', 'completed an evidence read'], KnowledgeChanged: ['更新情报知识', 'updated knowledge'],
    EnrichmentStateChanged: ['更新富化状态', 'updated enrichment'], InvestigationStateChanged: ['更新调查状态', 'updated investigation'],
    TaskBlocked: ['执行受到阻碍', 'was blocked'], NeedInput: ['等待补充信息', 'needs input'],
    NeedContext: ['等待依赖结果', 'needs a dependency'], BudgetWarning: ['执行额度接近上限', 'approached its budget'],
    ArtifactProduced: ['产出运行材料', 'produced an artifact'], Progress: ['报告新进展', 'reported progress'],
    TaskCompleted: ['完成本轮执行', 'completed this run'], TaskFailed: ['本轮执行失败', 'failed this run'],
    TaskCanceled: ['本轮执行已取消', 'canceled this run'],
  }
  const action = actions[event.technical_type]
  return action ? text(`${runtimeActorLabel(event.role_id, text)}${action[0]}。`, `${runtimeActorLabel(event.role_id, text)} ${action[1]}.`) : event.summary
}

export type CaseStateFocus = 'confirmed' | 'conflicts' | 'unknowns' | 'needs' | 'decision'
export type EventCue = { eventId: string; state: CaseStateFocus }

export function displayUnknowns(investigation: InvestigationView): InvestigationFinding[] {
  const unknowns = [...investigation.unknowns]
  const seen = new Set(unknowns.map(item => item.proposition.trim()))
  for (const proposition of investigation.latest_decision?.unknowns ?? []) {
    const normalized = proposition.trim()
    if (!normalized || seen.has(normalized)) continue
    unknowns.push({ proposition: normalized, target_ref: null, evidence_refs: [], updated_revision: investigation.revision })
    seen.add(normalized)
  }
  return unknowns
}

export function investigationStopMessage(reason: string, text: (zh: string, en: string) => string) {
  const messages: Record<string, [string, string]> = {
    question_reasoning_failed: ['本轮回答未能形成有效结论，执行记录已保留。', 'This answer did not produce a valid conclusion. Execution records are retained.'],
    model_provider_payment_required: ['模型服务当前无法继续调用，请检查服务额度。任务证据与执行记录已保留。', 'The model service cannot be called until its credit is available. Evidence and execution records are retained.'],
    question_model_payment_required: ['模型服务当前无法继续调用，请检查服务额度。', 'The model service cannot be called until its credit is available.'],
    no_eligible_enrichment_operator: ['当前没有可用的补全操作，已有材料已保留。', 'No eligible enrichment operation is available. Retrieved material is retained.'],
    enrichment_round_budget_exhausted: ['本轮补全已达到执行额度，部分维度仍待补充。', 'This enrichment run reached its budget; some dimensions remain incomplete.'],
    no_progress: ['重复读取未带来新进展，本轮已停止。可补充线索后继续调查。', 'Repeated reads yielded no progress. Add a lead to continue the investigation.'],
    evidence_contract_unmet: ['已保留有依据的局部发现，但现有来源仍不满足完整结论所需的证据条件。', 'Supported partial findings were retained, but the available sources do not satisfy the evidence contract for a full conclusion.'],
    state_patch_rejected: ['模型提出的状态更新未通过证据校验，本轮已停止；未通过校验的结论不会写入调查。', 'The proposed state update failed evidence validation and this episode stopped; rejected claims were not saved.'],
    budget_exhausted: ['本轮执行额度已用完，尚未完成调查。', 'This episode exhausted its execution budget before completing the investigation.'],
    deadline_reached: ['本轮运行已达到时间上限，调查尚未完成。', 'This episode reached its time limit before completing the investigation.'],
    waiting_not_allowed: ['本轮需要等待额外信息，当前执行设置不允许继续等待。', 'This episode needs additional information, but its execution settings do not allow waiting.'],
  }
  if (reason.endsWith(':ModelProviderTransientError')) return text('模型服务本次请求失败，执行记录已保留。', 'The model request failed. Execution records are retained.')
  const message = messages[reason]
  return message ? text(...message) : text('本轮运行已停止，请查看执行记录了解原因。', 'This episode stopped. Open the execution record for details.')
}

export function eventState(eventType: string): CaseStateFocus | null {
  if (eventType === 'finding_added' || eventType === 'finding_changed') return 'confirmed'
  if (eventType === 'conflict_changed') return 'conflicts'
  if (eventType === 'unknown_changed') return 'unknowns'
  if (eventType === 'evidence_need_changed') return 'needs'
  if (eventType === 'decision_ready' || eventType === 'completed') return 'decision'
  return null
}


export function mergeRuntimeEvents(initial: ProductRuntimeEvent[], streamed: ProductRuntimeEvent[]) {
  const byId = new Map<string, ProductRuntimeEvent>()
  for (const event of initial) byId.set(event.event_id, event)
  for (const event of streamed) byId.set(event.event_id, event)
  return [...byId.values()].sort((a, b) => a.occurred_at.localeCompare(b.occurred_at))
}

export function investigationStatusLabel(status: string, text: Translate) {
  const labels: Record<string, [string, string]> = {
    created: ['待开始', 'Queued'], active: ['进行中', 'In progress'], waiting: ['等待中', 'Waiting'],
    resolved: ['已完成', 'Completed'], failed: ['已停止', 'Stopped'], cancelled: ['已取消', 'Cancelled'],
    canceled: ['已取消', 'Cancelled'], closed: ['已关闭', 'Closed'],
  }
  return labels[status] ? text(...labels[status]) : status
}
