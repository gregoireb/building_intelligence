import { render, screen } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import { beforeEach, describe, expect, it, vi } from 'vitest'

import * as api from '../../services/api'
import * as exportService from '../../services/export'
import { makeAccess, ME_ID, ROLE_PERMISSIONS } from '../../test/fixtures'
import { renderWithProviders } from '../../test/render'
import type { AIProvenance, ChatMessage } from '../../types'
import { Chat } from './Chat'
import { MessageBubble } from './MessageBubble'

vi.mock('../../services/api', async (importOriginal) => {
  const actual = await importOriginal<typeof import('../../services/api')>()
  return { ...actual, getChatHistory: vi.fn(), getProjectMembers: vi.fn(), getAnswerProvenance: vi.fn() }
})
vi.mock('../../services/export', async (importOriginal) => {
  const actual = await importOriginal<typeof import('../../services/export')>()
  return { ...actual, downloadBlob: vi.fn() }
})

const mocked = vi.mocked(api)

const llmProvenance: AIProvenance = {
  schema_version: 2,
  ai_generated: true,
  reply_kind: 'llm_answer',
  generated_by: { provider: 'mistral', model: 'mistral-large-latest', model_version: 'mistral-large-2411' },
  system: 'Building Intelligence',
}

function assistant(id: number, content: string, provenance: AIProvenance | null): ChatMessage {
  return { id, role: 'assistant', content, sources: [], created_at: '2026-01-01', provenance, user_id: ME_ID }
}

beforeEach(() => {
  vi.clearAllMocks()
  mocked.getProjectMembers.mockResolvedValue([])
})

describe('MessageBubble AI marking', () => {
  it('labels LLM answers as AI-generated with the model version reported by the provider', () => {
    render(<MessageBubble message={assistant(2, 'Corrosion on level 2.', llmProvenance)} />)
    expect(screen.getByLabelText('AI-generated answer')).toBeInTheDocument()
    expect(screen.getByText('AI-generated — verify before use')).toBeInTheDocument()
    expect(screen.getByText('(mistral / mistral-large-2411)')).toBeInTheDocument()
  })

  it('keeps the AI label on legacy answers without provenance details', () => {
    render(<MessageBubble message={assistant(2, 'Old answer', null)} />)
    expect(screen.getByText('AI-generated — verify before use')).toBeInTheDocument()
  })

  it('does not label fixed system replies as AI-generated', () => {
    const error: AIProvenance = { ai_generated: false, reply_kind: 'error', system: 'Building Intelligence' }
    render(<MessageBubble message={assistant(3, 'The assistant took too long to answer.', error)} />)
    expect(screen.queryByText('AI-generated — verify before use')).not.toBeInTheDocument()
    expect(screen.getByText('System message (error) — not AI-generated')).toBeInTheDocument()
    expect(screen.getByLabelText('System message, not AI-generated')).toBeInTheDocument()
  })

  it('offers the provenance download in JSON and ZIP', async () => {
    const onDownload = vi.fn()
    render(<MessageBubble message={assistant(2, 'Answer', llmProvenance)} onDownloadProvenance={onDownload} />)
    await userEvent.click(screen.getByRole('button', { name: 'Provenance' }))
    await userEvent.click(screen.getByRole('button', { name: 'Download provenance with source texts (ZIP)' }))
    expect(onDownload.mock.calls).toEqual([['json'], ['zip']])
  })

  it('has no provenance action on user messages', () => {
    const question: ChatMessage = { id: 1, role: 'user', content: 'Q?', sources: [], created_at: '2026-01-01' }
    render(<MessageBubble message={question} onDownloadProvenance={vi.fn()} />)
    expect(screen.queryByRole('button', { name: 'Provenance' })).not.toBeInTheDocument()
  })
})

describe('Chat provenance download', () => {
  it('downloads the bundle of an answer through the API service', async () => {
    mocked.getChatHistory.mockResolvedValue({
      items: [
        { id: 1, role: 'user', content: 'Any corrosion?', sources: [], created_at: '2026-01-01', user_id: ME_ID },
        assistant(2, 'Corrosion on level 2.', llmProvenance),
      ],
      nextCursor: null,
    })
    const blob = new Blob(['{}'], { type: 'application/json' })
    mocked.getAnswerProvenance.mockResolvedValue(blob)
    const access = makeAccess('member', [{ id: 1, role: 'viewer', permissions: ROLE_PERMISSIONS.viewer }])
    renderWithProviders(<Chat projectId={7} />, { access })

    await userEvent.click(await screen.findByRole('button', { name: 'Provenance' }))

    expect(mocked.getAnswerProvenance).toHaveBeenCalledWith(7, 2, 'json')
    expect(vi.mocked(exportService.downloadBlob)).toHaveBeenCalledWith(blob, 'project-7-answer-2-provenance.json')
    expect(screen.getAllByRole('button', { name: 'Provenance' })).toHaveLength(1)
  })
})
