import assert from 'node:assert/strict'
import { mkdtemp, rm } from 'node:fs/promises'
import { resolve } from 'node:path'
import { test } from 'node:test'
import { pathToFileURL } from 'node:url'
import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { createElement as h } from 'react'
import { MemoryRouter } from 'react-router-dom'
import { renderToStaticMarkup } from 'react-dom/server'
import { build } from 'vite'

// Render the page components with the production TSX toolchain and a shared query cache.
const entryPoints = {
  presentation: 'src/lib/decisionPresentation.ts',
  streamApi: 'src/lib/api/investigations.ts',
  draft: 'src/lib/reportStreamReader.ts',
  search: 'src/lib/questionSources.ts',
  i18n: 'src/lib/i18n.tsx',
  chat: 'src/components/DecisionReport.tsx',
  report: 'src/components/investigations/InvestigationReport.tsx',
  audit: 'src/components/questions/AuditRail.tsx',
  turn: 'src/components/questions/ConversationTurn.tsx',
  welcome: 'src/components/questions/QuestionWelcome.tsx',
  auth: 'src/lib/auth.ts',
  taskSurface: 'src/components/agents/RuntimeSurfaces.tsx',
  taskPresentation: 'src/lib/taskPresentation.ts',
  streamDraft: 'src/components/questions/StreamedDecisionDraft.tsx',
}
const directory = await mkdtemp(resolve('node_modules/.decision-presentation-'))
const modules = {}
try {
  await build({
    configFile: false, logLevel: 'error',
    build: {
      ssr: true, outDir: directory,
      rolldownOptions: { input: entryPoints, output: { entryFileNames: '[name].mjs' } },
    },
  })
  for (const key of Object.keys(entryPoints)) {
    modules[key] = await import(pathToFileURL(resolve(directory, key + '.mjs')).href)
  }
} finally {
  await rm(directory, { recursive: true, force: true })
}

const { decisionEvidenceRefs, decisionOutcome } = modules.presentation
const a = 'evidence:github-link'
const b = 'document-chunk:old-chunk@old-revision'
const gap = '该版本的修复日期仍需公告确认。'
const base = {
  decision_id: 'retained', created_at: '2026-12-01T00:00:00Z', case_revision: 2,
  stop_reason: 'partial_evidence', answer: {}, assumptions: [], conflicts: [], unknowns: [gap],
  report_summary: { text: '公告确认了受影响版本。', evidence_refs: [b] },
  report_paragraphs: [{ text: '变更记录确认修复已经合入。', evidence_refs: [a] }],
  conclusions: [
    { type: 'fact', statement: '修复已经合入。', evidence_refs: [a] },
    { type: 'fact', statement: '已确认版本。', evidence_refs: [b] },
  ],
  citations: [
    { evidence_ref: a, source_ref: 'https://github.com/example/project' },
    { evidence_ref: b, source_ref: 'source:nvd-cves-2:advisory' },
  ],
}
const noEvidence = {
  ...base, report_summary: null, report_paragraphs: [], conclusions: [], citations: [],
}
const ignore = () => {}
function render(component, props, decision = base, investigation = null) {
  const client = new QueryClient()
  client.setQueryData(['question-turn-decision', decision.decision_id], decision)
  if(investigation) client.setQueryData(['question-case',investigation.case_id],investigation)
  return renderToStaticMarkup(h(QueryClientProvider, { client }, h(MemoryRouter, null,
    h(modules.i18n.I18nProvider, null, h(component, { onEvidence: ignore, ...props })))))
}
const chat = (decision) => render(modules.chat.DecisionReport, { decision, dialogue: true }, decision)
const report = (decision) => render(modules.report.InvestigationReport, {
  investigation: { goal: '版本核对', latest_decision: decision },
}, decision)

