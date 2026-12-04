export function dateLabel(value: string | null | undefined, language: 'zh' | 'en') {
  if (!value || !Number.isFinite(Date.parse(value))) return '—'
  return new Date(value).toLocaleDateString(language === 'zh' ? 'zh-CN' : 'en-US', { month: 'short', day: 'numeric', year: 'numeric' })
}

export function latestObservedAt(evidence: Array<{ observed_at: string }>): string | null {
  return evidence.reduce<string | null>((latest, item) => {
    const time = Date.parse(item.observed_at)
    return Number.isFinite(time) && (latest === null || time > Date.parse(latest)) ? item.observed_at : latest
  }, null)
}

export function presentationTitle(title: string) {
  // Publisher dates and link labels belong in the byline/source, not the headline.
  return title.trim().replace(/^\d{4}-\d{2}-\d{2}\s+(?=\S)/, '').replace(/\s+(?:See details|Read more)$/i, '').trim()
}

export function feedReadStatus(
  query: { isPaused: boolean; isFetchingNextPage: boolean; isFetching: boolean; isFetchNextPageError: boolean; isError: boolean },
  count: number,
  text: (zh: string, en: string) => string,
) {
  if (query.isPaused) return text('等待网络连接', 'Waiting for connection')
  if (query.isFetchingNextPage) return text('正在读取更多动态…', 'Loading more updates…')
  if (query.isFetching) return text('正在读取动态…', 'Loading updates…')
  if (query.isFetchNextPageError) return text('更多动态读取失败', 'Could not load more updates')
  if (query.isError) return count
    ? text('更新失败，保留上次读取的动态', 'Update failed. Showing previous results.')
    : text('更新失败，请重试', 'Update failed. Try again.')
  return text(`已读取 ${count} 条动态`, `${count} ${count === 1 ? 'update' : 'updates'} loaded`)
}
