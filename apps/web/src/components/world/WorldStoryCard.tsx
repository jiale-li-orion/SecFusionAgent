import { retainedStoryTitle } from '../../lib/retainedTitle'
import { useState } from 'react'
import type { WorldStory } from '../../lib/api/world'
import { Button } from '../ui/button'
import { ActionIndicator } from '../ui/action-indicator'
import { useI18n } from '../../lib/i18n'

export function WorldStoryCard({ story, onOpen, onInvestigate }: { story: WorldStory; onOpen: (story: WorldStory) => void; onInvestigate: (story: WorldStory) => void }) {
  const { text, language } = useI18n()
  const [expanded, setExpanded] = useState(false)
  const canOpen = Boolean(story.object_id || story.incident_id || (story.kind === 'HotVulnerability' && story.facts.cve_id))
  const time = (value: string) => new Date(value).toLocaleString(language === 'zh' ? 'zh-CN' : 'en-US', { month: 'short', day: 'numeric', hour: '2-digit', minute: '2-digit' })
  const published = story.published_at || story.published_date || story.observed_at
  const timeLabel = story.published_at || story.published_date ? text('发布', 'Published') : story.facts.historical_backfill ? text('入库', 'Retained') : text('发现', 'Observed')
  const source = story.source_name?.split(' · ')[0] ?? story.source_id ?? text('世界动态', 'World signal')
  return <article className="world-story-card" data-long={retainedStoryTitle(story).length > 90}>
    <h2>{retainedStoryTitle(story)}</h2>
    <div className="world-story-source">
      <strong>{source}</strong>
      <span>{timeLabel} <time dateTime={published}>{story.published_at || !story.published_date ? time(published) : story.published_date}</time></span>
      {story.kind === 'IncidentCandidate' && <span>{text('事件候选', 'Candidate')}</span>}
      {story.kind === 'HotVulnerability' && <span>{text('热区记录', 'Hot record')}</span>}
    </div>
    {story.excerpt && <p className="world-story-excerpt" data-expanded={expanded}>{story.excerpt}</p>}
    <div className="world-story-actions">
      {canOpen ? <Button onClick={() => onOpen(story)}>{text('打开档案', 'Open dossier')}</Button>
        : story.external_ref && <Button asChild><a href={story.external_ref} target="_blank" rel="noreferrer">{text('查看原始来源', 'View original source')}</a></Button>}
    </div>
    <button className="world-detail-toggle" aria-expanded={expanded} onClick={() => setExpanded(value => !value)}>{text('材料与证据详情', 'Material & evidence details')}<ActionIndicator /></button>
    {expanded && <div className="world-story-details">
      {typeof story.facts.editorial_angle === 'string' && <p>{story.facts.editorial_angle}</p>}
      {story.kind === 'IncidentCandidate' && <p>{text('这个信号仍在关联与核验，尚未形成正式事件。', 'This signal is being correlated and verified; it is not a durable incident.')}</p>}
      {story.kind === 'HotVulnerability' && <p>{text('热区记录来自当前缓存。', 'This record comes from the current hot cache.')}</p>}
      {canOpen && <div className="world-story-secondary">
        {story.external_ref && <a href={story.external_ref} target="_blank" rel="noreferrer">{text('阅读完整原文', 'Read full source')}</a>}
        <Button variant="ghost" size="sm" onClick={() => onInvestigate(story)}>{story.incident_id && !story.object_id ? text('检索证据', 'Search evidence') : text('继续调查', 'Investigate')}</Button>
      </div>}
      <details><summary>{text('技术坐标', 'Technical coordinates')}</summary><pre>{JSON.stringify({ evidence: story.evidence, facts: story.facts, observed_at: story.observed_at, happened_at: story.happened_at }, null, 2)}</pre></details>
    </div>}
  </article>
}
