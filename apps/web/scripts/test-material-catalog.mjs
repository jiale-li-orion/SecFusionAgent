import assert from 'node:assert/strict'
import { test } from 'node:test'
import { loadPresentationModule } from './load-presentation-module.mjs'
const { clusterMaterialPage, materialDirectoryGroups, LIBRARY_PAGE_SIZE } = await loadPresentationModule('src/lib/materialLibraryPresentation.ts')
const material = index => ({ story_id: `story-${index}`, object_id: `object-${index}`, headline: 'Prompt injection attacks against language model agents', excerpt: 'Prompt injection containment and tool sandbox research', subjects: ['prompt-injection', 'agent-safety'] })
test('clustering remains bounded to the fetched page rather than scaling with corpus size', () => {
  const result = clusterMaterialPage(Array.from({ length: 150 }, (_, index) => material(index)), [])
  assert.equal(result.reduce((sum, group) => sum + group.items.length, 0), LIBRARY_PAGE_SIZE)
  assert.equal(new Set(result.flatMap(group => group.items.map(item => item.story_id))).size, 48)
})
test('a shared granular corpus subject names the similarity cluster without changing membership', () => {
  const result = clusterMaterialPage([material(0), material(1)], [{ key: 'prompt-injection', label: '提示注入', label_en: 'Prompt injection', count: 121 }])
  assert.equal(result.length, 1)
  assert.equal(result[0].zh, '提示注入')
  assert.equal(result[0].items.length, 2)
})

test('directory group controls distinguish no matches, one shared group and multiple groups without dropping titles', () => {
  assert.deepEqual(materialDirectoryGroups([], []), [])
  const related = [material(0), material(1)]
  assert.deepEqual(materialDirectoryGroups(related, []).map(group => group.items.length), [2])
  const standalone = { ...material(2), headline: 'Mountain weather measurements', excerpt: 'Snowfall and barometric pressure', subjects: [] }
  const groups = materialDirectoryGroups([...related, standalone], [])
  assert.equal(groups.length, 2)
  assert.deepEqual(groups.flatMap(group => group.items.map(item => item.story_id)).sort(), ['story-0', 'story-1', 'story-2'])
  assert.deepEqual(groups.find(group => group.id === 'independent').items.map(item => item.story_id), ['story-2'])
})

test('a learned library snapshot reuses the exact page only for the matching filters and timestamp', async () => {
  const { QueryClient } = await import('@tanstack/react-query')
  const { materialPageQuery, rememberMaterialSnapshot } = await loadPresentationModule('src/lib/materialPageQuery.ts')
  const client = new QueryClient()
  const filters = { category: '', source: 'publisher', subject: '', query: 'topic' }
  const page = { offset: 0, as_of: '2026-12-04T00:00:00Z', items: [{ story_id: 'kept' }] }
  try {
    rememberMaterialSnapshot(client, filters, page, 1000)
    const { queryKey } = materialPageQuery(filters, 0, page.as_of)
    assert.equal(client.getQueryData(queryKey), page)
    assert.equal(client.getQueryState(queryKey).dataUpdatedAt, 1000)
    assert.equal(client.getQueryData(materialPageQuery({ ...filters, query: '' }, 0, page.as_of).queryKey), undefined)
    assert.equal(client.getQueryData(materialPageQuery(filters, 48, page.as_of).queryKey), undefined)
    assert.equal(client.getQueryData(materialPageQuery(filters, 0, 'another-snapshot').queryKey), undefined)
  } finally { client.clear() }
})

test('library page eviction preserves the active page and unrelated caches', async () => {
  const { QueryClient, QueryObserver } = await import('@tanstack/react-query')
  const { materialPageQuery, trimMaterialPages } = await loadPresentationModule('src/lib/materialPageQuery.ts')
  const client = new QueryClient()
  const filters = { category: '', source: '', subject: '', query: '' }
  const pages = Array.from({ length: 9 }, (_, i) => materialPageQuery(filters, i * 48, 'snapshot'))
  client.setQueryData(pages[0].queryKey, { idx: 0 })
  const unsubscribe = new QueryObserver(client, { ...pages[0], staleTime: Infinity }).subscribe(() => {})
  try {
    pages.forEach((page, idx) => client.setQueryData(page.queryKey, { idx }, { updatedAt: idx + 1 }))
    client.setQueryData(['account-conversations'], ['unchanged'])
    trimMaterialPages(client)
    assert.equal(client.getQueryCache().findAll({ queryKey: ['material-library'] }).length, 5)
    assert.deepEqual(client.getQueryData(pages[0].queryKey), { idx: 0 })
    assert.deepEqual(client.getQueryData(pages[8].queryKey), { idx: 8 })
    assert.deepEqual(client.getQueryData(['account-conversations']), ['unchanged'])
  } finally { unsubscribe(); client.clear() }
})
