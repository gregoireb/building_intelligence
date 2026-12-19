import { screen, waitFor } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import { beforeEach, describe, expect, it, vi } from 'vitest'

import { AuditExportRetention } from '../components/Admin/AuditExportRetention'
import * as api from '../services/api'
import type { AuditRetention } from '../types'
import { makeAccess } from './fixtures'
import { renderWithProviders } from './render'

vi.mock('../services/api', async (importOriginal) => {
  const actual = await importOriginal<typeof import('../services/api')>()
  return { ...actual, exportAuditEvents: vi.fn(), getAuditRetention: vi.fn(), setAuditRetention: vi.fn() }
})
vi.mock('../services/export', () => ({ downloadBlob: vi.fn() }))

const mocked = vi.mocked(api)
const RETENTION: AuditRetention = { retention_days: 365, is_default: true, default_days: 365, min_days: 30, max_days: 3650 }

beforeEach(() => {
  vi.clearAllMocks()
  mocked.getAuditRetention.mockResolvedValue(RETENTION)
  mocked.exportAuditEvents.mockResolvedValue(new Blob(['id\r\n']))
})

describe('AuditExportRetention', () => {
  it('exports with the table filters and the chosen format', async () => {
    renderWithProviders(<AuditExportRetention action="files.delete" outcome="denied" />, { access: makeAccess('auditor') })
    await userEvent.selectOptions(screen.getByLabelText('Format'), 'jsonl')
    await userEvent.click(screen.getByRole('button', { name: 'Export' }))
    await waitFor(() =>
      expect(mocked.exportAuditEvents).toHaveBeenCalledWith({
        format: 'jsonl',
        since: undefined,
        until: undefined,
        action: 'files.delete',
        outcome: 'denied',
      }),
    )
  })

  it('lets only tenant admins change the retention, within bounds', async () => {
    const { unmount } = renderWithProviders(<AuditExportRetention />, { access: makeAccess('auditor') })
    expect(await screen.findByLabelText('Retention (days)')).toBeDisabled()
    expect(screen.queryByRole('button', { name: 'Save' })).not.toBeInTheDocument()
    unmount()

    mocked.setAuditRetention.mockResolvedValue({ ...RETENTION, retention_days: 90, is_default: false })
    renderWithProviders(<AuditExportRetention />, { access: makeAccess('tenant_admin') })
    const input = await screen.findByLabelText('Retention (days)')
    await userEvent.clear(input)
    await userEvent.type(input, '10')
    expect(screen.getByRole('button', { name: 'Save' })).toBeDisabled()
    await userEvent.clear(input)
    await userEvent.type(input, '90')
    await userEvent.click(screen.getByRole('button', { name: 'Save' }))
    await waitFor(() => expect(mocked.setAuditRetention).toHaveBeenCalledWith(90))
    expect(await screen.findByRole('button', { name: 'Use default (365)' })).toBeInTheDocument()
  })
})
