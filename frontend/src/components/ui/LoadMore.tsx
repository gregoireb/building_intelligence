interface LoadMoreProps {
  hasMore: boolean
  loading: boolean
  onClick: () => void
  label?: string
}

/** "Load more" button of a cursor-paginated list; renders nothing on the last page. */
export function LoadMore({ hasMore, loading, onClick, label = 'Load more' }: LoadMoreProps): JSX.Element | null {
  if (!hasMore) return null
  return (
    <div className="flex justify-center">
      <button
        type="button"
        className="rounded-lg border border-slate-200 px-4 py-2 text-xs font-semibold text-slate-600 hover:border-slate-300 hover:text-ink disabled:opacity-60"
        onClick={onClick}
        disabled={loading}
      >
        {loading ? 'Loading...' : label}
      </button>
    </div>
  )
}
