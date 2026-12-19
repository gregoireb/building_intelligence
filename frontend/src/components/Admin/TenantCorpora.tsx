import { useState, type FormEvent } from 'react'
import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query'

import {
  createCorpus,
  deleteCorpus,
  deleteCorpusFile,
  getCorpora,
  getCorpusFiles,
  getErrorMessage,
  uploadCorpusFile,
} from '../../services/api'
import type { Corpus } from '../../types'

export const CORPORA_QUERY_KEY = ['corpora'] as const

function formatDate(value?: string | null): string {
  return value ? new Date(value).toLocaleDateString() : 'No expiry'
}

/** Licensed corpora of the tenant (corpora.manage): licence metadata and documents. */
export function TenantCorpora(): JSX.Element {
  const queryClient = useQueryClient()
  const corporaQuery = useQuery({ queryKey: CORPORA_QUERY_KEY, queryFn: getCorpora })
  const [name, setName] = useState('')
  const [licenceName, setLicenceName] = useState('')
  const [licensor, setLicensor] = useState('')
  const [expiresOn, setExpiresOn] = useState('')
  const invalidate = () => void queryClient.invalidateQueries({ queryKey: CORPORA_QUERY_KEY })

  const createMutation = useMutation({
    mutationFn: () =>
      createCorpus({
        name,
        licence_name: licenceName,
        licensor: licensor || null,
        licence_expires_at: expiresOn ? new Date(`${expiresOn}T23:59:59`).toISOString() : null,
      }),
    onSuccess: () => {
      setName('')
      setLicenceName('')
      setLicensor('')
      setExpiresOn('')
      invalidate()
    },
  })
  const deleteMutation = useMutation({ mutationFn: deleteCorpus, onSuccess: invalidate })

  const onSubmit = (event: FormEvent) => {
    event.preventDefault()
    createMutation.mutate()
  }

  return (
    <section className="space-y-4" aria-labelledby="tenant-corpora-title">
      <div>
        <h3 id="tenant-corpora-title" className="text-lg font-semibold text-ink">
          Licensed corpora
        </h3>
        <p className="text-sm text-slate-600">
          Norms your organization holds a licence for (DTU, Eurocodes, DIN, label referentials). They are private to
          this tenant; each project chooses which corpora its assistant may search. An expired licence stops retrieval.
        </p>
      </div>

      <form onSubmit={onSubmit} className="panel grid gap-3 p-4 sm:grid-cols-2" aria-label="New corpus">
        <label className="text-sm font-medium text-slate-700">
          Name
          <input className="mt-1 w-full rounded-lg border border-slate-200 px-3 py-2 text-sm" required maxLength={200} value={name} onChange={(e) => setName(e.target.value)} />
        </label>
        <label className="text-sm font-medium text-slate-700">
          Licence
          <input
            className="mt-1 w-full rounded-lg border border-slate-200 px-3 py-2 text-sm"
            required
            maxLength={200}
            value={licenceName}
            onChange={(e) => setLicenceName(e.target.value)}
          />
        </label>
        <label className="text-sm font-medium text-slate-700">
          Licensor
          <input className="mt-1 w-full rounded-lg border border-slate-200 px-3 py-2 text-sm" maxLength={200} value={licensor} onChange={(e) => setLicensor(e.target.value)} />
        </label>
        <label className="text-sm font-medium text-slate-700">
          Licence expiry
          <input className="mt-1 w-full rounded-lg border border-slate-200 px-3 py-2 text-sm" type="date" value={expiresOn} onChange={(e) => setExpiresOn(e.target.value)} />
        </label>
        <div className="sm:col-span-2">
          <button type="submit" className="rounded-lg bg-accent px-4 py-2 text-sm font-semibold text-white disabled:opacity-60" disabled={createMutation.isPending}>
            Create corpus
          </button>
        </div>
        {createMutation.isError && (
          <p role="alert" className="text-sm font-medium text-red-600 sm:col-span-2">
            {getErrorMessage(createMutation.error)}
          </p>
        )}
      </form>

      {corporaQuery.isLoading && <p className="text-sm text-slate-600">Loading corpora...</p>}
      {corporaQuery.isError && (
        <p role="alert" className="text-sm font-medium text-red-600">
          Unable to load corpora. {getErrorMessage(corporaQuery.error)}
        </p>
      )}
      {deleteMutation.isError && (
        <p role="alert" className="text-sm font-medium text-red-600">
          {getErrorMessage(deleteMutation.error)}
        </p>
      )}
      {corporaQuery.data?.length === 0 && <p className="text-sm text-slate-600">No corpus yet.</p>}
      <ul className="space-y-3">
        {(corporaQuery.data ?? []).map((corpus) => (
          <CorpusRow
            key={corpus.id}
            corpus={corpus}
            onChanged={invalidate}
            onDelete={() => {
              if (window.confirm(`Delete the corpus "${corpus.name}" and all its documents?`)) deleteMutation.mutate(corpus.id)
            }}
          />
        ))}
      </ul>
    </section>
  )
}

