import { useEffect, useMemo, useRef, useState } from 'react'
import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query'

import { useAccess, useCan } from '../../hooks/useAccess'
import { usePagedList } from '../../hooks/usePagedList'
import { downloadBlob } from '../../services/export'
import {
  clearChat,
  getAnswerProvenance,
  getChatExport,
  getChatHistory,
  getErrorMessage,
  getProjectMembers,
  sendMessage,
} from '../../services/api'
import type { ChatMessage, ChatScope, ProjectMember, ProvenanceBundleFormat } from '../../types'
import { LoadMore } from '../ui/LoadMore'
import { AIDisclosureBanner } from './AIDisclosureBanner'
import { MessageBubble } from './MessageBubble'

interface ChatProps {
  projectId: number
}

function authorName(userId: string | null | undefined, myId: string | undefined, members: ProjectMember[]): string {
  if (!userId) return 'Unknown author (earlier message)'
  if (userId === myId) return 'You'
  const member = members.find((item) => item.user_id === userId)
  return member?.display_name || member?.email || 'Another user'
}

export function Chat({ projectId }: ChatProps): JSX.Element {
  const queryClient = useQueryClient()
  const can = useCan()
  const myId = useAccess().data?.user_id
  const canReadOwn = can('chat.read_own', { projectId })
  const canReadAll = can('chat.read_all', { projectId })
  const canAsk = can('chat.ask', { projectId })
  const canClear = can('chat.clear_own', { projectId })
  const [preferredScope, setPreferredScope] = useState<ChatScope>('own')
  // Auditors can only read every thread; others choose when they hold chat.read_all.
  const scope: ChatScope = !canReadOwn && canReadAll ? 'all' : canReadAll ? preferredScope : 'own'
  const [input, setInput] = useState('')
  const [latestRouteUsed, setLatestRouteUsed] = useState<string | undefined>(undefined)
  const scrollRef = useRef<HTMLDivElement | null>(null)

  // Pages go back in time: the first holds the latest messages, each next one earlier messages.
  const historyQuery = usePagedList({
    queryKey: ['chat-history', projectId, scope],
    fetchPage: (cursor) => getChatHistory(projectId, scope, cursor),
  })

  const membersQuery = useQuery({
    queryKey: ['project-members', projectId],
    queryFn: () => getProjectMembers(projectId),
    enabled: scope === 'all',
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

  const exportMutation = useMutation({
    mutationFn: () => getChatExport(projectId, scope),
    onSuccess: (blob) => downloadBlob(blob, `project-${projectId}-chat${scope === 'all' ? '-all' : ''}.json`),
  })

  const provenanceMutation = useMutation({
    mutationFn: ({ messageId, format }: { messageId: number; format: ProvenanceBundleFormat }) =>
      getAnswerProvenance(projectId, messageId, format),
    onSuccess: (blob, { messageId, format }) =>
      downloadBlob(blob, `project-${projectId}-answer-${messageId}-provenance.${format}`),
  })

  const historyPages = historyQuery.pages
  const messages = useMemo<ChatMessage[]>(
    () => [...historyPages].reverse().flatMap((page) => page.items),
    [historyPages],
  )
  const lastMessageId = messages[messages.length - 1]?.id
  const latestAssistantMessageId = useMemo(() => {
    const assistant = [...messages].reverse().find((message) => message.role === 'assistant')
    return assistant?.id
  }, [messages])

  useEffect(() => {
    if (scrollRef.current) {
      scrollRef.current.scrollTop = scrollRef.current.scrollHeight
    }
    // Only on a new latest message: loading earlier messages keeps the scroll position.
  }, [lastMessageId, sendMutation.isPending])

  function handleSend(): void {
    const question = input.trim()
    if (!question) {
      return
    }
    sendMutation.mutate(question)
  }

  return (
    <section className="space-y-4">
      <div className="flex items-center justify-between">
        <h3 className="text-lg font-semibold text-ink">Project chat</h3>
        <div className="flex flex-wrap items-center gap-2">
          {canReadOwn && canReadAll && (
            <div role="group" aria-label="Conversations to show" className="flex rounded-lg border border-slate-200 p-0.5">
              {(['own', 'all'] as const).map((value) => (
                <button
                  key={value}
                  type="button"
                  aria-pressed={scope === value}
                  onClick={() => setPreferredScope(value)}
                  className={`rounded-md px-3 py-1.5 text-xs font-semibold ${
                    scope === value ? 'bg-accent text-white' : 'text-slate-600 hover:text-ink'
                  }`}
                >
                  {value === 'own' ? 'My conversation' : 'All conversations'}
                </button>
              ))}
            </div>
          )}
          <button
            type="button"
            className="rounded-lg border border-slate-200 px-3 py-2 text-xs font-semibold text-slate-600 hover:border-slate-300 hover:text-ink"
            onClick={() => {
              exportMutation.mutate()
            }}
            disabled={exportMutation.isPending}
          >
            {exportMutation.isPending ? 'Exporting...' : 'Export (JSON)'}
          </button>
          {canClear && scope === 'own' && (
            <button
              type="button"
              className="rounded-lg border border-slate-200 px-3 py-2 text-xs font-semibold text-slate-600 hover:border-red-200 hover:text-red-700"
              onClick={() => {
                if (window.confirm('Clear your conversation for this project?')) clearMutation.mutate()
              }}
              disabled={clearMutation.isPending}
            >
              {clearMutation.isPending ? 'Clearing...' : 'Clear my history'}
            </button>
          )}
        </div>
      </div>

      <AIDisclosureBanner />

      <div
        ref={scrollRef}
        className="panel max-h-[420px] space-y-3 overflow-y-auto p-4"
        role="log"
        aria-live="polite"
        aria-label="Conversation with the AI assistant"
      >
        <LoadMore
          hasMore={historyQuery.hasNextPage}
          loading={historyQuery.isFetchingNextPage}
          onClick={() => void historyQuery.fetchNextPage()}
          label="Load earlier messages"
        />
        {messages.map((message) => (
          <MessageBubble
            key={message.id}
            message={message}
            routeUsed={message.id === latestAssistantMessageId ? latestRouteUsed : undefined}
            author={scope === 'all' ? authorName(message.user_id, myId, membersQuery.data ?? []) : undefined}
            onDownloadProvenance={
              message.role === 'assistant'
                ? (format) => provenanceMutation.mutate({ messageId: message.id, format })
                : undefined
            }
            provenancePending={provenanceMutation.isPending && provenanceMutation.variables?.messageId === message.id}
          />
        ))}
        {sendMutation.isPending && (
          <div className="flex justify-start">
            <div className="rounded-2xl border border-slate-200 bg-white px-4 py-3 text-sm text-slate-500">
              Generating AI response...
            </div>
          </div>
        )}
        {historyQuery.isError && (
          <p role="alert" className="text-sm font-medium text-red-600">
            Unable to load the conversation. {getErrorMessage(historyQuery.error)}
          </p>
        )}
        {historyQuery.isSuccess && !messages.length && !sendMutation.isPending && (
          <p className="text-sm text-slate-500">
            {scope === 'all' ? 'No conversation in this project yet.' : canAsk ? 'No conversation yet. Start by asking a question.' : 'No conversation yet.'}
          </p>
        )}
      </div>

      {sendMutation.isError && (
        <p role="alert" className="text-sm font-medium text-red-600">
          The question could not be answered. {getErrorMessage(sendMutation.error)} Your question is kept below.
        </p>
      )}
      {exportMutation.isError && (
        <p role="alert" className="text-sm font-medium text-red-600">
          Unable to export the conversation. Please retry.
        </p>
      )}
      {provenanceMutation.isError && (
        <p role="alert" className="text-sm font-medium text-red-600">
          Unable to download the provenance of this answer. {getErrorMessage(provenanceMutation.error)}
        </p>
      )}
      {clearMutation.isError && (
        <p role="alert" className="text-sm font-medium text-red-600">
          Unable to clear the history. {getErrorMessage(clearMutation.error)}
        </p>
      )}

      {canAsk ? (
        <form
          className="panel p-3"
          onSubmit={(event) => {
            event.preventDefault()
            handleSend()
          }}
        >
          <div className="flex gap-2">
            <input
              type="text"
              value={input}
              onChange={(event) => setInput(event.target.value)}
              maxLength={4000}
              placeholder="Ask about defects, structure, or carbon footprint..."
              aria-label="Question for the AI assistant"
              aria-describedby="ai-disclosure-title"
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
      ) : (
        <p className="panel p-3 text-sm text-slate-600">Your role can read this project's conversations but not ask the assistant.</p>
      )}
    </section>
  )
}
