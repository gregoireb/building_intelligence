import type { CarbonSummary } from '../types'

function csvCell(value: string | number | null | undefined): string {
  const text = value == null ? '' : String(value)
  return /[",\n\r]/.test(text) ? `"${text.replace(/"/g, '""')}"` : text
}

const CARBON_COLUMNS = [
  'material',
  'ifc_type',
  'element_guid',
  'volume_m3',
  'status',
  'carbon_kgco2e',
  'module_d_kgco2e',
  'dataset_name',
  'dataset_version',
  'licence_name',
  'data_quality_tier',
  'factor_id',
  'declared_unit',
  'quantity_declared',
  'factor_kgco2e_per_unit',
  'unit_conversion',
  'calculation_note',
] as const

/**
 * Carbon summary rows as CSV (one row per IFC element, with the factor provenance), a total line
 * (A1-A3; module D apart) and the disclaimer naming the datasets used as a trailing comment.
 */
export function carbonSummaryToCsv(summary: CarbonSummary): string {
  const lines = [CARBON_COLUMNS.join(',')]
  for (const row of summary.rows) {
    lines.push(CARBON_COLUMNS.map((column) => csvCell(row[column])).join(','))
  }
  const total: Record<string, string | number | null | undefined> = {
    material: 'total (A1-A3, rows with a factor)',
    carbon_kgco2e: summary.total_kgco2e,
    module_d_kgco2e: summary.total_module_d_kgco2e,
  }
  lines.push(CARBON_COLUMNS.map((column) => csvCell(total[column])).join(','))
  if (summary.unmatched_materials.length > 0) {
    lines.push(`# No emission factor applied for: ${summary.unmatched_materials.join('; ')}`)
  }
  if (summary.disclaimer) lines.push(`# ${summary.disclaimer.replace(/\s+/g, ' ')}`)
  return `${lines.join('\n')}\n`
}

/** Save a Blob as a file through a temporary link. */
export function downloadBlob(blob: Blob, filename: string): void {
  const url = URL.createObjectURL(blob)
  const link = document.createElement('a')
  link.href = url
  link.download = filename
  link.click()
  window.setTimeout(() => URL.revokeObjectURL(url), 0)
}
