import type { QueryClient } from '@tanstack/react-query'
import { getMaterialLibrary, type MaterialLibraryResponse } from './api/library'
import { LIBRARY_PAGE_SIZE } from './materialLibraryPresentation'

type LibraryFilters = { category: string; source: string; subject: string; query: string }
const retention = 120_000
const inactiveLimit = 4

export function materialPageQuery(filters: LibraryFilters, offset: number, asOf?: string) {
  const { category, source, subject, query } = filters
  return {
    queryKey: ['material-library', category, source, subject, query, offset, asOf ?? ''] as const,
    queryFn: ({ signal }: { signal: AbortSignal }) => getMaterialLibrary({ ...filters, offset, asOf, limit: LIBRARY_PAGE_SIZE }, signal),
    staleTime: asOf ? retention : 30_000,
    gcTime: retention,
  }
}

export function rememberMaterialSnapshot(client: QueryClient, filters: LibraryFilters, page: MaterialLibraryResponse, updatedAt: number) {
  const { queryKey } = materialPageQuery(filters, page.offset, page.as_of)
  if (!client.getQueryData(queryKey)) client.setQueryData(queryKey, page, { updatedAt })
}

export function trimMaterialPages(client: QueryClient) {
  const inactive = client.getQueryCache().findAll({ queryKey: ['material-library'], type: 'inactive', fetchStatus: 'idle' })
  inactive.sort((a, b) => b.state.dataUpdatedAt - a.state.dataUpdatedAt)
  for (const page of inactive.slice(inactiveLimit)) client.removeQueries({ queryKey: page.queryKey, exact: true })
}
