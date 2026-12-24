import { render, screen } from '@testing-library/react'
import { describe, expect, it } from 'vitest'

import { answerSupportBadge } from '../../services/api'
import type { AnswerStatus, AnswerSupport, ChatMessage } from '../../types'
import { MessageBubble } from './MessageBubble'

function support(status: AnswerStatus, sourceCount = 0): AnswerSupport {
  return {
    policy_version: 'answer-policy-v1',
    status,
    abstained: status === 'unsupported',
    source_count: sourceCount,
    cited_chunk_ids: [],
    checks: [],
  }
}

function message(overrides: Partial<ChatMessage>): ChatMessage {
  return { id: 1, role: 'assistant', content: 'Answer', sources: [], created_at: '2026-01-01', ...overrides }
}

describe('answer support badge', () => {
  it('shows the number of supporting sources on supported answers', () => {
    render(<MessageBubble message={message({ support: support('supported', 3) })} />)
    expect(screen.getByTestId('answer-support-badge')).toHaveTextContent('Supported by 3 sources')
  })

  it('uses the singular for one source', () => {
    expect(answerSupportBadge(support('supported', 1))?.label).toBe('Supported by 1 source')
  })

  it('flags partially supported answers', () => {
    render(<MessageBubble message={message({ support: support('partially_supported', 1) })} />)
    expect(screen.getByTestId('answer-support-badge')).toHaveTextContent('Partially supported')
  })

  it('marks abstentions as having no supporting source', () => {
    const abstained = message({
      content: 'The project documents do not support an answer to this question.',
      provenance: { ai_generated: false, reply_kind: 'canned', system: 'Building Intelligence' },
      support: support('unsupported'),
    })
    render(<MessageBubble message={abstained} />)
    expect(screen.getByTestId('answer-support-badge')).toHaveTextContent('No supporting source')
  })

  it('falls back to the status stored in the provenance', () => {
    const fromProvenance = message({
      provenance: { ai_generated: true, system: 'Building Intelligence', answer_support: support('supported', 2) },
    })
    render(<MessageBubble message={fromProvenance} />)
    expect(screen.getByTestId('answer-support-badge')).toHaveTextContent('Supported by 2 sources')
  })

  it('shows no badge on user messages or answers without a status', () => {
    const { rerender } = render(<MessageBubble message={message({ role: 'user', support: support('supported', 1) })} />)
    expect(screen.queryByTestId('answer-support-badge')).not.toBeInTheDocument()
    rerender(<MessageBubble message={message({})} />)
    expect(screen.queryByTestId('answer-support-badge')).not.toBeInTheDocument()
  })
})
