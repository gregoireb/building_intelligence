import { useCallback } from 'react'
import { useQuery, useQueryClient } from '@tanstack/react-query'
import { useNavigate } from 'react-router-dom'

import { getAvailableTenants, getCurrentUser, getMyAccess, getTenantSelection, isForbiddenError } from '../services/api'
import { can, type CanOptions } from '../services/permissions'
import { setActiveTenant } from '../services/tenant'

export const ME_QUERY_KEY = ['me'] as const
export const ACCESS_QUERY_KEY = ['access'] as const
export const TENANTS_QUERY_KEY = ['available-tenants'] as const

/** The signed-in identity (`GET /api/v1/me`). */
export function useCurrentUser() {
  return useQuery({ queryKey: ME_QUERY_KEY, queryFn: getCurrentUser, staleTime: 5 * 60 * 1000 })
}

/** Tenant role and permissions in the active tenant (`GET /api/v1/me/access`). */
export function useAccess() {
  return useQuery({
    queryKey: ACCESS_QUERY_KEY,
    queryFn: getMyAccess,
    staleTime: 60 * 1000,
    // A tenant to pick or a refused membership will not fix itself by retrying.
    retry: (failureCount, error) => !getTenantSelection(error) && !isForbiddenError(error) && failureCount < 2,
  })
}

/** Bound `can()` for the current user; false while access is loading. */
export function useCan(): (permission: string, options?: CanOptions) => boolean {
  const { data } = useAccess()
  return useCallback((permission: string, options?: CanOptions) => can(data, permission, options), [data])
}

/** Tenants the user may switch between (only asked when the token asserts several). */
export function useAvailableTenants(enabled: boolean) {
  return useQuery({ queryKey: TENANTS_QUERY_KEY, queryFn: getAvailableTenants, enabled, staleTime: 5 * 60 * 1000 })
}

/**
 * Select another tenant: persist it, drop every cached response of the previous tenant
 * (projects, files, chat... are tenant data) and go back to the project list.
 */
export function useSwitchTenant(): (slug: string) => Promise<void> {
  const queryClient = useQueryClient()
  const navigate = useNavigate()
  return useCallback(
    async (slug: string) => {
      setActiveTenant(slug)
      await queryClient.cancelQueries()
      queryClient.getMutationCache().clear()
      navigate('/')
      // Identity and the tenant list do not depend on the tenant; everything else does.
      queryClient.removeQueries({ predicate: (query) => !isTenantIndependent(query.queryKey), type: 'inactive' })
      await queryClient.resetQueries({ predicate: (query) => !isTenantIndependent(query.queryKey) })
    },
    [navigate, queryClient],
  )
}

function isTenantIndependent(queryKey: readonly unknown[]): boolean {
  return queryKey[0] === ME_QUERY_KEY[0] || queryKey[0] === TENANTS_QUERY_KEY[0]
}
