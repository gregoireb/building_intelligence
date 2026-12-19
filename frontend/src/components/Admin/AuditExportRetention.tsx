import { useEffect, useId, useState } from 'react'
import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query'

import { useCan } from '../../hooks/useAccess'
import { exportAuditEvents, getAuditRetention, getErrorMessage, setAuditRetention } from '../../services/api'
import { downloadBlob } from '../../services/export'
import type { AuditExportFormat, AuditExportQuery } from '../../types'

export const AUDIT_RETENTION_QUERY_KEY = ['audit-retention'] as const

interface Props {
  /** Filters applied to the table, reused by the export. */
  action?: string
  outcome?: 'allowed' | 'denied'
}

/** Start of a local date as ISO-8601 (the day after for an exclusive upper bound). */
function dayStart(value: string, addDays = 0): string | undefined {
  if (!value) return undefined
  const date = new Date(`${value}T00:00:00`)
  date.setDate(date.getDate() + addDays)
  return date.toISOString()
}

/** Audit log export (audit.read) and retention (read: audit.read, change: tenant.manage_settings). */
export function AuditExportRetention({ action, outcome }: Props): JSX.Element {
  const ids = { format: useId(), from: useId(), to: useId(), retention: useId() }
  const queryClient = useQueryClient()
  const canChangeRetention = useCan()('tenant.manage_settings')
  const [format, setFormat] = useState<AuditExportFormat>('csv')
  const [from, setFrom] = useState('')
  const [to, setTo] = useState('')
  const [days, setDays] = useState('')

  const retentionQuery = useQuery({ queryKey: AUDIT_RETENTION_QUERY_KEY, queryFn: getAuditRetention })
  const retention = retentionQuery.data
  useEffect(() => {
    if (retention) setDays(String(retention.retention_days))
  }, [retention])

  const exportMutation = useMutation({
    mutationFn: (query: AuditExportQuery) => exportAuditEvents(query),
    onSuccess: (blob, query) => {
      const stamp = new Date().toISOString().slice(0, 19).replace(/[-:]/g, '')
      downloadBlob(blob, `audit-${stamp}.${query.format}`)
      void queryClient.invalidateQueries({ queryKey: ['audit-events'] })
    },
  })
  const retentionMutation = useMutation({
    mutationFn: (value: number | null) => setAuditRetention(value),
    onSuccess: (updated) => {
      queryClient.setQueryData(AUDIT_RETENTION_QUERY_KEY, updated)
      void queryClient.invalidateQueries({ queryKey: ['audit-events'] })
    },
  })
  const parsedDays = Number(days)
  const daysValid =
    retention !== undefined &&
    Number.isInteger(parsedDays) &&
    parsedDays >= retention.min_days &&
    parsedDays <= retention.max_days

  return (
    <div className="grid gap-4 md:grid-cols-2">
      <form
        aria-label="Export the audit log"
        className="panel flex flex-wrap items-end gap-3 p-4"
        onSubmit={(event) => {
          event.preventDefault()
          exportMutation.mutate({ format, since: dayStart(from), until: dayStart(to, 1), action, outcome })
        }}
      >
        <div>
          <label htmlFor={ids.format} className="block text-sm font-medium text-slate-700">
            Format
          </label>
          <select
            id={ids.format}
            value={format}
            onChange={(event) => setFormat(event.target.value as AuditExportFormat)}
            className="mt-1 rounded-lg border border-slate-200 bg-white px-3 py-2 text-sm"
          >
            <option value="csv">CSV</option>
            <option value="jsonl">JSON Lines</option>
          </select>
        </div>
        <div>
          <label htmlFor={ids.from} className="block text-sm font-medium text-slate-700">
            From
          </label>
          <input
            id={ids.from}
            type="date"
            value={from}
            onChange={(event) => setFrom(event.target.value)}
            className="mt-1 rounded-lg border border-slate-200 px-3 py-2 text-sm"
          />
        </div>
        <div>
          <label htmlFor={ids.to} className="block text-sm font-medium text-slate-700">
            To
          </label>
          <input
            id={ids.to}
            type="date"
            value={to}
            min={from || undefined}
            onChange={(event) => setTo(event.target.value)}
            className="mt-1 rounded-lg border border-slate-200 px-3 py-2 text-sm"
          />
        </div>
        <button
          type="submit"
          disabled={exportMutation.isPending}
          className="rounded-lg border border-slate-200 px-3 py-2 text-sm font-semibold disabled:opacity-60"
        >
          {exportMutation.isPending ? 'Exporting...' : 'Export'}
        </button>
        <p className="w-full text-xs text-slate-500">
          Uses the action and outcome filters below. Each export is recorded in the audit log with the SHA-256 of
          the file.
        </p>
        {exportMutation.isError && (
          <p role="alert" className="w-full text-sm font-medium text-red-600">
            Export failed. {getErrorMessage(exportMutation.error)}
          </p>
        )}
      </form>

      <form
        aria-label="Audit log retention"
        className="panel flex flex-wrap items-end gap-3 p-4"
        onSubmit={(event) => {
          event.preventDefault()
          if (daysValid) retentionMutation.mutate(parsedDays)
        }}
      >
        {retentionQuery.isError && (
          <p role="alert" className="w-full text-sm font-medium text-red-600">
            Unable to load the retention. {getErrorMessage(retentionQuery.error)}
          </p>
        )}
        {retention && (
          <>
            <div>
              <label htmlFor={ids.retention} className="block text-sm font-medium text-slate-700">
                Retention (days)
              </label>
              <input
                id={ids.retention}
                type="number"
                min={retention.min_days}
                max={retention.max_days}
                value={days}
                disabled={!canChangeRetention}
                onChange={(event) => setDays(event.target.value)}
                className="mt-1 w-28 rounded-lg border border-slate-200 px-3 py-2 text-sm"
              />
            </div>
            {canChangeRetention && (
              <>
                <button
                  type="submit"
                  disabled={!daysValid || parsedDays === retention.retention_days || retentionMutation.isPending}
                  className="rounded-lg bg-accent px-3 py-2 text-sm font-semibold text-white disabled:opacity-60"
                >
                  Save
                </button>
                {!retention.is_default && (
                  <button
                    type="button"
                    disabled={retentionMutation.isPending}
                    onClick={() => retentionMutation.mutate(null)}
                    className="rounded-lg border border-slate-200 px-3 py-2 text-sm disabled:opacity-60"
                  >
                    Use default ({retention.default_days})
                  </button>
                )}
              </>
            )}
            <p className="w-full text-xs text-slate-500">
              Events older than this are deleted by the periodic purge, which records what it removed.
              {retention.is_default ? ' Deployment default.' : ''} Allowed: {retention.min_days} to{' '}
              {retention.max_days} days.
            </p>
          </>
        )}
        {retentionMutation.isError && (
          <p role="alert" className="w-full text-sm font-medium text-red-600">
            {getErrorMessage(retentionMutation.error)}
          </p>
        )}
      </form>
    </div>
  )
}
