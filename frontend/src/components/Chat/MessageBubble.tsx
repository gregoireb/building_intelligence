import type { ChatMessage } from '../../types'
import { SourceList } from './SourceList'

interface MessageBubbleProps {
  message: ChatMessage
  routeUsed?: string
}

export function MessageBubble({ message, routeUsed }: MessageBubbleProps): JSX.Element {
  const isUser = message.role === 'user'

  return (
    <div className={`flex ${isUser ? 'justify-end' : 'justify-start'}`}>
      <div
        className={`max-w-[85%] rounded-2xl px-4 py-3 text-sm shadow-sm ${
          isUser ? 'bg-accent text-white' : 'bg-white text-slate-800 border border-slate-200'
        }`}
      >
        {!isUser && routeUsed && (
          <>
            {/* Route badge is intentionally visible to show how the system answered (transparency). */}
            <p className="mb-2 inline-flex rounded-full bg-slate-100 px-2 py-1 text-[11px] font-semibold uppercase tracking-wide text-slate-600">
              Route: {routeUsed}
            </p>
          </>
        )}
        <p className="whitespace-pre-wrap">{message.content}</p>
        {!isUser && message.sources.length > 0 && (
          <details className="mt-3 rounded-lg border border-slate-200 bg-slate-50 p-2">
            <summary className="cursor-pointer text-xs font-semibold text-slate-600">
              Sources ({message.sources.length})
            </summary>
            <div className="mt-2">
              <SourceList sources={message.sources} />
            </div>
          </details>
        )}
      </div>
    </div>
  )
}
