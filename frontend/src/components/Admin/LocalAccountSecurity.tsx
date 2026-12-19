import { useState } from 'react'
import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query'

import {
  getErrorMessage,
  getMemberSessions,
  getSecurityPolicy,
  getTenantUsers,
  isConflictError,
  resetMemberMfa,
  revokeMemberSessions,
  setSecurityPolicy,
} from '../../services/api'
import { describeClient, formatSessionDate, memberSessionsQueryKey, SECURITY_POLICY_QUERY_KEY } from '../../services/sessions'
import type { TenantMember } from '../../types'
import { TENANT_USERS_QUERY_KEY } from './TenantUsers'

function userName(user: TenantMember): string {
  return user.display_name || user.email || user.user_id
}

/** Tenant MFA policy for local accounts (PUT /admin/security-policy). */
function MfaPolicy(): JSX.Element {
  const queryClient = useQueryClient()
  const policy = useQuery({ queryKey: SECURITY_POLICY_QUERY_KEY, queryFn: getSecurityPolicy })
  const update = useMutation({
    mutationFn: setSecurityPolicy,
    onSuccess: (data) => queryClient.setQueryData(SECURITY_POLICY_QUERY_KEY, data),
  })

  return (
    <div className="panel space-y-3 bg-white p-4">
      <h4 className="font-semibold text-ink">Two-factor authentication policy</h4>
      {policy.isLoading && <p className="text-sm text-slate-600">Loading policy...</p>}
      {policy.isError && (
        <p role="alert" className="text-sm font-medium text-red-600">
          Unable to load the policy. {getErrorMessage(policy.error)}
        </p>
      )}
      {policy.data && (
        <>
          <label className="flex items-center gap-2 text-sm text-slate-700">
            <input
              type="checkbox"
              checked={policy.data.mfa_required}
              disabled={update.isPending}
              onChange={(event) => update.mutate(event.target.checked)}
            />
            Require two-factor authentication for local accounts
          </label>
          <p className="text-xs text-slate-500">
            Members without a second factor must set one up before they can use this tenant. Single sign-on users are
            not affected (their identity provider enforces it).
            {policy.data.updated_at && ` Last changed ${formatSessionDate(policy.data.updated_at)}.`}
          </p>
        </>
      )}
      {update.isError && (
        <p role="alert" className="text-sm text-red-700">
          {getErrorMessage(update.error)}
        </p>
      )}
    </div>
  )
}

/** Open sessions of one member, with sign-out per session or everywhere. */
function MemberSessions({ user }: { user: TenantMember }): JSX.Element {
  const queryClient = useQueryClient()
  const key = memberSessionsQueryKey(user.user_id)
  const sessions = useQuery({ queryKey: key, queryFn: () => getMemberSessions(user.user_id) })
  const revoke = useMutation({
    mutationFn: (sessionId?: string) => revokeMemberSessions(user.user_id, sessionId),
    onSettled: () => queryClient.invalidateQueries({ queryKey: key }),
  })
  const name = userName(user)

  if (sessions.isLoading) return <p className="text-sm text-slate-600">Loading sessions...</p>
  if (sessions.isError) {
    return (
      <p role="alert" className="text-sm text-red-700">
        {getErrorMessage(sessions.error)}
      </p>
    )
  }
  const list = sessions.data ?? []
  return (
    <div className="space-y-2">
      {list.length === 0 ? (
        <p className="text-sm text-slate-600">No open session (or a single sign-on account).</p>
      ) : (
        <ul className="divide-y divide-slate-100" aria-label={`Sessions of ${name}`}>
          {list.map((session) => {
            const label = describeClient(session.user_agent)
            return (
              <li key={session.id} className="flex flex-wrap items-center gap-3 py-2">
                <div className="mr-auto min-w-0">
                  <p className="text-sm font-medium text-ink" title={session.user_agent ?? undefined}>
                    {label}
                  </p>
                  <p className="text-xs text-slate-500">
                    {session.ip_prefix ? `Network ${session.ip_prefix} · ` : ''}Signed in{' '}
                    {formatSessionDate(session.created_at)} · Last active {formatSessionDate(session.last_used_at)}
                  </p>
                </div>
                <button
                  type="button"
                  disabled={revoke.isPending}
                  onClick={() => revoke.mutate(session.id)}
                  aria-label={`Sign out ${name} on ${label} (last active ${formatSessionDate(session.last_used_at)})`}
                  className="rounded-md border border-slate-200 px-2 py-1 text-xs font-semibold text-slate-600 hover:text-ink"
                >
                  Sign out
                </button>
              </li>
            )
          })}
        </ul>
      )}
      {revoke.isError && (
        <p role="alert" className="text-sm text-red-700">
          {getErrorMessage(revoke.error)}
        </p>
      )}
      {revoke.isSuccess && (
        <p role="status" className="text-sm text-slate-600">
          {revoke.data === 1 ? '1 session was signed out.' : `${revoke.data} sessions were signed out.`}
        </p>
      )}
      {list.length > 0 && (
        <button
          type="button"
          disabled={revoke.isPending}
          onClick={() => revoke.mutate(undefined)}
          className="rounded-lg border border-slate-200 px-3 py-1.5 text-sm font-medium text-slate-700 hover:bg-slate-100"
        >
          Sign out {name} everywhere
        </button>
      )}
    </div>
  )
}

