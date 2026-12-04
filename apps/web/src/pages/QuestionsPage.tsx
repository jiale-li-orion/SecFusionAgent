import { DevelopingField } from '../components/ui/developing-field'
import { useEffect, useEffectEvent, useLayoutEffect, useRef, useState } from 'react'
import { useInfiniteQuery, useQueries, useQuery, useQueryClient } from '@tanstack/react-query'
import { AnimatePresence } from 'motion/react'
import { ArrowUp, ChevronRight, CircleHelp, Globe, History, Layers, MessageSquarePlus, SlidersHorizontal, Square, X } from '../components/ui/icons'
import { Link, useSearchParams } from 'react-router-dom'
import { Button } from '../components/ui/button'
import { Input } from '../components/ui/input'
import { UiThemeProvider } from '../components/ui/theme'
import { useAuth } from '../lib/auth'
import { AcceptedTurnOutput, ConversationTurn, QuestionBubble } from '../components/questions/ConversationTurn'
import { AuditRail } from '../components/questions/AuditRail'
import { QuestionDrawer } from '../components/questions/QuestionDrawer'
import { QuestionHistory } from '../components/questions/QuestionHistory'
import { QuestionWelcome } from '../components/questions/QuestionWelcome'
import { DecisionReport } from '../components/DecisionReport'
import { isLiveInvestigation } from '../lib/investigationPresentation'
import { archivedChatNote, conversationalText, ownsSubstantiveCase, readerObjectText } from '../lib/conversationPresentation'
import { acceptedTurnDraft, retainAcceptedTurnDraft, useQuestionRecovery, type SubmittedQuestion } from '../components/questions/useQuestionRecovery'
import { keepReceived, ReportStreamReader } from '../lib/reportStreamReader'
import { mergeSearchReceipts, type SearchReceipt, type SearchSource } from '../lib/questionSources'
import { StreamedDecisionDraft } from '../components/questions/StreamedDecisionDraft'
import { EvidenceOverlay } from '../components/investigations/CaseSurfaces'
import { getAgentTask } from '../lib/api/agents'
import { getKnowledgeObject, searchIntelligence } from '../lib/api/intelligence'
import {
  getInvestigation, getInvestigationActivity, getQuestionSession,
  streamQuestion, type ProductRuntimeEvent, type QuestionResult,
} from '../lib/api/investigations'
import { useI18n } from '../lib/i18n'
import './questions-space.css'

const eventNames = [
  'started', 'status_changed', 'progress', 'finding_added', 'finding_changed',
  'conflict_changed', 'unknown_changed', 'evidence_need_changed', 'decision_ready',
  'waiting', 'completed', 'failed', 'canceled',
]

function readableTarget(value: string) {
  const urlStart = value.indexOf('https://')
  if (urlStart < 0) return value
  try {
    const url = new URL(value.slice(urlStart))
    const filename = decodeURIComponent(url.pathname.split('/').at(-1) ?? '')
      .replace(/\.(pdf|html?)$/i, '').replaceAll('-', ' ').trim()
    return filename || url.hostname
  } catch { return value }
}

