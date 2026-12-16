import { useQuery } from '@tanstack/react-query'
import { screen, waitFor } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import { useLocation } from 'react-router-dom'
import { describe, expect, it } from 'vitest'

import { getActiveTenant } from '../services/tenant'
import { renderWithProviders } from '../test/render'
import { ME_QUERY_KEY, useSwitchTenant } from './useAccess'

function TenantProjects(): JSX.Element {
  const switchTenant = useSwitchTenant()
  const location = useLocation()
  // Stands for any tenant-scoped query: its result depends on the selected tenant.
  const projects = useQuery({ queryKey: ['projects'], queryFn: async () => `projects of ${getActiveTenant() ?? 'default'}` })
  return (
    <div>
      <p>{projects.data ?? 'loading'}</p>
      <p>path {location.pathname}</p>
      <button type="button" onClick={() => void switchTenant('globex')}>
        switch
      </button>
    </div>
  )
}

describe('useSwitchTenant', () => {
  it('persists the tenant, resets tenant data and goes back to the project list', async () => {
    const { queryClient } = renderWithProviders(<TenantProjects />, { route: '/projects/5' })
    queryClient.setQueryData(['project', 5], { id: 5, name: 'Acme tower' })
    queryClient.setQueryData(ME_QUERY_KEY, { sub: 'dev-user', roles: [], groups: [] })
    expect(await screen.findByText('projects of default')).toBeInTheDocument()

    await userEvent.click(screen.getByRole('button', { name: 'switch' }))

    expect(await screen.findByText('projects of globex')).toBeInTheDocument()
    expect(screen.getByText('path /')).toBeInTheDocument()
    expect(getActiveTenant()).toBe('globex')
    expect(window.localStorage.getItem('bi.activeTenant')).toBe('globex')
    // Cached data of the previous tenant is gone; the identity is kept.
    await waitFor(() => expect(queryClient.getQueryData(['project', 5])).toBeUndefined())
    expect(queryClient.getQueryData(ME_QUERY_KEY)).toBeDefined()
  })
})
