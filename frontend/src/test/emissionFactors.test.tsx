import { screen, waitFor } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import { beforeEach, describe, expect, it, vi } from 'vitest'

import { CarbonDashboard } from '../components/CarbonDashboard/CarbonDashboard'
import { Admin } from '../pages/Admin'
import * as api from '../services/api'
import { carbonSummaryToCsv } from '../services/export'
import type { CarbonSummary, EmissionFactorDataset, FileResponse } from '../types'
import { makeAccess, ROLE_PERMISSIONS } from './fixtures'
import { renderWithProviders } from './render'

vi.mock('../services/api', async (importOriginal) => {
  const actual = await importOriginal<typeof import('../services/api')>()
  return {
    ...actual,
    getEmissionFactorDatasets: vi.fn(),
    importEmissionFactors: vi.fn(),
    recalculateTenantCarbon: vi.fn(),
    getFiles: vi.fn(),
    getCarbonSummary: vi.fn(),
    recalculateProjectCarbon: vi.fn(),
  }
})

const mocked = vi.mocked(api)

// Fake test values, not real emission factors.
const DATASETS: EmissionFactorDataset[] = [
  {
    id: 1,
    name: 'Test factors',
    dataset_version: '0.1',
    licence_name: 'Test licence',
    commercial_use_allowed: true,
    status: 'active',
    usable: true,
    factor_count: 12,
    created_at: '2026-12-01T00:00:00Z',
    updated_at: '2026-12-01T00:00:00Z',
  },
  {
    id: 2,
    name: 'Research only',
    dataset_version: '2',
    licence_name: 'Non-commercial',
    commercial_use_allowed: false,
    status: 'active',
    usable: false,
    factor_count: 3,
    created_at: '2026-12-01T00:00:00Z',
    updated_at: '2026-12-01T00:00:00Z',
  },
]

const SUMMARY: CarbonSummary = {
  project_id: 7,
  total_kgco2e: 200,
  total_module_d_kgco2e: null,
  matched_count: 1,
  unmatched_count: 1,
  unmatched_materials: ['Test glass'],
  datasets_used: [{ dataset_name: 'Test factors', dataset_version: '0.1', licence_name: 'Test licence', rows: 1 }],
  rows: [
    {
      id: 1,
      material: 'Test concrete',
      ifc_type: 'IfcWall',
      volume_m3: 2,
      status: 'matched',
      carbon_kgco2e: 200,
      factor_source: 'Test factors 0.1',
      dataset_name: 'Test factors',
      dataset_version: '0.1',
      licence_name: 'Test licence',
      data_quality_tier: 'epd_specific',
      declared_unit: 'm3',
      unit_conversion: 'volume 2 m3 from the model',
    },
    {
      id: 2,
      material: 'Test glass',
      ifc_type: 'IfcWindow',
      volume_m3: 1,
      status: 'no_factor',
      carbon_kgco2e: null,
      calculation_note: "No emission factor for material 'Test glass' in the usable datasets.",
    },
  ],
  disclaimer: 'Emission factors from: Test factors 0.1 (licence: Test licence). Indicative.',
}

const IFC_FILE = { id: 3, filename: 'model.ifc', file_type: 'ifc' } as FileResponse

beforeEach(() => {
  vi.clearAllMocks()
  mocked.getEmissionFactorDatasets.mockResolvedValue(DATASETS)
  mocked.getFiles.mockResolvedValue([IFC_FILE])
  mocked.getCarbonSummary.mockResolvedValue(SUMMARY)
})

describe('emission factors administration', () => {
  it('lists datasets with their usage and imports a CSV', async () => {
    mocked.importEmissionFactors.mockResolvedValue({ dataset_id: 1, imported: 4, replaced: false, factor_count: 16 })
    renderWithProviders(<Admin />, {
      access: makeAccess('tenant_admin', [], { modules: ['core', 'carbon'] }),
      route: '/admin/emission-factors',
      path: '/admin/:section',
    })
    expect(await screen.findByRole('link', { name: 'Emission factors' })).toBeInTheDocument()
    expect(await screen.findByText('Used for calculations')).toBeInTheDocument()
    expect(screen.getByText('Not used: licence does not allow commercial use')).toBeInTheDocument()

    const csv = new File(['material_key,declared_unit,kgco2e_per_unit,data_quality_tier\nx,kg,1,default\n'], 'f.csv', {
      type: 'text/csv',
    })
    await userEvent.upload(screen.getAllByLabelText('Import factors (CSV)')[0], csv)
    await waitFor(() => expect(mocked.importEmissionFactors).toHaveBeenCalledWith(1, csv, false))
    expect(await screen.findByText('Imported 4 factor(s).')).toBeInTheDocument()
  })

  it('is hidden without the carbon module', () => {
    renderWithProviders(<Admin />, {
      access: makeAccess('tenant_admin', [], { modules: ['core'] }),
      route: '/admin/users',
      path: '/admin/:section',
    })
    expect(screen.queryByRole('link', { name: 'Emission factors' })).not.toBeInTheDocument()
  })
})

describe('carbon dashboard', () => {
  it('shows the source dataset, the tier, the no-factor state and the datasets in the disclaimer', async () => {
    mocked.recalculateProjectCarbon.mockResolvedValue(SUMMARY)
    renderWithProviders(<CarbonDashboard projectId={7} />, {
      access: makeAccess('member', [{ id: 7, role: 'inspector', permissions: ROLE_PERMISSIONS.inspector }]),
    })
    expect(await screen.findByText('Test factors 0.1')).toBeInTheDocument()
    expect(screen.getByText('EPD (product-specific)')).toBeInTheDocument()
    expect(screen.getByText('No factor')).toBeInTheDocument()
    expect(screen.getByText(/Materials without a factor: Test glass/)).toBeInTheDocument()
    expect(screen.getByText(/Emission factors from: Test factors 0.1 \(licence: Test licence\)/)).toBeInTheDocument()
    expect(screen.queryByText(/ICE/)).not.toBeInTheDocument()

    await userEvent.click(screen.getByRole('button', { name: 'Recalculate' }))
    await waitFor(() => expect(mocked.recalculateProjectCarbon).toHaveBeenCalledWith(7))
    expect(screen.queryByRole('button', { name: 'Export (CSV)' })).not.toBeInTheDocument()
  })

  it('exports the factor provenance and the unmatched materials as CSV', () => {
    const csv = carbonSummaryToCsv(SUMMARY)
    const [header, first, second] = csv.split('\n')
    expect(header).toContain('dataset_name,dataset_version,licence_name,data_quality_tier')
    expect(first).toContain('Test factors,0.1,Test licence,epd_specific')
    expect(second.startsWith('Test glass,IfcWindow,,1,no_factor,,')).toBe(true)
    expect(csv).toContain('# No emission factor applied for: Test glass')
  })
})