test('summary, paragraph, case and turn audit use one retained source order', () => {
  assert.deepEqual(decisionEvidenceRefs(base), [b, a])
  for (const html of [chat(base), report(base)]) {
    assert.ok(html.includes('data-evidence-ref="' + b + '"><span>[1]</span> NVD</button>'))
    assert.ok(html.includes('data-evidence-ref="' + a + '"><span>[2]</span> GitHub</button>'))
    assert.match(html, /已形成部分结论/)
    assert.doesNotMatch(html, /证据不足/)
  }
  const primaryBody = report(base).split('<details class="report-sources"')[0]
  assert.equal(primaryBody.split(gap).length - 1, 1)
  const audit = render(modules.audit.AuditRail, {
    turn: { turn_index: 1, decision_ref: base.decision_id }, tasks: [], caseEvents: [],
  })
  assert.ok(audit.includes('data-evidence-ref="' + b + '"'))
  assert.ok(audit.indexOf('data-evidence-ref="' + b + '"') < audit.indexOf('data-evidence-ref="' + a + '"'))
})

test('guidance, genuine gaps and unsupported partial answers keep their own disposition', () => {
  const guidance = { ...noEvidence, unknowns: [], stop_reason: 'methodology_guidance',
    answer: { answer: '可先按来源发布时间核对。' } }
  assert.match(chat(guidance), /qa-conversation-copy/)
  assert.doesNotMatch(chat(guidance), /研判坐标|打开完整报告|待核实/)
  assert.match(chat(guidance), /可先按来源发布时间核对。/)
  assert.doesNotMatch(chat(guidance), /证据不足/)
  for (const stop_reason of ['evidence_insufficient', 'partial_evidence']) {
    const missing = { ...noEvidence, stop_reason }
    assert.match(chat(missing), /证据不足/)
    assert.match(report(missing), /证据不足/)
    assert.match(report(missing), new RegExp(gap))
  }
  const checkedOnly = { ...noEvidence, citations: base.citations }
  assert.equal(decisionOutcome(checkedOnly), 'missing')
  assert.equal(decisionOutcome({ ...noEvidence, stop_reason: 'evidence_validation_failed' }), 'unverified')
  assert.equal(decisionOutcome({ ...noEvidence, stop_reason: 'no_bound_investigation_target' }), 'needs_target')
})

test('partial decisions lacking an editorial summary open with their first cited paragraph', () => {
  const decision = { ...base, report_summary: null, report_paragraphs: [
    { text: '该问题仍待进一步核验。', evidence_refs: [] },
    { text: '原厂已确认一个受影响版本。', evidence_refs: [b] },
  ] }
  for (const html of [chat(decision), report(decision)]) {
    assert.ok(html.indexOf('原厂已确认一个受影响版本。') < html.indexOf('该问题仍待进一步核验。'))
    assert.ok(html.includes('data-evidence-ref="' + b + '"><span>[1]</span> NVD</button>'))
  }
  assert.deepEqual(decisionEvidenceRefs(decision), [b, a])
})

test('archived decisions retain uncopied claims and distinct anchors on repeated text', () => {
  const legacy = { ...base, stop_reason: 'evidence_sufficient', report_summary: undefined, report_paragraphs: undefined }
  assert.deepEqual(decisionEvidenceRefs(legacy), [a, b])
  assert.match(chat(legacy), /修复已经合入。/)
  assert.match(report(legacy), /修复已经合入。/)
  const repeated = { ...base, report_paragraphs: [{ text: base.report_summary.text, evidence_refs: [a] }] }
  assert.match(chat(repeated), /aria-label="回答正文"/)
  assert.match(report(repeated), /class="report-paragraph"/)
})

test('open primary advisory need precedes an earlier sufficient decision and retains the audit', () => {
  const decision = { ...base, case_revision: 3, stop_reason: 'evidence_sufficient' }
  const need = { question: '公告是否明确指出修复版本？', purpose: 'verify_fix_release', required_source_roles: ['primary'] }
  const html = render(modules.report.InvestigationReport, {
    investigation: { revision: 4, goal: '核对厂商或维护者公告', latest_decision: decision, open_evidence_needs: [need] }, onOpenNeeds: ignore,
  }, decision)
  assert.match(html, /厂商或维护者的一手公告/)
  assert.ok(html.indexOf(need.question) < html.indexOf('历史报告'))
  assert.match(html, /调查修订 3/)
  assert.match(html, /class="report-audit"/)
  assert.match(html, /data-evidence-ref=/)
})