/** Local-account security of the tenant (tenant.manage_users): MFA policy, MFA reset, sessions. */
export function LocalAccountSecurity({ myId }: { myId?: string }): JSX.Element {
  const queryClient = useQueryClient()
  const usersQuery = useQuery({ queryKey: TENANT_USERS_QUERY_KEY, queryFn: getTenantUsers })
  const [expanded, setExpanded] = useState<string | null>(null)
  const [resetDone, setResetDone] = useState<string | null>(null)
  const reset = useMutation({
    mutationFn: resetMemberMfa,
    onSuccess: (_, userId) => {
      setResetDone(userId)
      void queryClient.invalidateQueries({ queryKey: memberSessionsQueryKey(userId) })
    },
  })
  const users = usersQuery.data ?? []

  return (
    <section className="space-y-4" aria-labelledby="local-security-title">
      <div>
        <h3 id="local-security-title" className="text-lg font-semibold text-ink">
          Security
        </h3>
        <p className="text-sm text-slate-600">
          Password accounts of this tenant: two-factor policy, second-factor reset after a lost device, and signed-in
          sessions.
        </p>
      </div>

      <MfaPolicy />

      {reset.isError && (
        <div role="alert" className="rounded-xl border border-red-200 bg-red-50 px-4 py-3 text-sm text-red-700">
          <p className="font-semibold">{isConflictError(reset.error) ? 'This reset was refused.' : 'Reset failed.'}</p>
          <p>{getErrorMessage(reset.error)}</p>
        </div>
      )}
      {usersQuery.isLoading && <p className="text-sm text-slate-600">Loading users...</p>}
      {usersQuery.isError && (
        <p role="alert" className="text-sm font-medium text-red-600">
          Unable to load users. {getErrorMessage(usersQuery.error)}
        </p>
      )}

      {users.length > 0 && (
        <ul className="panel divide-y divide-slate-100 bg-white" aria-label="Members">
          {users.map((user) => {
            const name = userName(user)
            const isMe = user.user_id === myId
            const open = expanded === user.user_id
            return (
              <li key={user.user_id} className="space-y-3 px-4 py-3">
                <div className="flex flex-wrap items-center gap-2">
                  <div className="mr-auto min-w-0">
                    <p className="font-medium text-ink">
                      {name}
                      {isMe && <span className="ml-1 text-xs font-normal text-slate-500">(you)</span>}
                    </p>
                    {user.display_name && user.email && <p className="text-xs text-slate-500">{user.email}</p>}
                    {resetDone === user.user_id && (
                      <p role="status" className="text-xs text-emerald-700">
                        Two-factor authentication reset: {name} sets it up again at the next sign-in.
                      </p>
                    )}
                  </div>
                  <button
                    type="button"
                    aria-expanded={open}
                    onClick={() => setExpanded(open ? null : user.user_id)}
                    className="rounded-md border border-slate-200 px-2 py-1 text-xs font-semibold text-slate-600 hover:text-ink"
                  >
                    {open ? 'Hide sessions' : 'Sessions'}
                  </button>
                  {!isMe && (
                    <button
                      type="button"
                      disabled={reset.isPending}
                      onClick={() => {
                        if (
                          window.confirm(
                            `Reset the two-factor authentication of ${name}? Their second factor is removed and every session ends.`,
                          )
                        ) {
                          reset.mutate(user.user_id)
                        }
                      }}
                      aria-label={`Reset two-factor authentication of ${name}`}
                      className="rounded-md border border-slate-200 px-2 py-1 text-xs font-semibold text-slate-600 hover:border-red-200 hover:text-red-700"
                    >
                      Reset 2FA
                    </button>
                  )}
                </div>
                {open && <MemberSessions user={user} />}
              </li>
            )
          })}
        </ul>
      )}
    </section>
  )
}
