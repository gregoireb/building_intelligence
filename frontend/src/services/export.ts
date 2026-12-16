import type { CarbonSummary } from '../types'

function csvCell(value: string | number): string {
  const text = String(value)
  return /[",\n\r]/.test(text) ? `"${text.replace(/"/g, '""')}"` : text
}

/** Carbon summary rows as CSV (one row per IFC element), with the disclaimer as a trailing comment. */
export function carbonSummaryToCsv(summary: CarbonSummary): string {
  const lines = [['material', 'volume_m3', 'carbon_kgco2e', 'factor_source'].join(',')]
  for (const row of summary.rows) {
    lines.push([row.material, row.volume_m3, row.carbon_kgco2e, row.factor_source].map(csvCell).join(','))
  }
  lines.push(['total', '', summary.total_kgco2e, ''].map(csvCell).join(','))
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