test('structured model fragments expose only narrative and retain escaped Unicode across arbitrary boundaries', () => {
  const reader = new modules.draft.ReportStreamReader()
  const action = { action: { answer_payload: { text:'private payload' }, report_summary: { text:'中文摘要' },
    report_paragraphs:[{text:'第一行\n第二行 "引用" \\ 路径'},{text:'中文摘要'}],
    citations:[{locator:{text:'metadata only'}}] } }
  const raw = JSON.stringify(action).replace('中文','\\u4e2d\\u6587')
  for (const character of raw) reader.push(character)
  assert.equal(reader.text(), '中文摘要\n\n第一行\n第二行 "引用" \\ 路径')
  const interrupted = new modules.draft.ReportStreamReader()
  interrupted.push('{"report_paragraphs":[{"text":"已收到一半')
  assert.equal(interrupted.text(),'已收到一半')
})

test('an explicit web query streams real receipts, split UTF-8 and a terminal Decision without waiting for socket close', async () => {
  const content = { evidence_ref:'web-result:first',source_ref:'https://example.org/advisory',
    title:'修复公告',url:'https://example.org/advisory',snippet:'搜索返回的简短说明。' }
  const receipt = {phase:'completed',source_count:1,sources:[content]}
  const result = {mode:'completed',session_id:'stream-test',turn_index:1,decision:{...base,answer:{web_search:receipt}}}
  const raw = ':keepalive\r\nevent:status\r\ndata:{"phase":"accepted","request_id":"test"}\r\n\r\n'
    + 'event:retrieval\rdata:'+JSON.stringify(receipt)+'\r\r'
    + 'event:model_delta\ndata:{"kind":"content",\ndata:"text":"中文"}\n\n'
    + 'event:result\ndata:'+JSON.stringify(result)+'\n\n'
  const bytes = new TextEncoder().encode(raw)
  const original = globalThis.fetch
  let canceled = false
  const events = []
  try {
    globalThis.fetch = async (_url,init) => {
      assert.equal(JSON.parse(init.body).web_search_query,'安全公告')
      assert.equal(JSON.parse(init.body).ui_locale,'zh')
      assert.ok(!Object.hasOwn(JSON.parse(init.body),'history'))
      const body = new ReadableStream({start(controller){for(const byte of bytes) controller.enqueue(Uint8Array.of(byte))},cancel(){canceled=true}})
      return new Response(body,{headers:{'Content-Type':'text/event-stream'}})
    }
    const saved=await modules.streamApi.streamQuestion({question:'请查阅公开公告',webSearchQuery:'安全公告',uiLocale:'zh'},{includeReasoning:false,onEvent:e=>events.push(e)})
    assert.equal(saved.session_id,'stream-test')
    assert.deepEqual(events.map(e=>e.event),['status','retrieval','model_delta','result'])
    assert.equal(events[1].receipt.sources[0].title,content.title)
    assert.equal(events[2].text,'中文')
    assert.equal(canceled,true)
  } finally {globalThis.fetch=original}
  const saved = {...base,answer:{web_search:receipt},citations:[{evidence_ref:content.evidence_ref,source_ref:content.url,locator:{}}]}
  assert.match(chat(saved),/搜索摘要 · 1 条/)
  assert.match(chat(saved),/修复公告/)
  const invalid=modules.search.searchReceipt({...receipt,sources:[content,content,{...content,evidence_ref:'web-result:bad',url:'http://example.org'}]})
  assert.equal(invalid.sources.length,1)
  const archival=modules.search.decisionSearchReceipt({...saved,answer:{},citations:[{evidence_ref:content.evidence_ref,source_ref:content.url,locator:content}]})
  assert.equal(archival.sources[0].snippet,content.snippet)
  const previousAnalysis={...saved,answer:{web_analysis:{origin:'prior_decision',model_status:'succeeded',same_receipt_recheck:true}},citations:[{evidence_ref:content.evidence_ref,source_ref:content.url,locator:content}]}
  assert.equal(modules.search.decisionSearchReceipt(previousAnalysis).sources[0].fromPrevious,true)
  assert.match(chat(previousAnalysis),/上轮留存的来源/)
  assert.doesNotMatch(chat(previousAnalysis),/same_receipt_recheck|model_status|正在搜索/)
})

