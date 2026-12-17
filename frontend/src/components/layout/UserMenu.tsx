import { useEffect, useId, useRef, useState } from 'react'
import { Link } from 'react-router-dom'

import { isAuthEnabled, logout } from '../../services/auth'
import type { CurrentUser } from '../../types'

interface UserMenuProps {
  user: CurrentUser | undefined
  roleLabel?: string
  /** Signed in with a local (password) account: show the account security link. */
  localAccount?: boolean
}

/** Account button in the top bar: identity, role and sign-out. */
export function UserMenu({ user, roleLabel, localAccount = false }: UserMenuProps): JSX.Element {
  const isLocal = localAccount || user?.auth_method === 'local'
  const [open, setOpen] = useState(false)
  const menuId = useId()
  const rootRef = useRef<HTMLDivElement | null>(null)
  const displayName = user?.name || user?.preferred_username || user?.email || 'Account'

  useEffect(() => {
    if (!open) return
    function onPointerDown(event: MouseEvent): void {
      if (!rootRef.current?.contains(event.target as Node)) setOpen(false)
    }
    document.addEventListener('mousedown', onPointerDown)
    return () => document.removeEventListener('mousedown', onPointerDown)
  }, [open])

  return (
    <div
      ref={rootRef}
      className="relative"
      onKeyDown={(event) => {
        if (event.key === 'Escape') setOpen(false)
      }}
    >
      <button
        type="button"
        aria-expanded={open}
        aria-controls={menuId}
        onClick={() => setOpen((value) => !value)}
        className="flex items-center gap-2 rounded-xl border border-slate-200 bg-white px-3 py-1.5 text-sm font-medium text-ink hover:bg-slate-50"
      >
        <span className="max-w-[12rem] truncate">{displayName}</span>
        <span aria-hidden="true">▾</span>
      </button>
      {open && (
        <div
          id={menuId}
          className="absolute right-0 z-20 mt-2 w-64 rounded-xl border border-slate-200 bg-white p-3 text-sm shadow-lg"
        >
          <p className="font-medium text-ink">{displayName}</p>
          {user?.email && <p className="truncate text-slate-600">{user.email}</p>}
          {roleLabel && <p className="mt-1 text-xs text-slate-500">Tenant role: {roleLabel}</p>}
          {isLocal && (
            <Link
              to="/account"
              className="mt-3 block w-full rounded-lg border border-slate-200 px-3 py-2 text-center text-sm font-medium text-slate-700 hover:bg-slate-100"
              onClick={() => setOpen(false)}
            >
              Account security
            </Link>
          )}
          {isLocal && (
            <Link
              to="/account/sessions"
              onClick={() => setOpen(false)}
              className="mt-2 block w-full rounded-lg border border-slate-200 px-3 py-2 text-center text-sm font-medium text-slate-700 hover:bg-slate-100"
            >
              Sessions
            </Link>
          )}
          {isAuthEnabled() ? (
            <button
              type="button"
              className="mt-3 w-full rounded-lg border border-slate-200 px-3 py-2 text-sm font-medium text-slate-700 hover:bg-slate-100"
              onClick={() => void logout()}
            >
              Sign out
            </button>
          ) : (
            <p className="mt-3 text-xs text-slate-500">Development mode: authentication is disabled.</p>
          )}
        </div>
      )}
    </div>
  )
}
