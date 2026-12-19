import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query'

import { useCan } from '../../hooks/useAccess'
import { getErrorMessage, getProjectCorpora, setProjectCorpusEnabled } from '../../services/api'

/** Licensed corpora the project's assistant searches; toggles need `corpora.enable_for_project`. */
export function ProjectCorpora({ projectId }: { projectId: number }): JSX.Element {
  const can = useCan()
  const queryClient = useQueryClient()
  const queryKey = ['project-corpora', projectId]
  const corporaQuery = useQuery({ queryKey, queryFn: () => getProjectCorpora(projectId) })
  const toggleMutation = useMutation({
    mutationFn: ({ corpusId, enabled }: { corpusId: number; enabled: boolean }) =>
      setProjectCorpusEnabled(projectId, corpusId, enabled),
    onSuccess: () => void queryClient.invalidateQueries({ queryKey }),
  })
  const canToggle = can('corpora.enable_for_project', { projectId })
  const corpora = corporaQuery.data ?? []

  return (
    <section className="space-y-4" aria-labelledby="project-corpora-title">
      <div>
        <h3 id="project-corpora-title" className="text-lg font-semibold text-ink">
          Norms
        </h3>
        <p className="text-sm text-slate-600">
          Licensed corpora of your organization the assistant may search for this project. Answers cite the corpus and
          its licence.
        </p>
      </div>
      {corporaQuery.isLoading && <p className="text-sm text-slate-600">Loading corpora...</p>}
      {corporaQuery.isError && (
        <p role="alert" className="text-sm font-medium text-red-600">
          Unable to load corpora. {getErrorMessage(corporaQuery.error)}
        </p>
      )}
      {toggleMutation.isError && (
        <p role="alert" className="text-sm font-medium text-red-600">
          {getErrorMessage(toggleMutation.error)}
        </p>
      )}
      {corporaQuery.isSuccess && corpora.length === 0 && (
        <p className="text-sm text-slate-600">No licensed corpus {canToggle ? 'in this tenant yet' : 'enabled for this project'}.</p>
      )}
      <ul className="space-y-3">
        {corpora.map((corpus) => (
          <li key={corpus.id} className="panel flex flex-wrap items-center justify-between gap-3 p-4">
            <div className="min-w-0 flex-1">
              <p className="font-semibold text-ink">{corpus.name}</p>
              <p className="text-sm text-slate-600">
                Licence: {[corpus.licence_name, corpus.licensor].filter(Boolean).join(', ')}
                {!corpus.licence_active && <span className="font-semibold text-red-600"> (expired: not searched)</span>}
              </p>
            </div>
            {canToggle ? (
              <label className="flex items-center gap-2 text-sm font-medium text-slate-700">
                <input
                  type="checkbox"
                  role="switch"
                  aria-label={`Search ${corpus.name}`}
                  checked={corpus.enabled}
                  disabled={toggleMutation.isPending}
                  onChange={(event) => toggleMutation.mutate({ corpusId: corpus.id, enabled: event.target.checked })}
                />
                {corpus.enabled ? 'Enabled' : 'Disabled'}
              </label>
            ) : (
              <span className="rounded-full bg-slate-100 px-2.5 py-1 text-xs font-semibold text-slate-700">Enabled</span>
            )}
          </li>
        ))}
      </ul>
    </section>
  )
}
