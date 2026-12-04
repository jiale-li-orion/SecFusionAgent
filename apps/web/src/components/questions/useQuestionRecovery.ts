import { useCallback, useLayoutEffect, useRef, useState } from 'react'
import { keepReceived } from '../../lib/reportStreamReader'
import { mergeSearchReceipts, searchReceipt, type SearchReceipt } from '../../lib/questionSources'
import { getQuestionReceipt, type QuestionResult, type streamQuestion } from '../../lib/api/investigations'

type RequestInput = Parameters<typeof streamQuestion>[0]
export type SubmittedQuestion = {
  input: RequestInput & { idempotencyKey: string }
  includeReasoning: boolean
  contextSearch: string
  preview: string
  reasoning: string
  search?: SearchReceipt | null
  interruption?: 'interrupted' | 'stopped' | 'failed'
  failureRunId?: string | null
  acceptedRequestId?: string
}
export type AcceptedTurnDraft = { caseId: string; preview: string; reasoning: string; search: SearchReceipt | null }

const acceptedDrafts = new Map<string, AcceptedTurnDraft>()
function acceptedKey(account: string, session: string, turn: number) {
  return 'secfusion.question.accepted.v1.' + JSON.stringify([account, session, turn])
}

export function acceptedTurnDraft(account: string | undefined, session: string, turn: number, caseId: string | null | undefined): AcceptedTurnDraft | null {
  if (!account || !session || !caseId) return null
  const key = acceptedKey(account, session, turn)
  const cached = acceptedDrafts.get(key)
  if (cached) return cached.caseId === caseId ? cached : null
  try {
    const raw = window.sessionStorage.getItem(key)
    if (!raw) return null
    const item = JSON.parse(raw)
    if (item.caseId !== caseId || typeof item.preview !== 'string' || typeof item.reasoning !== 'string') return null
    const value = { caseId, preview: item.preview, reasoning: item.reasoning, search: searchReceipt(item.search) }
    acceptedDrafts.set(key, value)
    return value
  } catch { return null }
}

export function retainAcceptedTurnDraft(account: string | undefined, result: QuestionResult, saved: SubmittedQuestion) {
  const caseId = result.investigation?.case_id
  if (!account || !caseId || result.mode !== 'accepted' || result.decision || (!saved.preview && !saved.reasoning && !saved.search)) return
  const key = acceptedKey(account, result.session_id, result.turn_index)
  const previous = acceptedTurnDraft(account, result.session_id, result.turn_index, caseId)
  const value = {
    caseId,
    preview: keepReceived(previous?.preview ?? '', saved.preview),
    reasoning: saved.includeReasoning ? keepReceived(previous?.reasoning ?? '', saved.reasoning) : previous?.reasoning ?? '',
    search: saved.search ? mergeSearchReceipts(previous?.search, saved.search) : previous?.search ?? null,
  }
  acceptedDrafts.set(key, value)
  try { window.sessionStorage.setItem(key, JSON.stringify(value)) } catch { /* Retain the accepted turn in this page. */ }
}

export type ReceiptState = 'unread' | 'missing' | 'pending' | 'failed' | 'unavailable' | 'completed'

const checkpointKey = 'secfusion.question.inFlight.v1'

function storedQuestion(route: string, accountId?: string): SubmittedQuestion | null {
  if (!accountId || typeof window === 'undefined') return null
  try {
    const raw = window.sessionStorage.getItem(checkpointKey)
    if (!raw) return null
    const entry = JSON.parse(raw)
    if (entry.account !== accountId || entry.route !== route) {
      window.sessionStorage.removeItem(checkpointKey)
      return null
    }
    const draft = entry.question
    const input = draft?.input
    if (!input || typeof input.question !== 'string' || typeof input.idempotencyKey !== 'string' || !input.idempotencyKey || input.idempotencyKey.length > 128) return null
    const includeReasoning = draft.includeReasoning === true
    return {
      input: { question: input.question, idempotencyKey: input.idempotencyKey, interactiveTimeoutSeconds: 90,
        sessionId: typeof input.sessionId === 'string' ? input.sessionId : undefined,
        objectId: typeof input.objectId === 'string' ? input.objectId : undefined,
        cveId: typeof input.cveId === 'string' ? input.cveId : undefined,
        webSearchQuery: typeof input.webSearchQuery === 'string' ? input.webSearchQuery : undefined,
        uiLocale: input.uiLocale === 'zh' || input.uiLocale === 'en' ? input.uiLocale : undefined },
      contextSearch: typeof draft.contextSearch === 'string' ? draft.contextSearch : '', includeReasoning,
      preview: typeof draft.preview === 'string' ? draft.preview : '',
      reasoning: includeReasoning && typeof draft.reasoning === 'string' ? draft.reasoning : '',
      search: searchReceipt(draft.search), failureRunId: typeof draft.failureRunId === 'string' ? draft.failureRunId : null,
      acceptedRequestId: typeof draft.acceptedRequestId === 'string' ? draft.acceptedRequestId : undefined,
      interruption: draft.interruption === 'failed' || draft.interruption === 'stopped' ? draft.interruption : 'interrupted',
    }
  } catch { return null }
}

