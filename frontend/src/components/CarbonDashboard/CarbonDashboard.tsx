import { useMemo } from 'react'
import { useQuery } from '@tanstack/react-query'

import { getCarbonSummary, getErrorMessage, getFiles } from '../../services/api'
import { carbonSummaryToCsv, downloadBlob } from '../../services/export'
import { Can } from '../auth/Can'
import type { CarbonRow } from '../../types'
import { CarbonChart } from './CarbonChart'

interface CarbonDashboardProps {
  projectId: number
}

function aggregateByMaterial(rows: CarbonRow[]): CarbonRow[] {
  const grouped = new Map<string, CarbonRow>()
  for (const row of rows) {
    const key = row.material.trim() || 'unknown'
    const previous = grouped.get(key)
    if (previous) {
      grouped.set(key, {
        ...previous,
        volume_m3: previous.volume_m3 + row.volume_m3,
        carbon_kgco2e: previous.carbon_kgco2e + row.carbon_kgco2e,
      })
    } else {
      grouped.set(key, { ...row, material: key })
    }
  }
  return [...grouped.values()].sort((left, right) => right.carbon_kgco2e - left.carbon_kgco2e)
}

export function CarbonDashboard({ projectId }: CarbonDashboardProps): JSX.Element {
  const filesQuery = useQuery({
    queryKey: ['project-files-carbon', projectId],
    queryFn: () => getFiles(projectId),
  })

  const carbonQuery = useQuery({
    queryKey: ['carbon-summary', projectId],
    queryFn: () => getCarbonSummary(projectId),
    enabled: Boolean(filesQuery.data?.some((file) => file.file_type.toLowerCase() === 'ifc')),
  })

  const hasIfcFile = (filesQuery.data ?? []).some((file) => file.file_type.toLowerCase() === 'ifc')
  const materialRows = useMemo(() => aggregateByMaterial(carbonQuery.data?.rows ?? []), [carbonQuery.data?.rows])
  const topMaterial = materialRows[0]?.material ?? 'n/a'
  const totalKg = carbonQuery.data?.total_kgco2e ?? 0
  const totalTonnes = totalKg / 1000
  const ifcElementsCount = carbonQuery.data?.rows.length ?? 0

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
    return <p className="text-sm text-slate-600">Calculating embodied carbon summary...</p>
  }

  if (carbonQuery.isError) {
    return (
      <div role="alert" className="panel p-6 text-sm text-red-700">
        Unable to compute the carbon summary. {getErrorMessage(carbonQuery.error)}
      </div>
    )
  }

  return (
    <section className="space-y-4">
      <div className="grid gap-3 md:grid-cols-2 xl:grid-cols-4">
        <div className="panel p-4">
          <p className="text-xs font-semibold uppercase tracking-wide text-slate-500">Total kgCO2e</p>
          <p className="mt-2 text-2xl font-bold text-ink">{totalKg.toFixed(2)}</p>
        </div>
        <div className="panel p-4">
          <p className="text-xs font-semibold uppercase tracking-wide text-slate-500">Total tonnes CO2e</p>
          <p className="mt-2 text-2xl font-bold text-ink">{totalTonnes.toFixed(3)}</p>
        </div>
        <div className="panel p-4">
          <p className="text-xs font-semibold uppercase tracking-wide text-slate-500">Top material</p>
          <p className="mt-2 text-2xl font-bold text-ink">{topMaterial}</p>
        </div>
        <div className="panel p-4">
          <p className="text-xs font-semibold uppercase tracking-wide text-slate-500">IFC elements analyzed</p>
          <p className="mt-2 text-2xl font-bold text-ink">{ifcElementsCount}</p>
        </div>
      </div>

      <CarbonChart rows={materialRows} />

      {carbonQuery.data && (
        <Can permission="carbon.export" projectId={projectId}>
          <div className="flex justify-end">
            <button
              type="button"
              className="rounded-lg border border-slate-200 px-3 py-2 text-xs font-semibold text-slate-600 hover:border-slate-300 hover:text-ink"
              onClick={() => {
                const csv = carbonSummaryToCsv(carbonQuery.data)
                downloadBlob(new Blob([csv], { type: 'text/csv' }), `project-${projectId}-carbon.csv`)
              }}
            >
              Export (CSV)
            </button>
          </div>
        </Can>
      )}

      {/* Mandatory transparency note: carbon estimates are indicative and not certifiable without EPDs. */}
      <div className="panel border-l-4 border-amber-400 bg-amber-50 p-4 text-sm text-amber-900">
        ⚠️ Indicative estimate based on generic ICE Database v3 factors. Not certifiable without supplier EPDs.
        ESRS E1-6 indicator. Scope covered: A1-A3 (material production).
      </div>
    </section>
  )
}
