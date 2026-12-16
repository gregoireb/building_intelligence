import type { ReactNode } from 'react'

import { useCan } from '../../hooks/useAccess'
import type { CanOptions } from '../../services/permissions'

interface CanProps extends CanOptions {
  /** Permission such as `files.upload`; ':own' grants are resolved with `ownerId`. */
  permission: string
  children: ReactNode
  /** Rendered instead of the children when the permission is missing (default: nothing). */
  fallback?: ReactNode
}

/** Render children only when the current user has `permission` (UI only: the API enforces). */
export function Can({ permission, projectId, ownerId, children, fallback = null }: CanProps): JSX.Element {
  const allowed = useCan()(permission, { projectId, ownerId })
  return <>{allowed ? children : fallback}</>
}
