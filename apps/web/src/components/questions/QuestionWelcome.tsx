import { useQuery } from '@tanstack/react-query'
import { Link } from 'react-router-dom'
import { getIntelligencePreferences, getIntelligenceRecommendations } from '../../lib/api/recommendations'
import { useAuth } from '../../lib/auth'
import { useI18n } from '../../lib/i18n'

type Subject = { object_id: string; label: string }
type Starter = { action: string; prompt: string; subject?: Subject; caption?: string }

export function QuestionWelcome({ onSelect }: { onSelect: (prompt: string, subject?: Subject) => void }) {
  const { text } = useI18n()
  const { authenticated } = useAuth()
  const preferences = useQuery({ queryKey: ['intelligence-preferences'], queryFn: getIntelligencePreferences, enabled: authenticated, retry: false, staleTime: 60_000 })
  const recommendations = useQuery({ queryKey: ['intelligence-recommendations', 3], queryFn: () => getIntelligenceRecommendations(3), enabled: authenticated, retry: false, staleTime: 60_000 })
  const followed = preferences.data?.target_objects[0]
  const keyword = preferences.data?.keywords[0]
  const recommended = recommendations.data?.items.find(item => item.object_id !== followed?.object_id && isSecurityQuestion(item.object_type, item.label))
  const starters: Starter[] = [
    followed ? {
      action: text(`${followed.label} 最近有哪些安全问题？`, `What recent security issues affect ${followed.label}?`),
      prompt: text(`${followed.label} 最近有哪些安全问题？请列出已确认的变化及其来源。`, `What recent security issues affect ${followed.label}? Include confirmed changes and sources.`),
      subject: followed, caption: text('已关注', 'Following'),
    } : keyword ? {
      action: text(`${keyword} 最近有哪些变化？`, `What changed in ${keyword}?`),
      prompt: text(`最近有哪些与 ${keyword} 相关的安全动态值得关注？`, `Which recent security developments related to ${keyword} deserve attention?`),
    } : {
      action: text('最近有哪些安全事件？', 'Which recent security incidents matter?'),
      prompt: text('最近有哪些安全事件值得关注？请整理事件经过和可靠来源。', 'Which recent security incidents deserve attention? Include reliable sources.'),
    },
    recommended ? {
      action: text('核对这条情报的依据', 'Check the evidence for this item'),
      prompt: text(`关于「${recommended.label}」，有哪些已确认的事实和仍待核实的问题？`, `What is confirmed about “${recommended.label}”, and what remains open?`),
      subject: recommended, caption: text('来源', 'Source'),
    } : {
      action: text('如何核查一条安全公告？', 'How can I verify an advisory?'),
      prompt: text('核对一条安全公告时，应该如何辨别原始来源和已确认的事实？', 'How do I identify the original source and confirmed facts in a security advisory?'),
    },
    {
      action: text('如何确认漏洞已修复？', 'How can I verify a fix?'),
      prompt: text('评估一个漏洞是否已经修复时，应该核对哪些版本、补丁和证据？', 'Which versions, patches and evidence should I check to verify a fix?'),
    },
  ]
  return <section className="qa-welcome-starters" aria-labelledby="qa-starter-heading">
    <header><h3 id="qa-starter-heading">{(followed || keyword ? text('从你的关注开始', 'From your interests') : text('试着问我', 'Try asking'))}</h3>
      {authenticated && <Link to="/workspace/profile">{text('调整兴趣', 'Manage interests')}</Link>}
    </header>
    <ul>{starters.map(starter => <li key={starter.action}>
      <button type="button" className="qa-starter-item" onClick={() => onSelect(starter.prompt, starter.subject)}>{starter.action}</button>
      {starter.subject && <div className="qa-starter-source"><span>{starter.caption}</span><Link title={starter.subject.label} to={`/intelligence?object=${encodeURIComponent(starter.subject.object_id)}`}>{starter.subject.label}</Link></div>}
    </li>)}</ul>
  </section>
}

function isSecurityQuestion(type: string, title: string) {
  return type === 'Vulnerability' || type === 'Incident' || /CVE-|安全|漏洞|攻击|入侵|威胁|风险|防护|恶意|钓鱼|security|cyber|vulnerab|attack|intrusion|threat|exploit|malware|breach|phishing|incident/i.test(title)
}
