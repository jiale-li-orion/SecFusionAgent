import { useEffect, useMemo, useState } from 'react'
import { useQuery, useQueryClient } from '@tanstack/react-query'
import { useSearchParams } from 'react-router-dom'
import type { LibraryFacet } from '../../lib/api/library'
import type { WorldStory } from '../../lib/api/world'
import { materialPageQuery, rememberMaterialSnapshot, trimMaterialPages } from '../../lib/materialPageQuery'
import { materialLibraryDate } from '../../lib/libraryPresentation'
import { materialDirectoryGroups, LIBRARY_PAGE_SIZE } from '../../lib/materialLibraryPresentation'
import { retainedStoryTitle } from '../../lib/retainedTitle'
import { useI18n } from '../../lib/i18n'
import { Button } from '../ui/button'
import { ChevronLeft, ChevronRight, SlidersHorizontal } from '../ui/icons'
import { SourceIdentity } from '../ui/source-identity'
import { dateLabel } from './feedPresentation'
import './library-explorers.css'
import './material-directory.css'

export function MaterialLibrary({ onSelect }: { onSelect: (story: WorldStory) => void }) {
  const { text } = useI18n()
  const [params, setParams] = useSearchParams()
  const category = params.get('category') ?? ''
  const source = params.get('librarySource') ?? ''
  const subject = params.get('subject') ?? ''
  const query = params.get('libraryQuery') ?? ''
  const rawOffset = Number(params.get('libraryOffset') ?? 0)
  const offset = Number.isInteger(rawOffset) && rawOffset >= 0 && rawOffset <= 1_000_000 ? rawOffset : 0
  const asOf = params.get('libraryAsOf') ?? undefined
  const [filtersOpen, setFiltersOpen] = useState(false)
  const [selectedTheme, setSelectedTheme] = useState('')
  const client = useQueryClient()
  const filters = { category, source, subject, query }
  const library = useQuery(materialPageQuery(filters, offset, asOf))
  useEffect(() => {
    if (library.dataUpdatedAt) trimMaterialPages(client)
  }, [client, library.dataUpdatedAt])
  const data = library.data
  const clusters = useMemo(() => materialDirectoryGroups(data?.items ?? [], data?.subjects ?? []), [data])
  const selected = clusters.find(group => group.id === selectedTheme)
  const items = selected?.items ?? data?.items ?? []
  const active = [category, source, subject, query].filter(Boolean)
  const pages = Math.ceil((data?.total ?? 0) / LIBRARY_PAGE_SIZE)

  function filter(key: string, value: string) {
    setSelectedTheme('')
    setParams(current => {
      const next = new URLSearchParams(current)
      next.delete('libraryOffset')
      next.delete('libraryAsOf')
      if (value) next.set(key, value)
      else next.delete(key)
      return next
    })
  }
  function clearFilters() {
    setSelectedTheme('')
    setParams({ channel: 'library' })
  }
  function page(nextOffset: number) {
    if (!data) return
    if (!asOf) rememberMaterialSnapshot(client, filters, data, library.dataUpdatedAt)
    setSelectedTheme('')
    setParams(current => {
      const next = new URLSearchParams(current)
      next.set('libraryOffset', String(nextOffset))
      if (data?.as_of) next.set('libraryAsOf', data.as_of)
      return next
    })
  }

  return <section className="material-library" aria-label={text('公开资料库', 'Public material library')}>
    <header className="library-directory-heading library-result-heading">
      <h2>{text('公开资料库', 'Public material library')}</h2>
      {data && <span>{active.length
        ? text(`匹配 ${data.total.toLocaleString()} 份 · 全库 ${data.corpus_total.toLocaleString()} 份`, `${data.total.toLocaleString()} matches · ${data.corpus_total.toLocaleString()} in the library`)
        : text(`${data.corpus_total.toLocaleString()} 份资料`, `${data.corpus_total.toLocaleString()} materials`)}
      </span>}
    </header>

    <div className="library-toolbar">
      <div className="library-group">
        {clusters.length > 1 && <label>
          <span>{text('本页分组', 'Page groups')}</span>
          <select id="library-page-cluster" value={selected?.id ?? ''} onChange={event => setSelectedTheme(event.target.value)}>
            <option value="">{text('全部资料', 'All materials')}</option>
            {clusters.map(group => <option key={group.id} value={group.id}>{text(group.zh, group.en)} · {group.items.length}</option>)}
          </select>
        </label>}
        {clusters.length === 1 && <span className="library-group-label">{text(clusters[0].zh, clusters[0].en)}</span>}
      </div>
      <div className="library-toolbar-actions">
        <button className="library-filter-toggle" type="button" aria-expanded={filtersOpen} aria-controls="library-filters" onClick={() => setFiltersOpen(!filtersOpen)}>
          <SlidersHorizontal size={17}/>{text('筛选', 'Filters')}{active.length > 0 && <span>({active.length})</span>}
        </button>
        {active.length > 0 && <button type="button" className="library-filter-clear" onClick={clearFilters}>{text('清除筛选', 'Clear filters')}</button>}
        {data && pages > 1 && <nav className="library-corpus-pagination" aria-label={text('资料分页', 'Material pages')}>
          <button aria-label={text('上一页资料', 'Previous materials')} disabled={!offset || library.isFetching} onClick={() => page(Math.max(0, offset - LIBRARY_PAGE_SIZE))}><ChevronLeft size={16}/></button>
          <span>{Math.floor(offset / LIBRARY_PAGE_SIZE) + 1} / {pages}</span>
          <button aria-label={text('下一页资料', 'Next materials')} disabled={data.next_offset === null || library.isFetching} onClick={() => { if (data.next_offset !== null) page(data.next_offset) }}><ChevronRight size={16}/></button>
        </nav>}
      </div>
    </div>

    {filtersOpen && <div className="library-filters" id="library-filters">
      <div className="library-filter-fields">
        <FacetSelect label={text('资料类型', 'Material type')} empty={text('全部类型', 'All types')} value={category} facets={data?.categories} onChange={value => filter('category', value)}/>
        <FacetSelect label={text('资料来源', 'Material source')} empty={text('全部来源', 'All sources')} value={source} facets={data?.sources} onChange={value => filter('librarySource', value)}/>
        <FacetSelect label={text('细分主题', 'Subject')} empty={text('全部主题', 'All subjects')} value={subject} facets={data?.subjects} onChange={value => filter('subject', value)}/>
        <LibrarySearch key={query} query={query} onSearch={value => filter('libraryQuery', value)}/>
      </div>
      <details className="library-directory-method"><summary>{text('主题与分组说明', 'About subjects and groups')}</summary>
        <p>{text('主题按标题与正文片段匹配，覆盖全库且可交叉归类。分组按本页最多 48 份资料的内容相似度生成。', 'Subjects match titles and passages across the library and may overlap. Groups compare content across up to 48 materials on the current page.')}</p>
      </details>
    </div>}

    {library.isPending && <p className="library-empty library-loading" role="status">{text('正在读取资料库…', 'Loading the material library…')}</p>}
    {library.isError && <p role="alert" className="library-notice">{text('资料暂时无法读取。', 'Material could not be loaded.')}<Button variant="ghost" onClick={() => void library.refetch()}>{text('重试', 'Retry')}</Button></p>}
    {data && !items.length && <p className="library-empty">{text('没有符合这些条件的资料。', 'No materials match these filters.')}</p>}
    {items.length > 0 && <ul className="material-reading" aria-label={text('资料目录', 'Materials')}>
      {items.map(story => <li key={story.story_id}><MaterialRow story={story} onSelect={onSelect}/></li>)}
    </ul>}
  </section>
}