function CorpusRow({ corpus, onChanged, onDelete }: { corpus: Corpus; onChanged: () => void; onDelete: () => void }): JSX.Element {
  const queryClient = useQueryClient()
  const filesKey = ['corpus-files', corpus.id]
  const filesQuery = useQuery({ queryKey: filesKey, queryFn: () => getCorpusFiles(corpus.id), refetchInterval: 4000 })
  const refresh = () => {
    void queryClient.invalidateQueries({ queryKey: filesKey })
    onChanged()
  }
  const uploadMutation = useMutation({ mutationFn: (file: File) => uploadCorpusFile(corpus.id, file), onSuccess: refresh })
  const deleteFileMutation = useMutation({ mutationFn: (fileId: number) => deleteCorpusFile(corpus.id, fileId), onSuccess: refresh })
  const licence = [corpus.licence_name, corpus.licensor].filter(Boolean).join(', ')

  return (
    <li className="panel space-y-3 p-4">
      <div className="flex flex-wrap items-start justify-between gap-3">
        <div className="min-w-0 flex-1">
          <p className="font-semibold text-ink">{corpus.name}</p>
          <p className="text-sm text-slate-600">
            Licence: {licence} · {formatDate(corpus.licence_expires_at)}{' '}
            {!corpus.licence_active && <span className="font-semibold text-red-600">(expired)</span>}
          </p>
          <p className="text-xs text-slate-500">
            {corpus.file_count} document(s), {corpus.chunk_count} chunk(s), enabled in {corpus.project_count} project(s)
          </p>
        </div>
        <button type="button" className="text-sm font-semibold text-red-600" onClick={onDelete}>
          Delete
        </button>
      </div>
      <ul className="space-y-1 text-sm">
        {(filesQuery.data ?? []).map((file) => (
          <li key={file.id} className="flex items-center justify-between gap-2">
            <span>
              {file.filename} <span className="text-xs text-slate-500">({file.status}, {file.chunk_count} chunks)</span>
            </span>
            <button
              type="button"
              className="text-xs font-semibold text-red-600"
              aria-label={`Delete ${file.filename}`}
              onClick={() => deleteFileMutation.mutate(file.id)}
            >
              Remove
            </button>
          </li>
        ))}
      </ul>
      <label className="text-sm font-medium text-slate-700">
        Add a document (PDF)
        <input
          type="file"
          accept=".pdf,application/pdf"
          className="mt-1 block text-sm"
          disabled={uploadMutation.isPending}
          onChange={(event) => {
            const file = event.target.files?.[0]
            if (file) uploadMutation.mutate(file)
            event.target.value = ''
          }}
        />
      </label>
      {(uploadMutation.isError || deleteFileMutation.isError) && (
        <p role="alert" className="text-sm font-medium text-red-600">
          {getErrorMessage(uploadMutation.error ?? deleteFileMutation.error)}
        </p>
      )}
    </li>
  )
}
