import type { ReactElement } from 'react'
import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { render } from '@testing-library/react'
import { MemoryRouter, Route, Routes } from 'react-router-dom'

import { ACCESS_QUERY_KEY, ME_QUERY_KEY } from '../hooks/useAccess'
import type { CurrentUser, MeAccess } from '../types'

export function makeQueryClient(): QueryClient {
  return new QueryClient({ defaultOptions: { queries: { retry: false, staleTime: Infinity } } })
}

interface Options {
  access?: MeAccess
  user?: CurrentUser
  route?: string
  path?: string
  queryClient?: QueryClient
}

/** Render with React Query (access pre-seeded) and a router. */
export function renderWithProviders(ui: ReactElement, options: Options = {}) {
  const queryClient = options.queryClient ?? makeQueryClient()
  if (options.access) queryClient.setQueryData(ACCESS_QUERY_KEY, options.access)
  if (options.user) queryClient.setQueryData(ME_QUERY_KEY, options.user)
  const result = render(
    <QueryClientProvider client={queryClient}>
      <MemoryRouter initialEntries={[options.route ?? '/']} future={{ v7_startTransition: true, v7_relativeSplatPath: true }}>
        <Routes>
          <Route path={options.path ?? '*'} element={ui} />
        </Routes>
      </MemoryRouter>
    </QueryClientProvider>,
  )
  return { ...result, queryClient }
}