function forgetCheckpoint(route: string) {
  try {
    const raw = window.sessionStorage.getItem(checkpointKey)
    if (raw && JSON.parse(raw).route === route) window.sessionStorage.removeItem(checkpointKey)
  } catch { /* In-memory recovery remains available. */ }
}

export function useQuestionRecovery(route: string, accountId?: string) {
  const [entry] = useState(() => ({ route, question: storedQuestion(route, accountId) }))
  const initial = entry.route === route ? entry.question : null
  const pending = useRef<SubmittedQuestion | null>(initial)
  const reading = useRef<AbortController | null>(null)
  const scope = useRef(route)
  const canRestore = useRef(true)
  const lastWrite = useRef(0)
  const [state, setState] = useState<ReceiptState>('unread')
  const [checking, setChecking] = useState(false)
  const remember = useCallback((question: SubmittedQuestion, force = false) => {
    if (!accountId || pending.current !== question) return
    const now = Date.now()
    if (!force && now - lastWrite.current < 350) return
    try {
      window.sessionStorage.setItem(checkpointKey, JSON.stringify({ account: accountId, route, question }))
      lastWrite.current = now
    } catch { /* Storage can be unavailable or full; the live draft remains readable. */ }
  }, [route, accountId])
  const abandon = useCallback(() => {
    forgetCheckpoint(route)
    canRestore.current = false
    pending.current = null
    const controller = reading.current
    reading.current = null
    controller?.abort()
    setChecking(false)
  }, [route])
  useLayoutEffect(() => {
    if (scope.current !== route) {
      forgetCheckpoint(scope.current)
      canRestore.current = false
      scope.current = route
    } else if (canRestore.current) pending.current = initial
    const keep = () => { if (pending.current) remember(pending.current, true) }
    window.addEventListener('pagehide', keep)
    return () => {
      keep()
      window.removeEventListener('pagehide', keep)
      reading.current?.abort()
      reading.current = null
      pending.current = null
    }
  }, [route, initial, remember])

  function begin(question: SubmittedQuestion) {
    abandon()
    pending.current = question
    setState('unread')
    setChecking(false)
    remember(question, true)
  }
  async function read(question: SubmittedQuestion, onResult: (saved: SubmittedQuestion, result: QuestionResult) => void): Promise<ReceiptState> {
    if (pending.current !== question || reading.current) return 'unavailable'
    const controller = new AbortController()
    reading.current = controller
    setChecking(true)
    const timeout = window.setTimeout(() => controller.abort(), 6000)
    try {
      const receipt = await getQuestionReceipt(question.input.idempotencyKey, controller.signal)
      if (pending.current !== question || reading.current !== controller || controller.signal.aborted) return 'unavailable'
      if (receipt?.status === 'completed' && question.input.sessionId && receipt.result.session_id !== question.input.sessionId) return 'unavailable'
      const status = receipt?.status ?? 'missing'
      setState(status)
      if (receipt?.status === 'completed') onResult(question, receipt.result)
      return status
    } catch {
      if (pending.current === question && reading.current === controller) setState('unavailable')
      return 'unavailable'
    } finally {
      window.clearTimeout(timeout)
      if (reading.current === controller) {
        reading.current = null
        setChecking(false)
      }
    }
  }
  return { pending, initial, state, checking, begin, read, abandon, remember }
}
