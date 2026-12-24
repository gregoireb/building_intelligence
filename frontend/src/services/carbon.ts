import type { CarbonRow, CarbonStatus, DataQualityTier } from '../types'

export interface MaterialTotal {
  material: string
  carbon_kgco2e: number
  volume_m3: number
}

/** A1-A3 totals per material of the rows with a factor, largest first. */
export function aggregateMatchedByMaterial(rows: CarbonRow[]): MaterialTotal[] {
  const grouped = new Map<string, MaterialTotal>()
  for (const row of rows) {
    if (row.status !== 'matched' || row.carbon_kgco2e == null) continue
    const key = row.material.trim() || 'unknown'
    const previous = grouped.get(key) ?? { material: key, carbon_kgco2e: 0, volume_m3: 0 }
    grouped.set(key, {
      material: key,
      carbon_kgco2e: previous.carbon_kgco2e + row.carbon_kgco2e,
      volume_m3: previous.volume_m3 + (row.volume_m3 ?? 0),
    })
  }
  return [...grouped.values()].sort((left, right) => right.carbon_kgco2e - left.carbon_kgco2e)
}

export const TIER_LABELS: Record<DataQualityTier, string> = {
  epd_specific: 'EPD (product-specific)',
  generic: 'Generic',
  default: 'Default',
}

export const STATUS_LABELS: Record<CarbonStatus, string> = {
  matched: 'Factor applied',
  no_factor: 'No factor',
  no_quantity: 'No usable quantity',
  pending: 'Not calculated',
}

/** "Dataset v (licence)" of a row, or null when no factor was applied. */
export function factorLabel(row: CarbonRow): string | null {
  if (row.status !== 'matched' || !row.dataset_name) return null
  return [row.dataset_name, row.dataset_version].filter(Boolean).join(' ')
}
