import { useState, type FormEvent } from 'react'
import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query'

import {
  createEmissionFactorDataset,
  deleteEmissionFactorDataset,
  getEmissionFactorDatasets,
  getErrorMessage,
  importEmissionFactors,
  recalculateTenantCarbon,
} from '../../services/api'
import type { EmissionFactorDataset } from '../../types'

export const EMISSION_FACTORS_QUERY_KEY = ['emission-factor-datasets'] as const

const CSV_COLUMNS =
  'material_key, declared_unit (kg, t, m3, m2, m, piece), kgco2e_per_unit, data_quality_tier (epd_specific, generic, default); optional: lifecycle_modules, module_d_kgco2e_per_unit, density_kg_m3, category, aliases (separated by |), epd_reference, source_uri'

function usageLabel(dataset: EmissionFactorDataset): string {
  if (dataset.usable) return 'Used for calculations'
  if (!dataset.commercial_use_allowed) return 'Not used: licence does not allow commercial use'
  if (dataset.status !== 'active') return `Not used: ${dataset.status}`
  return 'Not used: outside its validity period'
}

/** Emission-factor datasets of the tenant (carbon.manage_factors): declare, import CSV, delete, recalculate. */
export function EmissionFactors(): JSX.Element {
  const queryClient = useQueryClient()
  const datasetsQuery = useQuery({ queryKey: EMISSION_FACTORS_QUERY_KEY, queryFn: getEmissionFactorDatasets })
  const [name, setName] = useState('')
  const [version, setVersion] = useState('')
  const [licence, setLicence] = useState('')
  const [publisher, setPublisher] = useState('')
  const [sourceUri, setSourceUri] = useState('')
  const [validUntil, setValidUntil] = useState('')
  const [commercialUse, setCommercialUse] = useState(false)
  const invalidate = () => void queryClient.invalidateQueries({ queryKey: EMISSION_FACTORS_QUERY_KEY })

  const createMutation = useMutation({
    mutationFn: () =>
      createEmissionFactorDataset({
        name,
        dataset_version: version,
        licence_name: licence,
        commercial_use_allowed: commercialUse,
        publisher: publisher || null,
        source_uri: sourceUri || null,
        valid_until: validUntil || null,
      }),
    onSuccess: () => {
      setName('')
      setVersion('')
      setLicence('')
      setPublisher('')
      setSourceUri('')
      setValidUntil('')
      setCommercialUse(false)
      invalidate()
    },
  })
  const deleteMutation = useMutation({ mutationFn: deleteEmissionFactorDataset, onSuccess: invalidate })
  const recalculateMutation = useMutation({
    mutationFn: recalculateTenantCarbon,
    onSuccess: () => void queryClient.invalidateQueries({ queryKey: ['carbon-summary'] }),
  })

  const onSubmit = (event: FormEvent) => {
    event.preventDefault()
    createMutation.mutate()
  }
  const input = 'mt-1 w-full rounded-lg border border-slate-200 px-3 py-2 text-sm'

  return (
    <section className="space-y-4" aria-labelledby="emission-factors-title">
      <div>
        <h3 id="emission-factors-title" className="text-lg font-semibold text-ink">
          Emission factors
        </h3>
        <p className="text-sm text-slate-600">
          No emission factor is bundled with the product. Import the datasets your organization is licensed to use (national
          databases, EPDs, commercial databases). Only active datasets, valid today and whose licence allows commercial use
          are used to compute embodied carbon; product-specific EPD factors are preferred over generic and default ones.
        </p>
      </div>

      <form onSubmit={onSubmit} className="panel grid gap-3 p-4 sm:grid-cols-2" aria-label="New emission-factor dataset">
        <label className="text-sm font-medium text-slate-700">
          Dataset name
          <input className={input} required maxLength={200} value={name} onChange={(e) => setName(e.target.value)} />
        </label>
        <label className="text-sm font-medium text-slate-700">
          Version
          <input className={input} required maxLength={100} value={version} onChange={(e) => setVersion(e.target.value)} />
        </label>
        <label className="text-sm font-medium text-slate-700">
          Licence
          <input className={input} required maxLength={200} value={licence} onChange={(e) => setLicence(e.target.value)} />
        </label>
        <label className="text-sm font-medium text-slate-700">
          Publisher
          <input className={input} maxLength={200} value={publisher} onChange={(e) => setPublisher(e.target.value)} />
        </label>
        <label className="text-sm font-medium text-slate-700">
          Source URL
          <input className={input} type="url" value={sourceUri} onChange={(e) => setSourceUri(e.target.value)} />
        </label>
        <label className="text-sm font-medium text-slate-700">
          Valid until
          <input className={input} type="date" value={validUntil} onChange={(e) => setValidUntil(e.target.value)} />
        </label>
        <label className="flex items-start gap-2 text-sm font-medium text-slate-700 sm:col-span-2">
          <input type="checkbox" className="mt-1" checked={commercialUse} onChange={(e) => setCommercialUse(e.target.checked)} />
          <span>
            The licence allows using these factors in a commercial product
            <span className="block text-xs font-normal text-slate-500">
              Check the publisher&apos;s terms. Without this, the dataset is stored but never used for calculations.
            </span>
          </span>
        </label>
        <div className="sm:col-span-2">
          <button
            type="submit"
            className="rounded-lg bg-accent px-4 py-2 text-sm font-semibold text-white disabled:opacity-60"
            disabled={createMutation.isPending}
          >
            Create dataset
          </button>
        </div>
        {createMutation.isError && (
          <p role="alert" className="text-sm font-medium text-red-600 sm:col-span-2">
            {getErrorMessage(createMutation.error)}
          </p>
        )}
      </form>

      <p className="text-xs text-slate-500">CSV columns (header row, UTF-8, comma or semicolon): {CSV_COLUMNS}.</p>

      {datasetsQuery.isLoading && <p className="text-sm text-slate-600">Loading datasets...</p>}
      {datasetsQuery.isError && (
        <p role="alert" className="text-sm font-medium text-red-600">
          Unable to load emission-factor datasets. {getErrorMessage(datasetsQuery.error)}
        </p>
      )}
      {deleteMutation.isError && (
        <p role="alert" className="text-sm font-medium text-red-600">
          {getErrorMessage(deleteMutation.error)}
        </p>
      )}
      {datasetsQuery.data?.length === 0 && (
        <p className="text-sm text-slate-600">No dataset yet: carbon cannot be computed until one is imported.</p>
      )}
      <ul className="space-y-3">
        {(datasetsQuery.data ?? []).map((dataset) => (
          <DatasetRow
            key={dataset.id}
            dataset={dataset}
            onChanged={invalidate}
            onDelete={() => {
              if (window.confirm(`Delete the dataset "${dataset.name} ${dataset.dataset_version}" and its factors?`)) {
                deleteMutation.mutate(dataset.id)
              }
            }}
          />
        ))}
      </ul>

      <div className="panel flex flex-wrap items-center justify-between gap-3 p-4">
        <p className="text-sm text-slate-600">
          After an import, recalculate the carbon of every project from the quantities already extracted from their IFC
          models.
        </p>
        <button
          type="button"
          className="rounded-lg border border-slate-200 px-3 py-2 text-sm font-semibold text-slate-700 disabled:opacity-60"
          disabled={recalculateMutation.isPending}
          onClick={() => recalculateMutation.mutate()}
        >
          Recalculate all projects
        </button>
        {recalculateMutation.data && (
          <p role="status" className="w-full text-sm text-slate-700">
            {recalculateMutation.data.matched} element(s) with a factor, {recalculateMutation.data.no_factor} without
            factor, {recalculateMutation.data.no_quantity} without usable quantity ({recalculateMutation.data.projects}{' '}
            project(s)).
          </p>
        )}
        {recalculateMutation.isError && (
          <p role="alert" className="w-full text-sm font-medium text-red-600">
            {getErrorMessage(recalculateMutation.error)}
          </p>
        )}
      </div>
    </section>
  )
}

