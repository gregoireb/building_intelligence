import { useEffect, useMemo, useRef, useState } from 'react'
import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query'

import { clearChat, getChatHistory, sendMessage } from '../../services/api'
import type { ChatMessage } from '../../types'
import { MessageBubble } from './MessageBubble'
import { SuggestedQuestions } from './SuggestedQuestions'

interface ChatProps {
  projectId: number
}

const DEFAULT_SUGGESTED_QUESTIONS = [
  'What structural defects were observed on the upper floors?',
  'What is the estimated embodied carbon of this building?',
  'Which materials are most at risk of corrosion?',
]

export function Chat({ projectId }: ChatProps): JSX.Element {
  const queryClient = useQueryClient()
  const [input, setInput] = useState('')
  const [latestRouteUsed, setLatestRouteUsed] = useState<string | undefined>(undefined)
  const scrollRef = useRef<HTMLDivElement | null>(null)

  const historyQuery = useQuery({
    queryKey: ['chat-history', projectId],
    queryFn: () => getChatHistory(projectId),
  })

  const sendMutation = useMutation({
    mutationFn: (question: string) => sendMessage(projectId, question),
    onSuccess: (response) => {
      setInput('')
      setLatestRouteUsed(response.route_used)
      void queryClient.invalidateQueries({ queryKey: ['chat-history', projectId] })
    },
  })

  const clearMutation = useMutation({
    mutationFn: () => clearChat(projectId),
    onSuccess: () => {
      setLatestRouteUsed(undefined)
      void queryClient.invalidateQueries({ queryKey: ['chat-history', projectId] })
    },
  })

  const messages = useMemo<ChatMessage[]>(() => historyQuery.data ?? [], [historyQuery.data])
  const latestAssistantMessageId = useMemo(() => {
    const assistant = [...messages].reverse().find((message) => message.role === 'assistant')
    return assistant?.id
  }, [messages])
  const suggestions = DEFAULT_SUGGESTED_QUESTIONS

  useEffect(() => {
    if (scrollRef.current) {
      scrollRef.current.scrollTop = scrollRef.current.scrollHeight
    }
  }, [messages, sendMutation.isPending])

  async function handleSend(): Promise<void> {
    const question = input.trim()
    if (!question) {
      return
    }
    await sendMutation.mutateAsync(question)
  }

  return (
    <section className="space-y-4">
      <div className="flex items-center justify-between">
        <h3 className="text-lg font-semibold text-ink">Project chat</h3>
        <button
          type="button"
          className="rounded-lg border border-slate-200 px-3 py-2 text-xs font-semibold text-slate-600 hover:border-red-200 hover:text-red-700"
          onClick={() => {
            void clearMutation.mutateAsync()
          }}
          disabled={clearMutation.isPending}
        >
          {clearMutation.isPending ? 'Clearing...' : 'Clear history'}
        </button>
      </div>

      {!messages.length && (
        <SuggestedQuestions
          questions={suggestions}
          onSelect={(question) => {
            setInput(question)
          }}
        />
      )}

      <div ref={scrollRef} className="panel max-h-[420px] space-y-3 overflow-y-auto p-4">
        {messages.map((message) => (
          <MessageBubble
            key={message.id}
            message={message}
            routeUsed={message.id === latestAssistantMessageId ? latestRouteUsed : undefined}
          />
        ))}
        {sendMutation.isPending && (
          <div className="flex justify-start">
            <div className="rounded-2xl border border-slate-200 bg-white px-4 py-3 text-sm text-slate-500">
              Generating response...
            </div>
          </div>
        )}
        {!messages.length && !sendMutation.isPending && (
          <p className="text-sm text-slate-500">No conversation yet. Start by asking a question.</p>
        )}
      </div>

      <form
        className="panel p-3"
        onSubmit={(event) => {
          event.preventDefault()
          void handleSend()
        }}
      >
        <div className="flex gap-2">
          <input
            type="text"
            value={input}
            onChange={(event) => setInput(event.target.value)}
            placeholder="Ask about defects, structure, or carbon footprint..."
            className="flex-1 rounded-xl border border-slate-200 px-3 py-2 text-sm"
          />
          <button
            type="submit"
            className="rounded-xl bg-accent px-4 py-2 text-sm font-semibold text-white disabled:opacity-60"
            disabled={sendMutation.isPending || !input.trim()}
          >
            Send
          </button>
        </div>
      </form>
    </section>
  )
}
