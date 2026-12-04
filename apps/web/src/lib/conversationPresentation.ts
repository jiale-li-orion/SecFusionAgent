import type { DecisionView, InvestigationView } from './api/investigations'
import { decisionEvidenceRefs } from './decisionPresentation'

const unbound = 'The available evidence does not identify an investigation target for this question. Please provide a specific event name, source link, or CVE ID.'
const ambiguous = 'Several related objects were found, but the evidence does not identify which one to investigate. Please specify an event, source link, or CVE ID.'
const dialogueKinds = new Set([
  'methodology', 'methodology_guidance', 'general_guidance', 'general_explanation', 'product_guidance',
  'clarification', 'clarification_needed', 'needs_clarification', 'no_bound_investigation_target',
  'conversation_acknowledgement', 'acknowledgement', 'acknowledgment', 'conversation_sources',
  'greeting', 'greetings', 'small_talk', 'smalltalk', 'chitchat', 'social', 'social_chat',
  'wellbeing', 'gratitude', 'thanks', 'farewell', 'conversation', 'general_chat', 'social_conversation', 'casual_conversation',
])
const oldNoTargetZh = '当前证据不足以确认这个问题，也没有找到可继续调查的对象。请提供更具体的事件名称、来源链接或 CVE 编号。'
const oldAmbiguousZh = '找到了多个可能相关的对象，现有证据无法确定你指的是哪一个。请补充事件名称、来源链接或 CVE 编号。'
const objectToken = /\bobject:[\da-f]{8}-[\da-f]{4}-[\da-f]{4}-[\da-f]{4}-[\da-f]{12}\b/gi

const localized = new Map([
  [oldNoTargetZh, '这一轮没有保存有效答复。'],
  [oldAmbiguousZh, '这一轮没有保存有效答复。'],
  [unbound, '这一轮没有保存有效答复。'],
  [ambiguous, '这一轮没有保存有效答复。'],
])

export function readerObjectText(value: string, language: 'zh' | 'en') {
  return value.replace(objectToken, language === 'zh' ? '关联对象' : 'the linked object')
}

export function archivedChatNote(decision: DecisionView, question: string, isFollowUp: boolean, language: 'zh' | 'en') {
  const narrative = [...new Set([decision.report_summary?.text, ...(decision.report_paragraphs ?? []).map(p => p.text),
    ...decision.conclusions.map(c => c.statement), ...savedReply(decision)].map(value => value?.trim()).filter((v): v is string => Boolean(v)))]
  const material = narrative.length ? narrative : decision.unknowns.map(value => value.trim()).filter(Boolean)
  if (material.length && material.every(value => localized.has(value)) && !decision.conflicts.length) {
    const multiple = material.some(value => value === ambiguous || value === oldAmbiguousZh)
    return { message: language === 'zh' ? multiple ? '这次找到了多个可能相关的对象。请补充事件名称、来源链接或 CVE 编号，以便确认所指对象。' : '这一轮没有保存有效答复。'
      : multiple ? ambiguous : 'This turn did not retain a usable answer.', excerpts: [] as string[] }
  }
  if (!isFollowUp || !/^(?:(?:你|您)?(?:真的)?(?:确定|肯定)[吗么]|are you (?:really )?(?:sure|certain))[?？!！.。\s]*$/i.test(question.trim())) return null
  const signature = (value: string) => /确定\s*què\s*dìng[\s\S]{0,90}\bdefinition\b[\s\S]{0,100}\bdefinite\b[\s\S]{0,90}\bcertain\b[\s\S]{0,90}\bfixed\b/iu.test(value.normalize('NFC'))
  const isDictionarySource = (value: unknown) => {
    if (typeof value !== 'string') return false
    try { return /(^|\.)chinesepod\.com$/i.test(new URL(value).hostname) } catch { return false }
  }
  const citation = decision.citations.some(item => isDictionarySource(item.source_ref) || isDictionarySource(item.locator?.url))
  const urls = narrative.flatMap(value => value.match(/https?:\/\/[^\s<>）)]+/gi) ?? [])
  if (!citation && !urls.some(isDictionarySource)) return null
  const excerpts = material.filter(signature)
  if (!excerpts.length || !material.every(value => signature(value) || /(?:词典|词义|释义|词条|ChinesePod|Sample Sentences|què\s*dìng)/i.test(value))) return null
  return { message: language === 'zh' ? '这一轮留存了“确定”的词典摘录。对上一轮结论的复核仍待完成。' : 'This turn retained a dictionary entry for “确定”. The earlier conclusion still awaits verification.', excerpts: material }
}