function MaterialRow({ story, onSelect }: { story: WorldStory; onSelect: (story: WorldStory) => void }) {
  const { text, language } = useI18n()
  const title = retainedStoryTitle(story)
  const date = materialLibraryDate(story)
  // A recovered cover consists only of the title, publication month and publisher.
  const excerpt = title === story.headline ? story.excerpt : null
  return <article className="material-article">
    <div className="material-entry-copy">
      <h3><button type="button" onClick={() => onSelect(story)}>{title}</button></h3>
      {excerpt && <p>{excerpt}</p>}
    </div>
    <div className="material-entry-source">
      <SourceIdentity source={story.source_name ?? story.source_id} url={story.external_ref}/>
      {date.value && <span>{date.published ? text('发布', 'Published') : text('发现', 'Observed')} · <time dateTime={date.value}>{date.dateOnly ? date.value : dateLabel(date.value, language)}</time></span>}
    </div>
  </article>
}

function FacetSelect({ label, empty, value, facets, onChange }: {
  label: string; empty: string; value: string; facets?: LibraryFacet[]; onChange: (value: string) => void
}) {
  const { text } = useI18n()
  return <label><span>{label}</span><select value={value} onChange={event => onChange(event.target.value)}>
    <option value="">{empty}</option>
    {value && !facets?.some(facet => facet.key === value) && <option value={value}>{value}</option>}
    {facets?.map(facet => <option key={facet.key} value={facet.key}>{text(facet.label, facet.label_en)} · {facet.count}</option>)}
  </select></label>
}

function LibrarySearch({ query, onSearch }: { query: string; onSearch: (value: string) => void }) {
  const { text } = useI18n()
  const [draft, setDraft] = useState(query)
  return <form onSubmit={event => { event.preventDefault(); onSearch(draft.trim()) }}>
    <label htmlFor="library-corpus-search">{text('关键词', 'Keywords')}</label>
    <div><input id="library-corpus-search" value={draft} onChange={event => setDraft(event.target.value)} placeholder={text('标题或正文', 'Title or passage')}/>
      <button type="submit">{text('检索', 'Search')}</button></div>
  </form>
}
