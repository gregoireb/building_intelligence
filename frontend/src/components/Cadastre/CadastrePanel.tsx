import { useQuery } from '@tanstack/react-query'

import { getCadastreKml, getCadastreSummary } from '../../services/api'
import type { CadastreSummary } from '../../types'

interface CadastrePanelProps {
  projectId: number
}

function formatSurface(value: number | null | undefined): string {
  if (typeof value !== 'number' || Number.isNaN(value)) {
    return 'Unknown'
  }
  return `${value.toFixed(2)} m2`
}

function formatCoordinates(summary: CadastreSummary | undefined): string {
  const lat = summary?.coordinates?.lat
  const lon = summary?.coordinates?.lon
  if (typeof lat !== 'number' || typeof lon !== 'number') {
    return 'Unknown'
  }
  return `${lat.toFixed(9)}, ${lon.toFixed(9)}`
}

function formatStatusLabel(status: string): string {
  switch (status) {
    case 'available':
      return 'Disponible'
    case 'pending':
      return 'En cours'
    case 'failed':
      return 'Echec'
    case 'unavailable':
      return 'Sans donnees'
    default:
      return 'Non lance'
  }
}

function countVertices(summary: CadastreSummary | undefined): string {
  const geometry = summary?.parcel_geometry
  if (!geometry) {
    return 'Unknown'
  }

  if (geometry.type === 'Polygon') {
    const rings = Array.isArray(geometry.coordinates) ? geometry.coordinates : []
    const outerRing = Array.isArray(rings[0]) ? rings[0] : []
    return `${outerRing.length} vertices`
  }

  if (geometry.type === 'MultiPolygon') {
    const polygons = Array.isArray(geometry.coordinates) ? geometry.coordinates : []
    let total = 0
    for (const polygon of polygons) {
      if (Array.isArray(polygon) && Array.isArray(polygon[0])) {
        total += polygon[0].length
      }
    }
    return total > 0 ? `${total} vertices` : 'Unknown'
  }

  return 'Unknown'
}

function statusClasses(status: string): string {
  switch (status) {
    case 'available':
      return 'bg-emerald-50 text-emerald-700 border border-emerald-200'
    case 'pending':
      return 'bg-amber-50 text-amber-700 border border-amber-200'
    case 'failed':
      return 'bg-red-50 text-red-700 border border-red-200'
    default:
      return 'bg-slate-100 text-slate-700 border border-slate-200'
  }
}

function InfoCard({ label, value }: { label: string; value: string }): JSX.Element {
  return (
    <div className="panel p-4">
      <p className="text-xs font-semibold uppercase tracking-wide text-slate-500">{label}</p>
      <p className="mt-2 text-sm font-medium text-ink">{value}</p>
    </div>
  )
}

export function CadastrePanel({ projectId }: CadastrePanelProps): JSX.Element {
  const cadastreQuery = useQuery({
    queryKey: ['cadastre-summary', projectId],
    queryFn: () => getCadastreSummary(projectId),
    enabled: Number.isFinite(projectId),
  })

  if (cadastreQuery.isLoading) {
    return <p className="text-sm text-slate-600">Loading cadastre context...</p>
  }

  if (cadastreQuery.isError || !cadastreQuery.data) {
    return (
      <div className="panel p-6 text-sm text-slate-600">
        Unable to load the cadastral summary for this project.
      </div>
    )
  }

  const summary = cadastreQuery.data
  const isAvailable = summary.status === 'available'

  const downloadKml = async (): Promise<void> => {
    const blob = await getCadastreKml(projectId)
    const url = URL.createObjectURL(blob)
    const link = document.createElement('a')
    link.href = url
    link.download = `${summary.cadastral_reference || `project-${projectId}`}.kml`
    link.click()
    window.setTimeout(() => URL.revokeObjectURL(url), 0)
  }

  return (
    <section className="space-y-4">
      <div className="panel p-5">
        <div className="flex flex-col gap-3 md:flex-row md:items-start md:justify-between">
          <div className="space-y-1">
            <h3 className="text-lg font-semibold text-ink">Cadastre</h3>
            <p className="text-sm text-slate-600">
              Donnees enrichies depuis <span className="font-medium text-slate-700">{summary.source}</span>.
            </p>
          </div>
          <span className={`inline-flex w-fit rounded-full px-3 py-1 text-xs font-semibold ${statusClasses(summary.status)}`}>
            {formatStatusLabel(summary.status)}
          </span>
        </div>

        {summary.error_message && (
          <div className="mt-4 rounded-xl border border-red-200 bg-red-50 px-4 py-3 text-sm text-red-700">
            {summary.error_message}
          </div>
        )}

        {!isAvailable && !summary.error_message && (
          <div className="mt-4 rounded-xl border border-slate-200 bg-slate-50 px-4 py-3 text-sm text-slate-600">
            Les informations cadastrales ne sont pas encore disponibles pour ce projet.
          </div>
        )}
      </div>

      {isAvailable && (
        <>
          <div className="grid gap-3 md:grid-cols-2 xl:grid-cols-3">
            <InfoCard label="Adresse normalisee" value={summary.normalized_address ?? 'Unknown'} />
            <InfoCard label="Reference cadastrale" value={summary.cadastral_reference ?? 'Unknown'} />
            <InfoCard label="Coordonnees" value={formatCoordinates(summary)} />
            <InfoCard label="Surface parcelle" value={formatSurface(summary.surface_m2)} />
            <InfoCard label="Libelle parcelle" value={summary.parcel_label ?? 'Unknown'} />
            <InfoCard label="Polygone" value={summary.has_parcel_geometry ? countVertices(summary) : 'Unavailable'} />
          </div>

          {summary.has_parcel_geometry && (
            <div className="panel p-5">
              <div className="flex flex-col gap-3 md:flex-row md:items-center md:justify-between">
                <div>
                  <h4 className="text-sm font-semibold text-ink">Export parcelle</h4>
                  <p className="mt-1 text-sm text-slate-600">
                    Le polygone cadastral est disponible en GeoJSON ci-dessous et en KML pour Google Earth.
                  </p>
                </div>
                <button
                  type="button"
                  onClick={() => void downloadKml()}
                  className="inline-flex w-fit items-center rounded-xl bg-accent px-4 py-2 text-sm font-semibold text-white"
                >
                  Download KML
                </button>
              </div>

              {summary.parcel_geometry && (
                <details className="mt-4 rounded-xl border border-slate-200 bg-slate-50 p-4">
                  <summary className="cursor-pointer text-sm font-semibold text-slate-700">
                    Voir le polygone GeoJSON
                  </summary>
                  <pre className="mt-3 overflow-x-auto rounded-lg bg-slate-900 p-4 text-xs text-slate-100">
                    {JSON.stringify(summary.parcel_geometry, null, 2)}
                  </pre>
                </details>
              )}
            </div>
          )}
        </>
      )}
    </section>
  )
}