test('transport interruptions replay the original key and terminal errors release it for an explicit retry', async () => {
  const original = globalThis.fetch
  const keys = []
  const frames = [
    'event:status\ndata:{"phase":"accepted"}\n\n',
    'event:error\ndata:{"code":"question_failed"}\n\n',
    'event:result\ndata:{"session_id":"retry","turn_index":1,"mode":"completed"}\n\n',
  ]
  try {
    globalThis.fetch = async (_url,init) => {
      keys.push(init.headers['Idempotency-Key'])
      assert.ok(!Object.hasOwn(JSON.parse(init.body),'web_search_query'))
      return new Response(frames.shift(),{headers:{'Content-Type':'text/event-stream'}})
    }
    const request = () => modules.streamApi.streamQuestion({question:'retry replay fixture'}, {includeReasoning:false,onEvent:()=>{}})
    await assert.rejects(request(),/without a result/)
    await assert.rejects(request(),e=>e.code==='question_failed')
    assert.equal((await request()).session_id,'retry')
    assert.equal(keys[0],keys[1])
    assert.notEqual(keys[1],keys[2])
  } finally { globalThis.fetch=original }
})

test('new questions, greetings and the old unbound English system prompt display one conversational response', () => {
  const old = 'The available evidence does not identify an investigation target for this question. Please provide a specific event name, source link, or CVE ID.'
  const plain = sentence => ({...noEvidence, answer:{status:'insufficient_evidence'}, report_paragraphs:[{text:sentence,evidence_refs:[]}], unknowns:[sentence]})
  const legacy = chat({...plain(old),stop_reason:'no_bound_investigation_target'})
  assert.doesNotMatch(legacy,/The available evidence|待核实|研判坐标|完整报告|decision-outcome|查看结构化结论/)
  assert.equal(legacy.split('你想了解哪一项安全问题').length-1,1)
  for (const kind of ['clarification_needed','conversation_acknowledgement','methodology_guidance']) {
    const html=chat({...plain('请告诉我想了解的主题。'),stop_reason:kind})
    assert.equal(html.split('请告诉我想了解的主题。').length-1,1)
    assert.doesNotMatch(html,/证据不足|待核实|完整报告|研判坐标/)
  }
  const oldSource={title:'官方多轮指南',url:'https://example.org/guide',evidence_ref:'web-result:retained'}
  const recalled=chat({...plain('官方多轮指南  https://example.org/guide'),stop_reason:'conversation_sources', answer:{conversation_sources:{decision_ref:'prior',sources:[oldSource]}}})
  assert.match(recalled,/href="https:\/\/example.org\/guide"/)
  assert.doesNotMatch(recalled,/本次联网|联网搜索没有返回|qa-search-sources/)
  const english='The vendor lists build 2.4.1 as the first fixed version.'
  const genuine=chat({...base,report_summary:{text:english,evidence_refs:[b]}})
  assert.ok(genuine.includes(english))
  assert.match(genuine,/打开完整报告/)
  assert.match(genuine,/data-evidence-ref=/)
})