export function QuestionsPage() {
  const { text, language } = useI18n()
  const queryClient = useQueryClient()
  const [params, setParams] = useSearchParams()
  const sessionId = params.get('session')
  const origin = params.get('origin')
  const originSpace = params.get('from')
  const incidentOrigin = origin?.startsWith('incident:') ? origin.slice('incident:'.length) : null
  const originPath = incidentOrigin
    ? `/intelligence?incident=${encodeURIComponent(incidentOrigin)}`
    : origin?.startsWith('object:')
      ? `/intelligence?object=${encodeURIComponent(origin.slice('object:'.length))}`
      : origin?.startsWith('cve:')
        ? `/intelligence?cve=${encodeURIComponent(origin.slice('cve:'.length))}`
    : origin?.startsWith('case:')
      ? `/investigations?case=${encodeURIComponent(origin.slice('case:'.length))}`
    : originSpace === 'world' && origin
      ? `/?story=${encodeURIComponent(origin)}`
      : null
  const selectedTurn = Number(params.get('turn')) || null
  const routeTarget = params.get('cve') ?? (params.get('object') ? `object:${params.get('object')}` : '')
  const routeQuestion = params.get('question') ?? ''
  const accountId = useAuth().user?.id
  const routeIdentity = JSON.stringify([accountId, sessionId, routeTarget, routeQuestion])
  const [previousRouteIdentity, setPreviousRouteIdentity] = useState(routeIdentity)
  const [target, setTarget] = useState(routeTarget)
  const [targetLabel, setTargetLabel] = useState('')
  const [starterBound, setStarterBound] = useState(false)
  function clearStarterSubject() {
    if (!starterBound) return
    setStarterBound(false)
    setTarget('')
    setTargetLabel('')
  }
  const [searchTarget, setSearchTarget] = useState('')
  const [question, setQuestion] = useState(routeQuestion)
  const recovery = useQuestionRecovery(routeIdentity, accountId)
  const initialDraft = recovery.initial
  const [showReasoning, setShowReasoning] = useState(initialDraft?.includeReasoning ?? false)
  const [reasoningOpen, setReasoningOpen] = useState(initialDraft?.includeReasoning ?? false)
  const [draftText, setDraftText] = useState(initialDraft?.preview ?? '')
  const [webSearch, setWebSearch] = useState(false)
  const [webQuery, setWebQuery] = useState('')
  const [receipt, setReceipt] = useState<SearchReceipt | null>(initialDraft?.search ?? null)
  const [reasoningRaw, setReasoningRaw] = useState(initialDraft?.reasoning ?? '')
  const [completedReasoning, setCompletedReasoning] = useState<Record<string, string>>({})
  const [streamPhase, setStreamPhase] = useState<string>(initialDraft?.interruption ?? '')
  const [pendingQuestion, setPendingQuestion] = useState(initialDraft?.input.question ?? '')
  const [pendingId, setPendingId] = useState(initialDraft?.acceptedRequestId)
  const [received, setReceived] = useState<{ question: string; result: QuestionResult } | null>(null)
  const [failedRunId, setFailedRunId] = useState<string | null>(initialDraft?.failureRunId ?? null)
  const [error, setError] = useState('')
  const [busy, setBusy] = useState(false)
  const [evidence, setEvidence] = useState<{ ref: string; number?: number; search?: SearchSource } | null>(null)
  function openEvidence(ref: string, number?: number, search?: SearchSource) { setEvidence({ ref, number, search }) }
  const [liveEvents, setLiveEvents] = useState<ProductRuntimeEvent[]>([])
  const [connectedCaseId, setConnectedCaseId] = useState<string | null>(null)
  const [auditOpen, setAuditOpen] = useState(false)
  const [historyOpen, setHistoryOpen] = useState(params.get('history') === '1')
  const transcriptRef = useRef<HTMLDivElement>(null)
  const latestTurnRef = useRef<string | null>(null)
  const streamHandoff = useRef<string | null>(null)
  const completedFocus = useRef<string | null>(null)
  const scrollTop = useRef(0)
  const turnAnchor = useRef<HTMLElement | null>(null)
  const [showLatest, setShowLatest] = useState(false)
  const abortRef = useRef<AbortController | null>(null)
  const composerRef = useRef<HTMLTextAreaElement>(null)
  const followBottomRef = useRef(true)

  function detachStream() {
    const controller = abortRef.current
    abortRef.current = null
    controller?.abort()
  }

  useLayoutEffect(() => detachStream, [routeIdentity])

  if (routeIdentity !== previousRouteIdentity) {
    setPreviousRouteIdentity(routeIdentity)
    setStarterBound(false)
    setTarget(routeTarget)
    setTargetLabel('')
    setQuestion(routeQuestion)
    setWebSearch(false)
    setWebQuery('')
    setReceipt(null)
    setEvidence(null)
    setPendingQuestion('')
    setDraftText('')
    setReasoningRaw('')
    setStreamPhase('')
    setFailedRunId(null)
    setError('')
    setBusy(false)
    setAuditOpen(false)
  }

  const history = useInfiniteQuery({
    queryKey: ['question-session', sessionId, 'pages', 'with-decisions'],
    queryFn: async ({ pageParam, signal }) => {
      const page = await getQuestionSession(sessionId!, pageParam, signal, true)
      if (!signal.aborted) {
        for (const decision of Object.values(page.decisions ?? {})) {
          queryClient.setQueryData(['question-turn-decision', decision.decision_id], decision)
        }
      }
      return page
    },
    initialPageParam: undefined as number | undefined,
    getNextPageParam: last => last.next_before_turn ?? undefined,
    enabled: Boolean(sessionId),
  })
  const turns = history.data?.pages.slice().reverse().flatMap(page => page.turns) ?? []
  const alreadyArchived = Boolean(pendingId && turns.some(turn => turn.request_id === pendingId && turn.decision_ref && queryClient.getQueryData(['question-turn-decision', turn.decision_ref])))
  const earliestTurn = turns[0]?.turn_index
  const { hasNextPage: hasEarlierTurns, isFetchingNextPage: fetchingEarlierTurns, isFetchNextPageError: earlierTurnsFailed, fetchNextPage: fetchEarlierTurns } = history
  const unarchived = received && received.result.session_id === sessionId && !turns.some(turn => turn.turn_index === received.result.turn_index) ? received : null
  const immediateCase = ownsSubstantiveCase(unarchived?.result.decision, unarchived?.result.investigation)
  const immediateSimple = unarchived?.result.decision && !immediateCase && Boolean(archivedChatNote(unarchived.result.decision, unarchived.question, unarchived.result.turn_index > 1, language) || conversationalText(unarchived.result.decision, language, unarchived.question))
  const focusTurn = turns.find(turn => turn.turn_index === selectedTurn) ?? turns.at(-1) ?? null
  const targetObjectId = sessionId && focusTurn?.target_object_ids.length === 1 ? focusTurn.target_object_ids[0] : target.trim().match(/^object:([\da-f]{8}-[\da-f]{4}-[\da-f]{4}-[\da-f]{4}-[\da-f]{12})$/i)?.[1] ?? null
  const targetObject = useQuery({ queryKey: ['question-target-object', targetObjectId], queryFn: () => getKnowledgeObject(targetObjectId!), enabled: Boolean(targetObjectId) })
  useEffect(() => {
    const timer = window.setTimeout(() => setSearchTarget(target.trim()), 250)
    return () => window.clearTimeout(timer)
  }, [target])
  const targetSearch = useQuery({
    queryKey: ['question-target-search', searchTarget],
    queryFn: () => searchIntelligence(searchTarget, 5),
    enabled: !sessionId && !busy && searchTarget.length > 1 && !/^object:/i.test(searchTarget) && !/^CVE-\d{4}-\d+$/i.test(searchTarget),
    retry: false,
  })
  const resolvedTarget = targetObject.data?.external_identifiers.cve?.[0]
    ?? (typeof targetObject.data?.properties.display_name === 'string' ? targetObject.data.properties.display_name : null)
    ?? (typeof targetObject.data?.properties.title === 'string' ? targetObject.data.properties.title : null)
    ?? (targetObject.data?.canonical_key ? readableTarget(targetObject.data.canonical_key) : null)
  const visibleTarget = readerObjectText(targetLabel || resolvedTarget || target || (targetObjectId ? text('关联对象', 'Linked object') : ''), language)
  const caseId = focusTurn?.investigation_ref?.replace(/^case:/, '') ?? params.get('case')
  const caseActivity = useQuery({ queryKey: ['question-case-activity', caseId], queryFn: () => getInvestigationActivity(caseId!), enabled: auditOpen && Boolean(caseId), retry: false })
  const runIds = [...new Set((failedRunId ? [failedRunId] : [
    focusTurn?.context_id?.replace(/^context:/, ''),
    ...(caseActivity.data?.events ?? []).map(item => item.task_run_id),
    ...liveEvents.filter(item => item.case_id === caseId).map(item => item.task_run_id),
  ]).filter((id): id is string => Boolean(id)))]
  const taskQueries = useQueries({ queries: (auditOpen ? runIds : []).map(id => ({ queryKey: ['question-task', id], queryFn: () => getAgentTask(id), retry: false })) })
  const tasks = taskQueries.flatMap(query => query.data ? [query.data] : [])
  const turnRunIds = new Set<string>()
  if (focusTurn) {
    for (const task of tasks) {
      if (task.task.request_id === focusTurn.request_id
        || focusTurn.context_id === `context:${task.task.run_id}`) turnRunIds.add(task.task.run_id)
    }
    let changed = true
    while (changed) {
      changed = false
      for (const task of tasks) {
        if (!turnRunIds.has(task.task.run_id)
          && (turnRunIds.has(task.task.parent_run_id ?? '')
            || turnRunIds.has(task.task.predecessor_run_id ?? ''))) {
          turnRunIds.add(task.task.run_id)
          changed = true
        }
      }
    }
  }
  const auditTasks = failedRunId ? tasks : tasks.filter(task => turnRunIds.has(task.task.run_id))
  const caseDetail = useQuery({ queryKey: ['question-case', caseId], queryFn: () => getInvestigation(caseId!), enabled: Boolean(caseId), refetchInterval: query => isLiveInvestigation(query.state.data?.status) ? 4000 : false })
  const auditEventMap = new Map<string, ProductRuntimeEvent>()
  for (const item of [...(caseActivity.data?.events ?? []), ...liveEvents.filter(event => event.case_id === caseId)]) auditEventMap.set(item.event_id, item)
  const auditEvents = [...auditEventMap.values()].sort((a, b) => a.occurred_at.localeCompare(b.occurred_at))
  const turnAuditEvents = auditEvents.filter(event => event.task_run_id && turnRunIds.has(event.task_run_id))
  const caseLive = isLiveInvestigation(caseDetail.data?.status)
  const streamConnected = Boolean(caseId && caseLive && connectedCaseId === caseId)

  useEffect(() => {
    if (selectedTurn && earliestTurn && selectedTurn < earliestTurn
      && hasEarlierTurns && !fetchingEarlierTurns && !earlierTurnsFailed) {
      void fetchEarlierTurns()
    }
  }, [selectedTurn, earliestTurn, hasEarlierTurns, fetchingEarlierTurns, earlierTurnsFailed, fetchEarlierTurns])

  useEffect(() => {
    if (!caseId || !caseLive) return
    const source = new EventSource(`/api/v1/investigations/${encodeURIComponent(caseId)}/events`)
    source.onopen = () => setConnectedCaseId(caseId)
    source.onerror = () => setConnectedCaseId(current => current === caseId ? null : current)
    const onEvent = (message: MessageEvent<string>) => {
      try {
        const item = JSON.parse(message.data) as ProductRuntimeEvent
        setLiveEvents(current => current.some(event => event.event_id === item.event_id) ? current : [...current, item])
        if (item.task_run_id) void queryClient.invalidateQueries({ queryKey: ['question-case-activity', caseId] })
        if (['decision_ready', 'completed', 'failed', 'canceled'].includes(item.event_type)) {
          void queryClient.invalidateQueries({ queryKey: ['question-case', caseId] })
          void queryClient.invalidateQueries({ queryKey: ['question-case-activity', caseId] })
          void queryClient.invalidateQueries({ queryKey: ['question-session', sessionId, 'pages'] })
        }
      } catch { /* A malformed event must not stop the stream. */ }
    }
    eventNames.forEach(name => source.addEventListener(name, onEvent as EventListener))
    return () => { eventNames.forEach(name => source.removeEventListener(name, onEvent as EventListener)); source.close() }
  }, [caseId, caseLive, queryClient, sessionId])

  const latestTurnIndex = turns.at(-1)?.turn_index ?? null
  const latestTurnKey = sessionId && latestTurnIndex !== null ? `${sessionId}:${latestTurnIndex}` : null
  function jumpToLatest() {
    turnAnchor.current = null
    followBottomRef.current = true
    const node = transcriptRef.current
    if (node) { node.scrollTop = node.scrollHeight; scrollTop.current = node.scrollTop }
    setShowLatest(false)
  }

  useLayoutEffect(() => {
    const viewport = transcriptRef.current
    const content = viewport?.firstElementChild
    if (!viewport || !content) return
    const follow = () => {
      const anchor = turnAnchor.current
      if (anchor && viewport.contains(anchor)) {
        viewport.scrollTop += anchor.getBoundingClientRect().top - viewport.getBoundingClientRect().top - 12
      } else if (followBottomRef.current) viewport.scrollTop = viewport.scrollHeight
      scrollTop.current = viewport.scrollTop
    }
    const observer = new ResizeObserver(follow)
    observer.observe(content)
    observer.observe(viewport)
    return () => observer.disconnect()
  }, [])

  useLayoutEffect(() => {
    if (streamHandoff.current === sessionId && sessionId) { streamHandoff.current = null; return }
    turnAnchor.current = null
    followBottomRef.current = true
    scrollTop.current = 0
    latestTurnRef.current = null
  }, [sessionId])

  useLayoutEffect(() => {
    const node = transcriptRef.current
    if (!node || !latestTurnKey || latestTurnIndex === null) return
    const explicitTurn = selectedTurn !== null && selectedTurn > 0 && selectedTurn <= latestTurnIndex
    const key = explicitTurn ? `${sessionId}:selected:${selectedTurn}` : latestTurnKey
    if (latestTurnRef.current === key) return
    if (explicitTurn && completedFocus.current !== key) {
      const turn = node.querySelector<HTMLElement>(`[data-turn-index="${selectedTurn}"]`)
      if (!turn) return
      turnAnchor.current = turn
      followBottomRef.current = false
      node.scrollTop += turn.getBoundingClientRect().top - node.getBoundingClientRect().top - 12
    } else if (followBottomRef.current) node.scrollTop = node.scrollHeight
    if (completedFocus.current === key) completedFocus.current = null
    scrollTop.current = node.scrollTop
    latestTurnRef.current = key
  }, [latestTurnKey, latestTurnIndex, selectedTurn, sessionId, earliestTurn])

  function displayOfficial(saved: SubmittedQuestion, result: QuestionResult) {
    if (recovery.pending.current !== saved || (saved.input.sessionId && saved.input.sessionId !== result.session_id)) return
    retainAcceptedTurnDraft(accountId, result, saved)
    setReceived({ question: saved.input.question, result })
    if (result.decision) queryClient.setQueryData(['question-turn-decision', result.decision.decision_id], result.decision)
    void queryClient.invalidateQueries({ queryKey: ['account-conversations'] })
    void queryClient.invalidateQueries({ queryKey: ['question-session', result.session_id] })
    const next = new URLSearchParams(saved.contextSearch)
    next.set('session', result.session_id)
    next.set('turn', String(result.turn_index))
    if (result.mode === 'accepted' && result.investigation) next.set('case', result.investigation.case_id)
    if (result.mode === 'completed' && result.decision) next.set('decision', result.decision.decision_id)
    if (saved.reasoning) setCompletedReasoning(current => ({ ...current, [`${result.session_id}:${result.turn_index}`]: saved.reasoning }))
    completedFocus.current = `${result.session_id}:selected:${result.turn_index}`
    if (sessionId !== result.session_id) streamHandoff.current = result.session_id
    recovery.abandon()
    setPendingQuestion('')
    setStreamPhase('')
    setDraftText('')
    setReasoningRaw('')
    setFailedRunId(null)
    setError('')
    setParams(next, { replace: true })
  }

  const readRestored = useEffectEvent((saved: SubmittedQuestion) => { void recovery.read(saved, displayOfficial) })
  useEffect(() => { if (initialDraft) readRestored(initialDraft) }, [initialDraft])

  async function transmit(saved: SubmittedQuestion) {
    const controller = new AbortController()
    abortRef.current = controller
    jumpToLatest()
    setBusy(true)
    setFailedRunId(null)
    setStreamPhase('connecting')
    const earlierText = saved.preview, earlierReasoning = saved.reasoning
    setDraftText(earlierText)
    setReasoningRaw(earlierReasoning)
    setReasoningOpen(saved.includeReasoning)
    const draft = new ReportStreamReader()
    let reasoning = ''
    let flushTimer: number | undefined
    const current = () => abortRef.current === controller && recovery.pending.current === saved
    function flush() {
      window.clearTimeout(flushTimer)
      flushTimer = undefined
      if (!current()) return
      const narrative = draft.text()
      if (narrative) { saved.preview = keepReceived(earlierText, narrative); setDraftText(saved.preview) }
      if (reasoning) { saved.reasoning = keepReceived(earlierReasoning, reasoning); setReasoningRaw(saved.reasoning) }
      recovery.remember(saved)
    }
    const checkpoint = () => { if (current()) { flush(); recovery.remember(saved, true) } }
    window.addEventListener('pagehide', checkpoint)
    try {
      const result = await streamQuestion(saved.input, {
        includeReasoning: saved.includeReasoning,
        signal: controller.signal,
        onEvent: event => {
          if (!current() || controller.signal.aborted) return
          if (event.event === 'status') {
            setStreamPhase(event.phase)
            if (!saved.acceptedRequestId && event.request_id) { saved.acceptedRequestId = event.request_id; setPendingId(event.request_id); recovery.remember(saved, true) }
          }
          if (event.event === 'retrieval') { saved.search = mergeSearchReceipts(saved.search, event.receipt); setReceipt(saved.search); recovery.remember(saved, true) }
          if (event.event !== 'model_delta') return
          if (event.kind === 'content') draft.push(event.text)
          else reasoning += event.text
          flushTimer ??= window.setTimeout(flush, 50)
        },
      })
      if (current()) { flush(); displayOfficial(saved, result) }
    } catch (error) {
      if (!current()) return
      flush()
      setDraftText(saved.preview)
      setReasoningRaw(saved.reasoning)
      setBusy(false)
      const terminal = Boolean(error && typeof error === 'object' && 'terminal' in error && error.terminal)
      const runId = error && typeof error === 'object' && 'runId' in error && typeof error.runId === 'string' ? error.runId : null
      setFailedRunId(runId)
      saved.interruption = controller.signal.aborted ? 'stopped' : terminal ? 'failed' : 'interrupted'
      saved.failureRunId = runId
      setStreamPhase(saved.interruption)
      recovery.remember(saved, true)
      void queryClient.invalidateQueries({ queryKey: ['account-conversations'] })
      await recovery.read(saved, displayOfficial)
    } finally {
      window.removeEventListener('pagehide', checkpoint)
      window.clearTimeout(flushTimer)
      if (abortRef.current === controller) { abortRef.current = null; setBusy(false) }
    }
  }

  async function submit() {
    const prompt = question.trim()
    if (!prompt || busy || recovery.checking || abortRef.current) return
    const search = webSearch ? (webQuery.trim() || [...prompt].slice(0, 128).join('')) : ''
    const cve = target.trim().toUpperCase()
    const objectId = target.trim().match(/^object:(.+)$/i)?.[1]?.trim()
    if (!sessionId && target.trim() && !/^CVE-\d{4}-\d+$/.test(cve) && !objectId) {
      setError(text('请从搜索结果选择对象，或输入完整 CVE 编号。', 'Choose an object from the search results or enter a complete CVE ID.'))
      return
    }
    const route = new URLSearchParams()
    if (origin && originSpace && originPath) {
      route.set('origin', origin); route.set('from', originSpace)
      if (params.get('targetLabel')) route.set('targetLabel', params.get('targetLabel')!)
    }
    if (target.trim()) route.set(objectId ? 'object' : 'cve', objectId ?? cve)
    const saved: SubmittedQuestion = {
      input: { question: prompt, uiLocale: language, sessionId: sessionId ?? undefined, webSearchQuery: search || undefined,
        cveId: !sessionId && /^CVE-\d{4}-\d+$/.test(cve) ? cve : undefined, objectId: !sessionId ? objectId : undefined,
        interactiveTimeoutSeconds: 90, idempotencyKey: crypto.randomUUID() },
      contextSearch: route.toString(), includeReasoning: showReasoning, preview: '', reasoning: '',
    }
    recovery.begin(saved)
    setPendingId(undefined)
    setPendingQuestion(prompt)
    setQuestion('')
    setWebSearch(false)
    setWebQuery('')
    setReceipt(null)
    setError('')
    await transmit(saved)
  }

  async function recoverQuestion() {
    const saved = recovery.pending.current
    if (!saved || recovery.checking || abortRef.current) return
    if (recovery.state === 'failed' || (streamPhase === 'failed' && recovery.state !== 'pending')) {
      if (failedRunId) { setAuditOpen(true); return }
      recovery.abandon()
      setPendingQuestion(''); setStreamPhase(''); setDraftText(''); setReasoningRaw('')
      setQuestion(saved.input.question); setWebQuery(saved.input.webSearchQuery ?? ''); setWebSearch(Boolean(saved.input.webSearchQuery))
      composerRef.current?.focus()
      return
    }
    const state = await recovery.read(saved, displayOfficial)
    if (state === 'missing' && recovery.pending.current === saved) await transmit(saved)
  }

  function newConversation() {
    setStarterBound(false)
    detachStream()
    recovery.abandon()
    setPendingId(undefined)
    setBusy(false)
    setWebSearch(false)
    setWebQuery('')
    setReceipt(null)
    setStreamPhase('')
    jumpToLatest()
    setHistoryOpen(false)
    setReceived(null)
    setAuditOpen(false)
    setParams(new URLSearchParams(), { replace: false })
    setQuestion('')
    setTarget('')
    setTargetLabel('')
    setPendingQuestion('')
    setFailedRunId(null)
    setDraftText('')
    setReasoningRaw('')
    setCompletedReasoning({})
    setError('')
    window.setTimeout(() => composerRef.current?.focus(), 0)
  }

  const isNewConversation = !sessionId && !pendingQuestion

  return <UiThemeProvider theme="light"><section className="qa-workspace ui-day" data-develop-scope>
    {isNewConversation && <DevelopingField className="qa-developing-field" />}
    <header className="qa-heading">
      <Button variant="ghost" className="qa-icon-button" onClick={() => setHistoryOpen(true)} aria-label={text('历史对话', 'Conversation history')}><History size={20} /></Button>
      <div className="qa-heading-title"><h1>{text('问答', 'Ask SecFusion')}</h1><span>SecFusion</span></div>
      <Button variant="ghost" className="qa-new-button" aria-label={text('新对话', 'New chat')} onClick={newConversation}><MessageSquarePlus size={18} /><span>{text('新对话', 'New chat')}</span></Button>
    </header>
    <main className={`qa-dialogue ${isNewConversation ? 'is-new' : 'has-conversation'}`}>
        <div className="qa-transcript" ref={transcriptRef} onWheel={() => { turnAnchor.current = null }} onTouchStart={() => { turnAnchor.current = null }} onPointerDown={() => { turnAnchor.current = null }} onKeyDown={event => { if (['ArrowUp', 'ArrowDown', 'PageUp', 'PageDown', 'Home', 'End', ' '].includes(event.key)) turnAnchor.current = null }} onScroll={event => { const node = event.currentTarget; if (node.scrollHeight - node.scrollTop - node.clientHeight < 48) followBottomRef.current = true
          else if (node.scrollTop < scrollTop.current - 1) followBottomRef.current = false
          scrollTop.current = node.scrollTop; setShowLatest(!followBottomRef.current) }}><div className="qa-transcript-content">
          {originPath && <div className="qa-origin"><Layers size={18} /><div><small>{originSpace === 'case' ? text('沿着这次调查继续', 'Continue this investigation') : text('从情报继续探索', 'Continue from intelligence')}</small><strong>{readerObjectText(params.get('originTitle') || params.get('targetLabel') || incidentOrigin || origin || '', language)}</strong></div><Link to={originPath}>{originSpace === 'case' ? text('返回调查', 'Back to investigation') : text('查看来源', 'Source')}</Link></div>}
          {history.hasNextPage && <button className="qa-load-more qa-load-turns" onClick={() => void history.fetchNextPage()} disabled={history.isFetchingNextPage}>{history.isFetchingNextPage ? text('正在恢复更早回合…', 'Restoring earlier turns…') : text('查看更早回合', 'Load earlier turns')}</button>}
          {history.isFetchNextPageError && <button className="qa-retry" onClick={() => void history.fetchNextPage()}>{text('重试恢复更早回合', 'Retry earlier turns')}</button>}
          {history.isLoading && <p className="qa-muted">{text('恢复完整会话…', 'Restoring conversation…')}</p>}
          {history.isError && <div className="qa-error">{text('无法读取这段会话。', 'Could not load this conversation.')}<button onClick={() => void history.refetch()}>{text('重试', 'Retry')}</button></div>}
          {isNewConversation && <div className="qa-welcome-intro"><h2 className="qa-welcome-title">{text('今天想了解什么？', 'What would you like to understand?')}</h2><p>{text('提一个你关心的安全问题，一起查资料、核对事实和出处。', 'Ask about a security question. I can find sources, connect the story, and keep the evidence behind each conclusion.')}</p></div>}

          {turns.map(turn => <ConversationTurn key={turn.turn_index} turn={turn} active={!failedRunId && focusTurn?.turn_index === turn.turn_index} sessionId={sessionId!} acceptedDraft={acceptedTurnDraft(accountId, sessionId!, turn.turn_index, turn.investigation_ref?.replace(/^case:/, ''))} reasoning={completedReasoning[`${sessionId}:${turn.turn_index}`] ?? null} onSelect={() => { setFailedRunId(null); setAuditOpen(true); const next = new URLSearchParams(params); next.set('turn', String(turn.turn_index)); setParams(next, { replace: true }) }} onEvidence={openEvidence} />)}
          {unarchived && <article className="qa-turn active" data-simple={immediateSimple || undefined} data-short-question={[...unarchived.question].length <= 4 || undefined}><QuestionBubble question={unarchived.question} /><div className="qa-answer"><div className="qa-answer-meta"><span>SecFusion</span></div>
            {unarchived.result.decision && <DecisionReport decision={unarchived.result.decision} onEvidence={openEvidence} dialogue question={unarchived.question} caseReport={immediateCase} isFollowUp={unarchived.result.turn_index > 1} />}
            <AcceptedTurnOutput draft={acceptedTurnDraft(accountId, unarchived.result.session_id, unarchived.result.turn_index, unarchived.result.investigation?.case_id)} hasDecision={Boolean(unarchived.result.decision)} reasoning={completedReasoning[`${unarchived.result.session_id}:${unarchived.result.turn_index}`]} onEvidence={openEvidence} />
            {!immediateSimple && unarchived.result.investigation && <Link to={`/investigations?case=${encodeURIComponent(unarchived.result.investigation.case_id)}`}>{text('打开调查', 'Open investigation')}</Link>}
          </div></article>}
          {pendingQuestion && !alreadyArchived && <div className="qa-turn qa-turn-pending" data-short-question={[...pendingQuestion].length <= 4 || undefined}><QuestionBubble question={pendingQuestion} /><StreamedDecisionDraft draft={draftText} reasoning={reasoningRaw} receipt={receipt} onEvidence={openEvidence} onRecover={() => void recoverQuestion()} receiptState={recovery.state} checking={recovery.checking} hasFailureRecord={Boolean(failedRunId)} reasoningOpen={reasoningOpen} onReasoningOpen={setReasoningOpen} phase={streamPhase} /></div>}
        </div></div>
        <div className="qa-compose">
          {showLatest && <button type="button" className="qa-jump-latest" onClick={jumpToLatest}>{text('回到最新回答', 'Jump to latest answer')} ↓</button>}
          <div className="qa-composer-card">
            {visibleTarget && <div className="qa-target-chip"><Layers size={13} /><span>{visibleTarget}</span>{!sessionId && <button type="button" onClick={() => { setStarterBound(false); setTarget(''); setTargetLabel('') }} aria-label={text('取消对象限定', 'Remove target scope')}><X size={13} /></button>}</div>}
            <label className="qa-question-input"><span className="qa-sr-only">{text('向 SecFusion 提问', 'Ask SecFusion')}</span><textarea ref={composerRef} value={question} onChange={event => { clearStarterSubject(); setQuestion(event.target.value) }} disabled={busy} rows={2} placeholder={text('问一个安全问题，或继续你的探索…', 'Ask a security question, or follow your curiosity…')} onKeyDown={event => { if (event.key === 'Enter' && !event.shiftKey && !event.nativeEvent.isComposing) { event.preventDefault(); void submit() } }} /></label>
            <div className="qa-composer-toolbar">
              <details className="qa-options"><summary><SlidersHorizontal size={15} />{text('选项', 'Options')}<ChevronRight size={12} /></summary>
                <div className="qa-options-panel"><h3>{text('回答选项', 'Answer options')}</h3><p>{text('根据你的问题，自动检索、核验或展开调查。', 'Your question guides retrieval, verification, or a deeper investigation.')}</p>
                  <label className="qa-reasoning-choice"><input type="checkbox" checked={showReasoning} onChange={event => setShowReasoning(event.target.checked)} disabled={busy} />{text('显示模型推理（如有）', 'Show model reasoning, if available')}</label>
                  {!sessionId && <label className="qa-target"><span>{text('限定对象（可选）', 'Focus on an object (optional)')}</span><Input value={visibleTarget} onChange={event => { setStarterBound(false); setTarget(event.target.value); setTargetLabel('') }} disabled={busy} placeholder={text('搜索对象或输入 CVE', 'Search an object or enter a CVE')} aria-label={text('查找调查对象', 'Find a question target')} /></label>}
                  {targetSearch.isFetching && <p role="status">{text('正在查找情报对象…', 'Finding objects…')}</p>}
                  {targetSearch.isError && <button className="qa-retry" onClick={() => void targetSearch.refetch()}>{text('重试对象检索', 'Retry target search')}</button>}
                  {targetSearch.data && !targetLabel && searchTarget === target.trim() && <div className="qa-target-results">{targetSearch.data.items.map(item => <button key={item.object_id} onClick={() => { setStarterBound(false); setTarget(`object:${item.object_id}`); setTargetLabel(item.label) }}><Layers size={16} /><span>{readerObjectText(item.label, language)}</span></button>)}{!targetSearch.data.items.length && <p>{text('未找到匹配对象。', 'No matching objects.')}</p>}</div>}
                  {webSearch && <label className="qa-query-override">{text('自定义搜索词（可选）', 'Custom search query (optional)')}<Input value={webQuery} disabled={busy} onChange={event => setWebQuery([...event.target.value].slice(0, 128).join(''))} placeholder={text('默认使用本轮问题的前 128 字', 'Defaults to the first 128 characters of this question')} /></label>}
                </div>
              </details>
              <button type="button" className="qa-web-choice" aria-pressed={webSearch} disabled={busy} onClick={() => setWebSearch(active => !active)}><Globe size={16} aria-hidden="true" />{text('联网搜索', 'Search the web')}</button>
              <span className="qa-composer-hint">{busy ? text('正在探索证据', 'Exploring the evidence') : text('Enter 发送 · Shift + Enter 换行', 'Enter to send · Shift + Enter for a new line')}</span>
              {busy ? <Button variant="ghost" className="qa-send qa-stop" onClick={() => abortRef.current?.abort()} aria-label={text('停止接收回答', 'Stop receiving answer')} title={text('停止接收回答', 'Stop receiving answer')}><Square size={15} fill="currentColor" /></Button> : <Button variant="ghost" className="qa-send" onClick={() => void submit()} disabled={!question.trim()} aria-label={text('发送问题', 'Send question')}><ArrowUp size={22} /></Button>}
            </div>
          </div>
          {error && <div className="qa-error" role="alert"><CircleHelp size={15} /><span>{error}</span>{failedRunId && <button onClick={() => setAuditOpen(true)}>{text('查看过程', 'View process')}</button>}{!busy && <button onClick={() => setHistoryOpen(true)}>{text('查看会话记录', 'View conversation history')}</button>}</div>}
        </div>
        {isNewConversation && <QuestionWelcome onSelect={(prompt, subject) => {
          setQuestion(prompt)
          if (subject) { setTarget(`object:${subject.object_id}`); setTargetLabel(subject.label); setStarterBound(true) }
          else clearStarterSubject()
          composerRef.current?.focus()
        }} />}
      </main>
      <QuestionDrawer open={historyOpen} onOpenChange={setHistoryOpen} title={text('历史对话', 'Conversation history')} description={text('从之前的问题继续探索。', 'Pick up where you left off.')} side="left">
        <QuestionHistory sessionId={sessionId} onSelect={() => setHistoryOpen(false)} onNew={newConversation} />
      </QuestionDrawer>
      <QuestionDrawer open={auditOpen} onOpenChange={setAuditOpen} title={text('运行过程', 'Behind the answer')} description={text('查看这个回合的证据、任务和上下文。', 'Evidence, tasks, and context for this turn.')} side="right">

      {auditOpen && <AuditRail turn={failedRunId ? null : focusTurn} failedRunId={failedRunId} tasks={auditTasks} taskLoading={taskQueries.some(query => query.isLoading)} taskReadFailed={taskQueries.some(query => query.isError)} onRetryTasks={() => taskQueries.forEach(query => { if (query.isError) void query.refetch() })} caseId={failedRunId ? null : caseId} caseStatus={caseDetail.data?.status} caseEvents={failedRunId ? [] : turnAuditEvents} caseActivityLoading={caseActivity.isLoading} caseActivityFailed={caseActivity.isError} onRetryActivity={() => void caseActivity.refetch()} streamConnected={streamConnected} onEvidence={openEvidence} /> }
      </QuestionDrawer>
    <AnimatePresence>{evidence && <EvidenceOverlay key={evidence.ref} evidenceRef={evidence.ref} citationNumber={evidence.number} searchSource={evidence.search} onClose={() => setEvidence(null)} />}</AnimatePresence>
  </section></UiThemeProvider>
}
