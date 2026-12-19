import type { SourceChunk } from '../../types'

interface SourceListProps {
  sources: SourceChunk[]
}

function truncateWords(text: string, maxWords = 50): string {
  const words = text.trim().split(/\s+/)
  if (words.length <= maxWords) {
    return text
  }
  return `${words.slice(0, maxWords).join(' ')}...`
}

function sourceMeta(source: SourceChunk): string {
  if (source.corpus) {
    const licence = [source.corpus.licence_name, source.corpus.licensor].filter(Boolean).join(', ')
    return `${source.corpus.corpus_name} (licensed corpus; licence: ${licence})`
  }
  if (typeof source.page === 'number') {
    return `Page ${source.page}`
  }
  if (source.storey) {
    return `Storey ${source.storey}`
  }
  return `Source ${source.source_id}`
}

export function SourceList({ sources }: SourceListProps): JSX.Element {
  if (!sources.length) {
    return <p className="text-xs text-slate-500">No sources attached.</p>
  }

  return (
    <div className="space-y-2">
      {sources.map((source, index) => (
        <article key={`${source.source_id}-${index}`} className="rounded-lg border border-slate-200 bg-slate-50 p-3">
          <p className="text-xs font-semibold uppercase tracking-wide text-slate-500">
            {source.corpus ? 'NORM' : source.source_type.toUpperCase()} - {sourceMeta(source)}
          </p>
          <p className="mt-2 text-xs text-slate-700">{truncateWords(source.text, 50)}</p>
          <p className="mt-2 text-[11px] text-slate-500">
            Similarity score: {typeof source.score === 'number' ? source.score.toFixed(3) : 'n/a'}
          </p>
        </article>
      ))}
    </div>
  )
}