const oldStage = {...base,decision_id:'stage-one'}
const priorCase = {case_id:'prior',status:'waiting',goal:'核实已公开的修复说明',confirmed_findings:[{proposition:'已确认版本'}],unknowns:[],conflicts:[],open_evidence_needs:[{description:'厂商说明'}],latest_decision:oldStage}
const sessionTurn = (decision,question,options={}) => ({turn_index:2,request_id:'req',question,task_kind:'retrieve',context_id:'context:previous',decision_ref:decision?.decision_id??null,investigation_ref:'case:prior',target_object_ids:[],knowledge_revision:2,created_at:base.created_at,...options})
function showTurn(decision,question,investigation=priorCase){
  const turn=sessionTurn(decision,question)
  return render(modules.turn.ConversationTurn,{turn,sessionId:'regression',active:true,onSelect:ignore,reasoning:null},decision??base,investigation)
}
test('a social turn renders its own saved reply after a staged investigation, including prior payload shapes',()=>{
  const cases=[
    ['你还好吗',{reply:'我很好，谢谢关心。',intent:'greeting'},'我很好，谢谢关心。'],
    ['晚安',{response:{message:'晚安。',response_type:'small_talk'}},'晚安。'],
    ['你好',{answer:{reply:'你好，需要帮忙吗？',intent:{name:'greeting'}}},'你好，需要帮忙吗？'],
    ['你还好吗？',{message:'谢谢关心，我在。'},'谢谢关心，我在。'],
    ['谢谢',{answer:'不客气。',type:'gratitude'},'不客气。'],
    ['你好',{message:JSON.stringify({reply:'你好，欢迎回来。',trace:'must-never-render'}),intent:'greeting'},'你好，欢迎回来。'],
    ['还好吗',{message:{role:'assistant',content:[{type:'text',text:'我在，欢迎继续。'},{type:'tool_use',input:'must-never-render'}]},intent:'greeting'},'我在，欢迎继续。'],
    ['如何核对来源？',{reply:'可以先核对发布者与公告日期。',response_type:'general_guidance'},'可以先核对发布者与公告日期。'],
  ]
  for(const [question,answer,reply] of cases){
    const d={...noEvidence,unknowns:[],decision_id:'greet',stop_reason:'complete',answer:{...answer,web_selection_status:'not_requested',future_internal_metric:'must-never-render'}}
    for(const html of [showTurn(d,question),render(modules.chat.DecisionReport,{decision:d,dialogue:true,question},d)]){
      assert.ok(html.includes(reply))
      assert.equal(html.split(reply).length-1,1)
      assert.doesNotMatch(html,/查看过程|证据检索|打开完整报告|关联调查|研判坐标|关键字段|web_selection|must-never-render|greeting|not_requested|response_type/)
    }
    assert.doesNotMatch(showTurn(d,question,{...priorCase,latest_decision:d}),/关联调查|研判坐标|打开完整报告/)
  }
  const toolOnly={...noEvidence,unknowns:[],answer:{intent:'greeting',message:{role:'tool',text:'must-never-render'}}}
  assert.doesNotMatch(showTurn(toolOnly,'你好'),/must-never-render|研判坐标|打开完整报告/)
  const first=showTurn(oldStage,'此前调查到了什么？')
  assert.match(first,/已形成部分结论/)
  assert.equal((first.match(/\/report\.html/g)??[]).length,1)
  assert.doesNotMatch(first,/打开调查报告/)
  assert.match(first,/查看关联调查/)
})
test('only known business fields and their supported values reach the reader, including expanded sections',()=>{
  const d={...base,answer:{severity:'HIGH',cvss:{baseScore:8.8,vector:'CVSS:3.1/AV:N',trace:'do-not-expose'},known_exploited:false,
    web_selection_status:'not_requested',web_synthesis:'no_supported_excerpt',intent:'retrieve',unknown_v3_metric:{secret:'do-not-expose'}}}
  for(const html of [chat(d),render(modules.chat.DecisionReport,{decision:d},d)]){
    assert.match(html,/严重程度/)
    assert.match(html,/>高</)
    assert.match(html,/8.8/)
    assert.match(html,/已知利用记录/)
    assert.doesNotMatch(html,/web_selection|not_requested|no_supported_excerpt|do-not-expose|unknown_v3_metric|web_synthesis/)
  }
  const internal={...d,answer:{web_selection_status:'not_requested',web_synthesis:'no_supported_excerpt',trace:'internal'}}
  assert.doesNotMatch(chat(internal),/关键字段|研判坐标|not_requested|no_supported_excerpt/)
  const genuine={...d,answer:{...d.answer,intent:'greeting'}}
  assert.match(showTurn(genuine,'你好，请核对实际版本。'),/data-evidence-ref=/)
})
test('gaps, ungrounded search and case-only activity retain their specific actions',()=>{
  const gapDecision={...noEvidence,stop_reason:'evidence_insufficient',unknowns:[gap],answer:{web_synthesis:'no_supported_excerpt',web_search:{phase:'unavailable',sources:[]}},citations:base.citations}
  const withRefs=chat(gapDecision)
  assert.equal((withRefs.match(/decision-report-sources/g)??[]).length,1)
  assert.match(withRefs,new RegExp(gap))
  assert.doesNotMatch(withRefs,/研判坐标|打开完整报告|no_supported_excerpt|关键字段/)
  assert.match(chat({...gapDecision,citations:[]}),/本次联网搜索暂不可用/)
  const active=showTurn(null,'调查修复情况',{...priorCase,status:'active',latest_decision:null})
  assert.match(active,/正在收集与核验证据/)
  assert.match(active,/查看调查进展/)
  const closed=showTurn(null,'调查修复情况',{...priorCase,status:'resolved'})
  assert.equal((closed.match(/打开调查报告/g)??[]).length,1)
  assert.doesNotMatch(closed,/打开完整报告/)
})