export function hasSubstantiveReport(decision: DecisionView, caseReport: boolean) {
  const findings = decision.conclusions.filter(item => item.statement.trim() && item.evidence_refs.length)
  const paragraphs = (decision.report_paragraphs ?? []).filter(item => item.text.trim() && item.evidence_refs.length)
  const grounded = Boolean(findings.length || paragraphs.length || (decision.report_summary?.text.trim() && decision.report_summary.evidence_refs.length))
  if (!grounded) return false
  return caseReport || Boolean(decision.report_layout?.sections.some(section => section.paragraph_indices.some(i => Boolean(decision.report_paragraphs?.[i]?.text.trim()))))
    || new Set(findings.map(item => item.statement.trim())).size > 1
    || new Set(paragraphs.map(item => item.text.trim())).size > 1
    || findings.some(item => item.type === 'inference')
    || decision.conflicts.length > 0
    || (['partial', 'partial_evidence'].includes(decision.stop_reason) && decision.unknowns.length > 0)
}

function object(value: unknown): value is Record<string, unknown> {
  return typeof value === 'object' && value !== null && !Array.isArray(value)
}
function bodies(decision: DecisionView): Record<string, unknown>[] {
  return [decision.answer, decision.answer.answer, decision.answer.response, decision.answer.reply, decision.answer.message]
    .filter((item): item is Record<string, unknown> => object(item) && (item.role === undefined || item.role === 'assistant'))
}

type StepLanguage = (zh: string, en: string) => string
const stepActions = {
  read_local: ['读取本地记录', 'Read local records'],
  search: ['检索来源', 'Search sources'],
  review_sources: ['核对来源', 'Review sources'],
  answer: ['形成回答', 'Prepare answer'],
  investigate: ['开展调查', 'Investigate'],
} as const

