import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query'

import { useCurrentUser } from '../hooks/useAccess'
import { getErrorMessage, getMySessions, revokeMySession, revokeOtherSessions } from '../services/api'
import { describeClient, SESSIONS_QUERY_KEY } from '../services/sessions'
import type { UserSession } from '../types'

function formatDate(value: string): string {
  const date = new Date(value)
  return Number.isNaN(date.getTime()) ? value : date.toLocaleString()
}

function SessionRow({
  session,
  onRevoke,
  busy,
}: {
  session: UserSession
  onRevoke: (id: string) => void
  busy: boolean
}): JSX.Element {
  const label = describeClient(session.user_agent)
  return (
    <li className="flex flex-wrap items-center gap-3 py-3">
      <div className="mr-auto min-w-0">
        <p className="font-medium text-ink" title={session.user_agent ?? undefined}>
          {label}
          {session.current && (
            <span className="ml-2 rounded-full bg-accentSoft px-2 py-0.5 text-xs font-semibold text-accent">
              This device
            </span>
          )}
        </p>
        <p className="text-xs text-slate-500">
          {session.ip_prefix ? `Network ${session.ip_prefix} · ` : ''}Signed in {formatDate(session.created_at)} · Last
          active {formatDate(session.last_used_at)}
        </p>
      </div>
      {!session.current && (
        <button
          type="button"
          disabled={busy}
          onClick={() => onRevoke(session.id)}
          aria-label={`Sign out ${label} (last active ${formatDate(session.last_used_at)})`}
          className="rounded-lg border border-slate-200 px-3 py-1.5 text-sm font-medium text-slate-700 hover:bg-slate-100 disabled:opacity-50"
        >
          Sign out
        </button>
      )}
    </li>
  )
}

/** The signed-in sessions of a local account, with sign-out per device or everywhere else. */
export function Sessions(): JSX.Element {
  const user = useCurrentUser().data
  const isLocal = user?.auth_method === 'local'
  const queryClient = useQueryClient()
  const sessions = useQuery({ queryKey: SESSIONS_QUERY_KEY, queryFn: getMySessions, enabled: isLocal })
  const refresh = () => queryClient.invalidateQueries({ queryKey: SESSIONS_QUERY_KEY })
  const revokeOne = useMutation({ mutationFn: revokeMySession, onSettled: refresh })
  const revokeOthers = useMutation({ mutationFn: revokeOtherSessions, onSettled: refresh })
  const busy = revokeOne.isPending || revokeOthers.isPending
  const mutationError = revokeOne.error ?? revokeOthers.error
  const others = (sessions.data ?? []).filter((session) => !session.current).length

  function body(): JSX.Element {
    if (!user) return <p className="text-sm text-slate-600">Loading...</p>
    if (!isLocal) {
      return (
        <p className="text-sm text-slate-600">
          Your sign-in is managed by your organization&apos;s identity provider: review your sessions there.
        </p>
      )
    }
    if (sessions.isError) {
      return (
        <p role="alert" className="text-sm text-red-700">
          {getErrorMessage(sessions.error)}
        </p>
      )
    }
    if (!sessions.data) return <p className="text-sm text-slate-600">Loading your sessions...</p>
    return (
      <>
        <ul className="divide-y divide-slate-100" aria-label="Active sessions">
          {sessions.data.map((session) => (
            <SessionRow key={session.id} session={session} busy={busy} onRevoke={(id) => revokeOne.mutate(id)} />
          ))}
        </ul>
        {revokeOthers.isSuccess && (
          <p role="status" className="text-sm text-slate-600">
            {revokeOthers.data === 1 ? '1 other session was signed out.' : `${revokeOthers.data} other sessions were signed out.`}
          </p>
        )}
        {mutationError && (
          <p role="alert" className="text-sm text-red-700">
            {getErrorMessage(mutationError)}
          </p>
        )}
        <button
          type="button"
          disabled={busy || others === 0}
          onClick={() => revokeOthers.mutate()}
          className="rounded-xl bg-accent px-4 py-2 text-sm font-semibold text-white disabled:opacity-50"
        >
          Sign out everywhere else
        </button>
      </>
    )
  }

  return (
    <section className="space-y-5">
      <div>
        <p className="text-xs font-semibold uppercase tracking-[0.16em] text-slate-500">Account</p>
        <h2 className="mt-1 text-2xl font-semibold text-ink">Sessions</h2>
        <p className="mt-1 text-sm text-slate-600">
          Devices where you are signed in. Sign out any you do not recognize, then change your password.
        </p>
      </div>
      <div className="panel space-y-4 bg-white p-4">{body()}</div>
    </section>
  )
}