const taskBase={run_id:'task-retained',request_id:'request',task_kind:'investigate_relation',case_id:'case-one',session_id:'session-one',target_refs:['object:ref'],target_label:'一篇仅作为关联对象的论文',goal:'核对这份公开公告支持的修复范围。',role_id:'PlannerRole',role_version:'1',parent_run_id:null,predecessor_run_id:null,status:'failed',stop_reason:'unexpected_runtime_error:ModelProviderMalformedOutputError',result_available:false,event_count:0,last_event_at:null,created_at:base.created_at,updated_at:base.created_at}
const taskEvent=(event_type,seq)=>({event_id:'ev'+seq,seq,event_type,detail_code:null,producer:'worker',emitted_at:base.created_at})
const taskEvents=['TaskCreated','TaskStarted','EvidenceFound','ContextUpdated','EvidenceFound','ContextUpdated','TaskFailed'].map(taskEvent)
const model=(status,ordinal,failure_code)=>({model_attempt_id:'a'+ordinal,status,ordinal,failure_code,purpose:'investigation_planner',started_at:base.created_at})
const taskDetail=(override={},attempts=[])=>({task:{...taskBase,...override},parent:null,predecessor:null,children:[],events:taskEvents,perceptions:[{perception_event_id:'per-1',operation:'search',query_text:null,target_object_id:null,operators:[],failure_class:null,evidence_refs:['retained:A','retained:A'],status:'succeeded',started_at:base.created_at,finished_at:base.created_at}],capabilities:[],budget:null,prompt_assemblies:[],model_attempts:attempts,context:null})
test('task detail leads with the actual question, distinguishes retained material and only reports grounded failures',()=>{
  const attempts=[model('succeeded',1,null),model('succeeded',2,null),model('failed',3,'invalid_json')]
  const details=taskDetail({},attempts)
  const page=render(modules.taskSurface.TaskDossier,{detail:details,onSkillSelect:ignore,onTaskSelect:ignore})
  assert.match(page,/<h1>核对这份公开公告支持的修复范围。<\/h1>/)
  assert.match(page,/停止原因/)
  assert.match(page,/结构化计划/)
  assert.match(page,/无法解析为 JSON/)
  assert.match(page,/成功 2 · 失败 1/)
  assert.match(page,/留存证据引用/)
  assert.doesNotMatch(page,/证据不足|unexpected_runtime_error|invalid_json/)
  assert.ok(page.indexOf('结构化计划')<page.indexOf('一篇仅作为关联对象的论文'))
  assert.match(page,/<summary>关联对象<\/summary>/)
  const groups=modules.taskPresentation.taskEventStages(taskEvents)
  assert.deepEqual(groups.map(g=>[g.phase,g.events.length]),[['outcome',1],['evidence',4],['start',2]])
  assert.equal(groups.flatMap(g=>g.events).length,taskEvents.length)
  for(const [status,code,expected] of [
    ['failed','planner_invalid_output','结构化计划'],['failed','planner_output_limit','输出长度上限'],
    ['waiting_dependency','planner_timeout','等待时限'],['blocked','planner_rate_limited','限流'],
    ['failed','planner_provider_unavailable','模型服务'],['failed','source_unavailable','来源暂时不可达'],
    ['failed','state_patch_rejected','证据核验'],['blocked','deadline_reached','执行时限'],['timed_out',null,'执行时限'],
    ['failed',null,'没有载明具体停止原因'],['canceled',null,'任务已取消'],['completed',null,'任务已完成'],
    ['waiting_input',null,'等待补充信息'],['waiting_dependency',null,'前置任务'],
  ]){
    const view=modules.taskPresentation.taskDetailPresentation(taskDetail({status,stop_reason:code,result_available:status==='completed'}),(zh)=>zh)
    assert.ok(view.reason.includes(expected),status+': '+view.reason)
    assert.equal(view.evidenceRefs,1)
  }
})

