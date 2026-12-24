import { useMemo } from 'react'
import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query'

import { getCarbonSummary, getErrorMessage, getFiles, recalculateProjectCarbon } from '../../services/api'
import { STATUS_LABELS, TIER_LABELS, aggregateMatchedByMaterial, factorLabel } from '../../services/carbon'
import { carbonSummaryToCsv, downloadBlob } from '../../services/export'
import { Can } from '../auth/Can'
import { CarbonChart } from './CarbonChart'

interface CarbonDashboardProps {
  projectId: number
}

export function CarbonDashboard({ projectId }: CarbonDashboardProps): JSX.Element {
  const queryClient = useQueryClient()
  const filesQuery = useQuery({
    queryKey: ['project-files-carbon', projectId],
    queryFn: () => getFiles(projectId),
  })

  const hasIfcFile = (filesQuery.data ?? []).some((file) => file.file_type.toLowerCase() === 'ifc')
  const summaryKey = ['carbon-summary', projectId]
  const carbonQuery = useQuery({
    queryKey: summaryKey,
    queryFn: () => getCarbonSummary(projectId),
    enabled: hasIfcFile,
  })
  const recalculateMutation = useMutation({
    mutationFn: () => recalculateProjectCarbon(projectId),
    onSuccess: (summary) => queryClient.setQueryData(summaryKey, summary),
  })

  const summary = carbonQuery.data
  const materialRows = useMemo(() => aggregateMatchedByMaterial(summary?.rows ?? []), [summary?.rows])
  const topMaterial = materialRows[0]?.material ?? 'n/a'
  const totalKg = summary?.total_kgco2e ?? 0

  if (filesQuery.isLoading) {
    return <p className="text-sm text-slate-600">Loading carbon context...</p>
  }

  if (filesQuery.isError) {
    return (
      <div role="alert" className="panel p-6 text-sm text-red-700">
        Unable to load project files. {getErrorMessage(filesQuery.error)}
      </div>
    )
  }

  if (!hasIfcFile) {
    return (
      <div className="panel p-6 text-sm text-slate-600">
        Upload an IFC file in the Files tab to see the embodied carbon summary.
      </div>
    )
  }

  if (carbonQuery.isLoading) {
    return <p className="text-sm text-slate-600">Loading embodied carbon summary...</p>
  }

  if (carbonQuery.isError || !summary) {
    return (
      <div role="alert" className="panel p-6 text-sm text-red-700">
        Unable to load the carbon summary. {getErrorMessage(carbonQuery.error)}
      </div>
    )
  }

  return (
    <section className="space-y-4">
      <div className="grid gap-3 md:grid-cols-2 xl:grid-cols-4">
        <div className="panel p-4">
          <p className="text-xs font-semibold uppercase tracking-wide text-slate-500">Total kgCO2e (A1-A3)</p>
          <p className="mt-2 text-2xl font-bold text-ink">{totalKg.toFixed(2)}</p>
          <p className="text-xs text-slate-500">{(totalKg / 1000).toFixed(3)} t CO2e</p>
        </div>
        <div className="panel p-4">
          <p className="text-xs font-semibold uppercase tracking-wide text-slate-500">Top material</p>
          <p className="mt-2 text-2xl font-bold text-ink">{topMaterial}</p>
        </div>
        <div className="panel p-4">
          <p className="text-xs font-semibold uppercase tracking-wide text-slate-500">Elements with a factor</p>
          <p className="mt-2 text-2xl font-bold text-ink">
            {summary.matched_count} / {summary.rows.length}
          </p>
        </div>
        <div className="panel p-4">
          <p className="text-xs font-semibold uppercase tracking-wide text-slate-500">Module D (reported apart)</p>
          <p className="mt-2 text-2xl font-bold text-ink">
            {summary.total_module_d_kgco2e != null ? summary.total_module_d_kgco2e.toFixed(2) : 'n/a'}
          </p>
        </div>
      </div>

      {summary.unmatched_count > 0 && (
        <div role="status" className="panel border-l-4 border-red-400 bg-red-50 p-4 text-sm text-red-900">
          <p className="font-semibold">
            No emission factor applied to {summary.unmatched_count} element(s): they are not included in the total.
          </p>
          <p className="mt-1">Materials without a factor: {summary.unmatched_materials.join(', ')}</p>
          <p className="mt-1 text-xs">
            A tenant admin can import a licensed emission-factor dataset (Administration &gt; Emission factors), then
            recalculate.
          </p>
        </div>
      )}

      {materialRows.length > 0 && <CarbonChart rows={materialRows} />}

      <div className="panel overflow-x-auto p-4">
        <h4 className="text-sm font-semibold text-ink">Elements and emission factors</h4>
        <table className="mt-3 w-full text-left text-sm">
          <thead className="text-xs uppercase tracking-wide text-slate-500">
            <tr>
              <th className="py-2 pr-3">Material</th>
              <th className="py-2 pr-3">Element</th>
              <th className="py-2 pr-3">kgCO2e</th>
              <th className="py-2 pr-3">Source dataset</th>
              <th className="py-2 pr-3">Tier</th>
              <th className="py-2">Conversion</th>
            </tr>
          </thead>
          <tbody>
            {summary.rows.map((row, index) => {
              const source = factorLabel(row)
              return (
                <tr key={row.id ?? index} className="border-t border-slate-100 align-top">
                  <td className="py-2 pr-3 font-medium text-ink">{row.material}</td>
                  <td className="py-2 pr-3 text-slate-600">{row.ifc_type ?? '-'}</td>
                  <td className="py-2 pr-3">
                    {row.carbon_kgco2e != null ? (
                      row.carbon_kgco2e.toFixed(2)
                    ) : (
                      <span className="font-semibold text-red-700" title={row.calculation_note ?? undefined}>
                        {STATUS_LABELS[row.status]}
                      </span>
                    )}
                  </td>
                  <td className="py-2 pr-3 text-slate-600">
                    {source ? (
                      <>
                        {source}
                        {row.licence_name && <span className="block text-xs text-slate-500">Licence: {row.licence_name}</span>}
                      </>
                    ) : (
                      <span className="text-xs text-slate-500">{row.calculation_note ?? '-'}</span>
                    )}
                  </td>
                  <td className="py-2 pr-3 text-slate-600">{row.data_quality_tier ? TIER_LABELS[row.data_quality_tier] : '-'}</td>
                  <td className="py-2 text-xs text-slate-500">{row.unit_conversion ?? '-'}</td>
                </tr>
              )
            })}
          </tbody>
        </table>
      </div>

      <div className="flex flex-wrap justify-end gap-2">
        <Can permission="carbon.recompute" projectId={projectId}>
          <button
            type="button"
            className="rounded-lg border border-slate-200 px-3 py-2 text-xs font-semibold text-slate-600 hover:border-slate-300 hover:text-ink disabled:opacity-60"
            disabled={recalculateMutation.isPending}
            onClick={() => recalculateMutation.mutate()}
          >
            {recalculateMutation.isPending ? 'Recalculating...' : 'Recalculate'}
          </button>
        </Can>
        <Can permission="carbon.export" projectId={projectId}>
          <button
            type="button"
            className="rounded-lg border border-slate-200 px-3 py-2 text-xs font-semibold text-slate-600 hover:border-slate-300 hover:text-ink"
            onClick={() => {
              downloadBlob(new Blob([carbonSummaryToCsv(summary)], { type: 'text/csv' }), `project-${projectId}-carbon.csv`)
            }}
          >
            Export (CSV)
          </button>
        </Can>
      </div>
      {recalculateMutation.isError && (
        <p role="alert" className="text-sm font-medium text-red-600">
          {getErrorMessage(recalculateMutation.error)}
        </p>
      )}

      {/* Mandatory transparency note: names the emission-factor datasets actually used (from the API). */}
      <div className="panel border-l-4 border-amber-400 bg-amber-50 p-4 text-sm text-amber-900">
        ⚠️ {summary.disclaimer} Scope covered: A1-A3 (material production).
      </div>
    </section>
  )
}
