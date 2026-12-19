import { screen, waitFor } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import { beforeEach, describe, expect, it, vi } from 'vitest'

import { ProjectCorpora } from '../components/Corpora/ProjectCorpora'
import { Admin } from '../pages/Admin'
import * as api from '../services/api'
import type { Corpus, ProjectCorpus } from '../types'
import { makeAccess, ROLE_PERMISSIONS } from './fixtures'
import { renderWithProviders } from './render'

vi.mock('../services/api', async (importOriginal) => {
  const actual = await importOriginal<typeof import('../services/api')>()
  return {
    ...actual,
    getCorpora: vi.fn(),
    getCorpusFiles: vi.fn(),
    getProjectCorpora: vi.fn(),
    setProjectCorpusEnabled: vi.fn(),
  }
})

const mocked = vi.mocked(api)

const PROJECT_CORPORA: ProjectCorpus[] = [
  { id: 1, name: 'Eurocodes', licence_name: 'AFNOR subscription', licensor: 'AFNOR', licence_active: true, enabled: false },
  { id: 2, name: 'DTU', licence_name: 'CSTB', licence_active: false, enabled: true },
]
const CORPUS: Corpus = {
  id: 1,
  name: 'Eurocodes',
  licence_name: 'AFNOR subscription',
  licensor: 'AFNOR',
  licence_expires_at: null,
  licence_active: true,
  file_count: 1,
  chunk_count: 12,
  project_count: 2,
  created_at: '2026-12-01T00:00:00Z',
  updated_at: '2026-12-01T00:00:00Z',
}

beforeEach(() => {
  vi.clearAllMocks()
  mocked.getProjectCorpora.mockResolvedValue(PROJECT_CORPORA)
  mocked.getCorpora.mockResolvedValue([CORPUS])
  mocked.getCorpusFiles.mockResolvedValue([])
})

describe('project norms tab', () => {
  it('lets a project manager toggle corpora and flags expired licences', async () => {
    mocked.setProjectCorpusEnabled.mockResolvedValue({ ...PROJECT_CORPORA[0], enabled: true })
    const permissions = [...ROLE_PERMISSIONS.project_manager, 'corpora.enable_for_project']
    renderWithProviders(<ProjectCorpora projectId={7} />, {
      access: makeAccess('member', [{ id: 7, role: 'project_manager', permissions }]),
    })
    const eurocodes = await screen.findByRole('switch', { name: 'Search Eurocodes' })
    expect(eurocodes).not.toBeChecked()
    expect(screen.getByRole('switch', { name: 'Search DTU' })).toBeChecked()
    expect(screen.getByText(/expired: not searched/)).toBeInTheDocument()

    await userEvent.click(eurocodes)
    await waitFor(() => expect(mocked.setProjectCorpusEnabled).toHaveBeenCalledWith(7, 1, true))
  })

  it('shows read-only corpora to members without the enable permission', async () => {
    mocked.getProjectCorpora.mockResolvedValue([PROJECT_CORPORA[1]])
    renderWithProviders(<ProjectCorpora projectId={7} />, {
      access: makeAccess('member', [{ id: 7, role: 'viewer', permissions: ROLE_PERMISSIONS.viewer }]),
    })
    expect(await screen.findByText('DTU')).toBeInTheDocument()
    expect(screen.queryByRole('switch')).not.toBeInTheDocument()
  })
})

describe('licensed corpora administration', () => {
  it('is offered to tenant admins only when the corpora module is enabled', async () => {
    const { unmount } = renderWithProviders(<Admin />, {
      access: makeAccess('tenant_admin', [], { modules: ['core', 'corpora'] }),
      route: '/admin/corpora',
      path: '/admin/:section',
    })
    expect(await screen.findByRole('link', { name: 'Licensed corpora' })).toBeInTheDocument()
    expect(await screen.findByText('Eurocodes')).toBeInTheDocument()
    expect(screen.getByText(/12 chunk\(s\), enabled in 2 project\(s\)/)).toBeInTheDocument()
    unmount()

    renderWithProviders(<Admin />, {
      access: makeAccess('tenant_admin', [], { modules: ['core'] }),
      route: '/admin/users',
      path: '/admin/:section',
    })
    expect(screen.queryByRole('link', { name: 'Licensed corpora' })).not.toBeInTheDocument()
  })
})

describe('chat sources', () => {
  it('names the corpus and licence of a licensed-corpus source', async () => {
    const { SourceList } = await import('../components/Chat/SourceList')
    renderWithProviders(
      <SourceList
        sources={[
          {
            text: '',
            source_type: 'corpus_chunk',
            source_id: '42',
            corpus: { corpus_id: 1, corpus_name: 'Eurocodes', licence_name: 'AFNOR subscription', licensor: 'AFNOR' },
          },
        ]}
      />,
      { access: makeAccess('member') },
    )
    expect(screen.getByText('NORM - Eurocodes (licensed corpus; licence: AFNOR subscription, AFNOR)')).toBeInTheDocument()
  })
})