function DatasetRow({
  dataset,
  onChanged,
  onDelete,
}: {
  dataset: EmissionFactorDataset
  onChanged: () => void
  onDelete: () => void
}): JSX.Element {
  const [replace, setReplace] = useState(false)
  const importMutation = useMutation({
    mutationFn: (file: File) => importEmissionFactors(dataset.id, file, replace),
    onSuccess: onChanged,
  })

  return (
    <li className="panel space-y-3 p-4">
      <div className="flex flex-wrap items-start justify-between gap-3">
        <div className="min-w-0 flex-1">
          <p className="font-semibold text-ink">
            {dataset.name} <span className="text-sm font-normal text-slate-500">{dataset.dataset_version}</span>
          </p>
          <p className="text-sm text-slate-600">
            Licence: {dataset.licence_name}
            {dataset.publisher ? ` · ${dataset.publisher}` : ''}
            {dataset.valid_until ? ` · valid until ${dataset.valid_until}` : ''}
          </p>
          <p className="text-xs text-slate-500">
            {dataset.factor_count} factor(s) ·{' '}
            <span className={dataset.usable ? 'font-semibold text-emerald-700' : 'font-semibold text-red-600'}>
              {usageLabel(dataset)}
            </span>
          </p>
        </div>
        <button type="button" className="text-sm font-semibold text-red-600" onClick={onDelete}>
          Delete
        </button>
      </div>
      <div className="flex flex-wrap items-end gap-4">
        <label className="text-sm font-medium text-slate-700">
          Import factors (CSV)
          <input
            type="file"
            accept=".csv,text/csv"
            className="mt-1 block text-sm"
            disabled={importMutation.isPending}
            onChange={(event) => {
              const file = event.target.files?.[0]
              if (file) importMutation.mutate(file)
              event.target.value = ''
            }}
          />
        </label>
        <label className="flex items-center gap-2 text-sm text-slate-700">
          <input type="checkbox" checked={replace} onChange={(e) => setReplace(e.target.checked)} />
          Replace the current factors
        </label>
      </div>
      {importMutation.data && (
        <p role="status" className="text-sm text-slate-700">
          Imported {importMutation.data.imported} factor(s).
        </p>
      )}
      {importMutation.isError && (
        <p role="alert" className="text-sm font-medium text-red-600">
          {getErrorMessage(importMutation.error)}
        </p>
      )}
    </li>
  )
}