function stepText(value: unknown): string {
  if (object(value)) value = value.text ?? value.summary
  const items = Array.isArray(value) ? value : [value]
  return items.filter((item): item is string => typeof item === 'string' && Boolean(item.trim())
    && !/^\s*[{[]/.test(item) && !/<\/?(?:think|thinking|reasoning|analysis)\b/i.test(item)).map(item => item.trim()).join('\n')
}

/** The audit shows only the public action, its summary, its observation and its evidence. */
export function conversationSteps(decision?: DecisionView | null) {
  const rows = decision?.answer.conversation_steps
  if (!Array.isArray(rows)) return []
  return rows.filter(object).flatMap(row => {
    const action = typeof row.action === 'string' && Object.hasOwn(stepActions, row.action) ? row.action as keyof typeof stepActions : null
    const summary = stepText(row.summary ?? row.note), observation = stepText(row.observation)
    const refs = Array.isArray(row.evidence_refs) ? [...new Set(row.evidence_refs.filter((ref): ref is string => typeof ref === 'string' && Boolean(ref.trim())))] : []
    return action || summary || observation || refs.length ? [{ action, summary, observation, refs }] : []
  })
}

export function stepLabel(action: keyof typeof stepActions | null, text: StepLanguage) {
  return action ? text(stepActions[action][0], stepActions[action][1]) : text('记录', 'Recorded step')
}

export function ownsSubstantiveCase(decision: DecisionView | null | undefined, investigation: InvestigationView | null | undefined) {
  const analytical = decision && (decisionEvidenceRefs(decision).length > 0 || (decision.unknowns.length > 0 && ['partial_evidence', 'evidence_insufficient', 'evidence_validation_failed'].includes(decision.stop_reason)))
  return Boolean(analytical && decision && investigation?.latest_decision?.decision_id === decision.decision_id && (
    investigation.confirmed_findings.length || investigation.open_evidence_needs.length || investigation.conflicts.length
  ))
}

function conversationSentence(value: unknown, depth = 0): string | null {
  if (depth > 3) return null
  if (Array.isArray(value)) {
    const texts = value.filter(item => object(item) && item.type === 'text').map(item => conversationSentence(item.text, depth + 1)).filter(Boolean)
    return texts.length ? texts.join('\n') : null
  }
  if (object(value)) {
    if (value.role !== undefined && value.role !== 'assistant') return null
    for (const part of [value.reply, value.message, value.answer, value.text, value.content]) {
      const text = conversationSentence(part, depth + 1)
      if (text) return text
    }
    return null
  }
  if (typeof value !== 'string') return null
  const item = value.trim()
  if (!item) return null
  if (!item.startsWith('{') && !item.startsWith('[')) return item
  try { return conversationSentence(JSON.parse(item), depth + 1) } catch { return null }
}

export function savedReply(decision: DecisionView): string[] {
  return [...new Set(bodies(decision).flatMap(item => [item.reply, item.message, item.answer, item.response, item.text, item.summary])
    .map(value => conversationSentence(value)).filter((value): value is string => value !== null))]
}

function socialPrompt(question: string) {
  const words = question.toLowerCase().trim().replace(/[\s，,。.!！?？~～…]+/g, '')
  return (Boolean(question.trim()) && !words) || /^(你好吗|你还好吗|你最近怎么样|你怎么样|你好|您好|早上好|下午好|晚上好|在吗|谢谢|谢谢你|多谢|辛苦了|收到|明白了|再见|hi|hello|goodmorning|goodevening|howareyou|howareyoudoing|thanks|thankyou|bye)$/.test(words)
}

export function conversationalText(decision: DecisionView, language: 'zh' | 'en', question = ''): string[] | null {
  if (decisionEvidenceRefs(decision).length || decision.conflicts.length || decision.stop_reason === 'evidence_validation_failed') return null
  const payloads = bodies(decision)
  const kinds = [decision.stop_reason, ...payloads.flatMap(item => [item.intent, item.response_type, item.dialogue_act, item.type])]
    .map(kind => object(kind) ? kind.name ?? kind.type ?? kind.kind : kind)
    .filter((kind): kind is string => typeof kind === 'string')
    .map(kind => kind.trim().toLowerCase().replaceAll(/[-\s]+/g, '_'))
  const narrative = [decision.report_summary?.text, ...(decision.report_paragraphs ?? []).map(item => item.text)]
    .map(value => conversationSentence(value)).filter((value): value is string => value !== null)
  const reply = savedReply(decision)
  const texts = [...new Set(narrative.length ? narrative : reply.length ? [reply[0]] : decision.conclusions.map(item => conversationSentence(item.statement)).filter((value): value is string => value !== null))]
  const known = kinds.some(kind => dialogueKinds.has(kind))
  const legacy = [...texts, ...decision.unknowns].some(value => localized.has(value.trim()))
  if (!known && !legacy && !(socialPrompt(question) && (reply.length || narrative.length))) return null
  if (!texts.length) texts.push(...decision.unknowns.map(value => value.trim()).filter(Boolean))
  if (!texts.length) return [language === 'zh' ? '本回合没有留存答复正文。' : 'No reply text was retained for this turn.']
  return [...new Set(texts.map(value => language === 'zh' ? localized.get(value) ?? value : value))]
}
