import { useId, useState } from 'react'
import { keepPreviousData, useQuery } from '@tanstack/react-query'

import { useCan } from '../../hooks/useAccess'
import { getAuditEvents, getErrorMessage, getTenantUsers } from '../../services/api'
import type { AuditEventQuery } from '../../types'
import { AuditExportRetention } from './AuditExportRetention'
import { TENANT_USERS_QUERY_KEY } from './TenantUsers'

type Filters = Pick<AuditEventQuery, 'action' | 'user_id' | 'outcome'>

/** Tenant audit log, newest first, with filters and keyset paging (audit.read: admins and auditors). */
export function AuditLog(): JSX.Element {
  const ids = { action: useId(), user: useId(), outcome: useId() }
  const canListUsers = useCan()('tenant.manage_users')
  const [draft, setDraft] = useState<Filters>({})
  const [filters, setFilters] = useState<Filters>({})
  // Keyset paging: the cursor of each page visited, to go back.
  const [cursors, setCursors] = useState<(string | undefined)[]>([undefined])
  const cursor = cursors[cursors.length - 1]

  const eventsQuery = useQuery({
    queryKey: ['audit-events', filters, cursor],
    queryFn: () => getAuditEvents({ ...filters, cursor }),
    placeholderData: keepPreviousData,
  })
  const usersQuery = useQuery({ queryKey: TENANT_USERS_QUERY_KEY, queryFn: getTenantUsers, enabled: canListUsers })
  const events = eventsQuery.data?.items ?? []
  const nextCursor = eventsQuery.data?.nextCursor ?? null

  return (
    <section className="space-y-4" aria-labelledby="audit-title">
      <div>
        <h3 id="audit-title" className="text-lg font-semibold text-ink">
          Audit log
        </h3>
        <p className="text-sm text-slate-600">Writes, exports and refused requests in this tenant, newest first.</p>
      </div>

      <AuditExportRetention action={filters.action} outcome={filters.outcome} />

      <form
        aria-label="Filter audit events"
        className="panel flex flex-wrap items-end gap-3 p-4"
        onSubmit={(event) => {
          event.preventDefault()
          setFilters({
            action: draft.action?.trim() || undefined,
            user_id: draft.user_id?.trim() || undefined,
            outcome: draft.outcome || undefined,
          })
          setCursors([undefined])
        }}
      >
        <div>
          <label htmlFor={ids.action} className="block text-sm font-medium text-slate-700">
            Action
          </label>
          <input
            id={ids.action}
            value={draft.action ?? ''}
            onChange={(event) => setDraft((prev) => ({ ...prev, action: event.target.value }))}
            placeholder="files.delete"
            maxLength={100}
            className="mt-1 rounded-lg border border-slate-200 px-3 py-2 text-sm"
          />
        </div>
        <div>
          <label htmlFor={ids.user} className="block text-sm font-medium text-slate-700">
            User
          </label>
          {canListUsers ? (
            <select
              id={ids.user}
              value={draft.user_id ?? ''}
              onChange={(event) => setDraft((prev) => ({ ...prev, user_id: event.target.value }))}
              className="mt-1 rounded-lg border border-slate-200 bg-white px-3 py-2 text-sm"
            >
              <option value="">Anyone</option>
              {(usersQuery.data ?? []).map((user) => (
                <option key={user.user_id} value={user.user_id}>
                  {user.display_name || user.email || user.user_id}
                </option>
              ))}
            </select>
          ) : (
            <input
              id={ids.user}
              value={draft.user_id ?? ''}
              onChange={(event) => setDraft((prev) => ({ ...prev, user_id: event.target.value }))}
              placeholder="User id"
              className="mt-1 rounded-lg border border-slate-200 px-3 py-2 text-sm"
            />
          )}
        </div>
        <div>
          <label htmlFor={ids.outcome} className="block text-sm font-medium text-slate-700">
            Outcome
          </label>
          <select
            id={ids.outcome}
            value={draft.outcome ?? ''}
            onChange={(event) =>
              setDraft((prev) => ({ ...prev, outcome: (event.target.value || undefined) as Filters['outcome'] }))
            }
            className="mt-1 rounded-lg border border-slate-200 bg-white px-3 py-2 text-sm"
          >
            <option value="">Any</option>
            <option value="allowed">Allowed</option>
            <option value="denied">Denied</option>
          </select>
        </div>
        <button type="submit" className="rounded-lg bg-accent px-4 py-2 text-sm font-semibold text-white">
          Apply filters
        </button>
      </form>

      {eventsQuery.isError && (
        <p role="alert" className="text-sm font-medium text-red-600">
          Unable to load the audit log. {getErrorMessage(eventsQuery.error)}
        </p>
      )}
      {eventsQuery.isLoading && <p className="text-sm text-slate-600">Loading events...</p>}
      {eventsQuery.isSuccess && events.length === 0 && (
        <p className="panel p-4 text-sm text-slate-600">No event matches these filters.</p>
      )}
      {events.length > 0 && (
        <div className="panel overflow-x-auto">
          <table className="min-w-full divide-y divide-slate-200 text-sm" aria-busy={eventsQuery.isFetching}>
            <thead className="bg-slate-50">
              <tr className="text-left text-xs uppercase tracking-wide text-slate-500">
                <th className="px-4 py-3">When</th>
                <th className="px-4 py-3">User</th>
                <th className="px-4 py-3">Action</th>
                <th className="px-4 py-3">Resource</th>
                <th className="px-4 py-3">Outcome</th>
                <th className="px-4 py-3">Details</th>
              </tr>
            </thead>
            <tbody className="divide-y divide-slate-100 bg-white text-slate-700">
              {events.map((event) => (
                <tr key={event.id}>
                  <td className="whitespace-nowrap px-4 py-3">{new Date(event.at).toLocaleString()}</td>
                  <td className="px-4 py-3">{event.email || event.user_id || 'System'}</td>
                  <td className="px-4 py-3 font-mono text-xs">{event.action}</td>
                  <td className="px-4 py-3 font-mono text-xs">{event.resource}</td>
                  <td className="px-4 py-3">
                    <span
                      className={`rounded-full px-2 py-1 text-xs font-semibold ${
                        event.outcome === 'denied' ? 'bg-red-100 text-red-700' : 'bg-emerald-100 text-emerald-700'
                      }`}
                    >
                      {event.outcome === 'denied' ? 'Denied' : 'Allowed'}
                    </span>
                  </td>
                  <td className="px-4 py-3">
                    {Object.keys(event.details).length > 0 && (
                      <details>
                        <summary className="cursor-pointer text-xs font-semibold text-slate-600">Show</summary>
                        <pre className="mt-1 max-w-md overflow-x-auto whitespace-pre-wrap text-xs">
                          {JSON.stringify(event.details, null, 2)}
                        </pre>
                      </details>
                    )}
                  </td>
                </tr>
              ))}
            </tbody>
          </table>
        </div>
      )}

      <nav aria-label="Audit log pages" className="flex justify-end gap-2">
        <button
          type="button"
          disabled={cursors.length < 2 || eventsQuery.isFetching}
          onClick={() => setCursors((prev) => prev.slice(0, -1))}
          className="rounded-lg border border-slate-200 px-3 py-2 text-sm disabled:opacity-50"
        >
          Newer
        </button>
        <button
          type="button"
          disabled={!nextCursor || eventsQuery.isFetching}
          onClick={() => {
            if (nextCursor) setCursors((prev) => [...prev, nextCursor])
          }}
          className="rounded-lg border border-slate-200 px-3 py-2 text-sm disabled:opacity-50"
        >
          Older
        </button>
      </nav>
    </section>
  )
}
