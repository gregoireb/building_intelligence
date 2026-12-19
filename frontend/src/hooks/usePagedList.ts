import { useMemo } from 'react'
import { useInfiniteQuery, type QueryKey } from '@tanstack/react-query'

import type { Page } from '../types'

interface PagedListOptions<T> {
  queryKey: QueryKey
  /** Reads one page; `cursor` is undefined for the first page. */
  fetchPage: (cursor: string | undefined) => Promise<Page<T>>
  enabled?: boolean
  refetchInterval?: number
  retry?: number
  retryDelay?: (attemptIndex: number) => number
  refetchOnReconnect?: boolean
}

/** A cursor-paginated list (React Query `useInfiniteQuery`): the loaded rows and "load more". */
export function usePagedList<T>({ queryKey, fetchPage, ...options }: PagedListOptions<T>) {
  const query = useInfiniteQuery({
    queryKey,
    queryFn: ({ pageParam }) => fetchPage(pageParam),
    initialPageParam: undefined as string | undefined,
    getNextPageParam: (lastPage) => lastPage.nextCursor ?? undefined,
    ...options,
  })
  const pages = query.data?.pages
  const items = useMemo(() => (pages ?? []).flatMap((page) => page.items), [pages])
  return { ...query, items, pages: pages ?? [] }
}