test('welcome starters keep the source title and exact object separate from their question action', () => {
  const client = new QueryClient()
  const label = '[Security] A very long retained pull request title'
  client.setQueryData(['intelligence-preferences'], { target_objects: [{ object_id: 'repo-id', label: '关注项目' }], keywords: [] })
  client.setQueryData(['intelligence-recommendations', 3], { items: [{ object_id: 'pr-id', label, object_type: 'PullRequest', evidence: [], reasons: [] }] })
  const html = renderToStaticMarkup(h(QueryClientProvider, { client }, h(MemoryRouter, null,
    h(modules.i18n.I18nProvider, null, h(modules.auth.AuthContext.Provider, { value: { authenticated: true } }, h(modules.welcome.QuestionWelcome, { onSelect() {} }))))))
  assert.match(html, /核对这条情报的依据/)
  assert.ok(html.includes(label))
  assert.ok(html.includes('href="/intelligence?object=pr-id"'))
  assert.ok(html.includes('href="/intelligence?object=repo-id"'))
})

test('stopped and disconnected turns have one local status, one action, and a closed unverified draft',()=>{
  const content='正在核验的片段。'.repeat(25)
  const common={draft:content,reasoning:'分析尚未归档。',reasoningOpen:false,onReasoningOpen:ignore,receipt:null,onEvidence:ignore,onRecover:ignore,checking:false,hasFailureRecord:false}
  for(const [phase,receiptState,status,action] of [
    ['stopped','missing','已停止接收','重试这次提问'],['interrupted','pending','回答连接中断','恢复回答'],
    ['interrupted','unavailable','回答连接中断','恢复回答'],['failed','failed','本次执行未完成','编辑提问'],
  ]){
    const html=render(modules.streamDraft.StreamedDecisionDraft,{...common,phase,receiptState})
    assert.equal((html.match(/role="status"/g)??[]).length,1)
    assert.equal((html.match(/<button/g)??[]).length,1)
    assert.ok(html.includes(status) && html.includes(action))
    assert.match(html,/<details class="qa-interrupted-draft"><summary>未核验草稿<\/summary>/)
    assert.equal(html.split(content).length-1,1)
    assert.doesNotMatch(html,/qa-error|role="alert"|qa-caret/)
  }
  const active=render(modules.streamDraft.StreamedDecisionDraft,{...common,phase:'accepted',receiptState:'unread'})
  assert.match(active,/正在生成回答/)
  assert.doesNotMatch(active,/qa-interrupted-draft/)
})
test('question receipt requests carry the original key in a private read with no question body', async()=>{
  const original=globalThis.fetch
  const key='owned-recovery-key'
  try{
    const responses=[new Response(JSON.stringify({status:'pending',result:null})),new Response(JSON.stringify({status:'completed',result:{mode:'completed',session_id:'known',turn_index:1}})),new Response(null,{status:404}),new Response('server unavailable',{status:503})]
    globalThis.fetch=async(url,init)=>{
      assert.equal(url,'/api/v1/questions/receipt')
      assert.equal(init.method??'GET','GET')
      assert.equal(init.headers['Idempotency-Key'],key)
      assert.equal(init.cache,'no-store');assert.equal(init.body,undefined)
      return responses.shift()
    }
    assert.equal((await modules.streamApi.getQuestionReceipt(key)).status,'pending')
    assert.equal((await modules.streamApi.getQuestionReceipt(key)).result.session_id,'known')
    assert.equal(await modules.streamApi.getQuestionReceipt(key),null)
    await assert.rejects(modules.streamApi.getQuestionReceipt(key),/503/)
  }finally{globalThis.fetch=original}
})
