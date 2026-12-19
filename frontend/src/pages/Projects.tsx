import { useState } from 'react'
import { useMutation, useQueryClient } from '@tanstack/react-query'
import { useNavigate } from 'react-router-dom'

import { Can } from '../components/auth/Can'
import { LoadMore } from '../components/ui/LoadMore'
import { ACCESS_QUERY_KEY } from '../hooks/useAccess'
import { usePagedList } from '../hooks/usePagedList'
import { createProject, deleteProject, getErrorMessage, getProjects } from '../services/api'
import type { ProjectCreate } from '../types'

const EMPTY_FORM: ProjectCreate = {
  name: '',
  description: '',
  address: '',
}

export function Projects(): JSX.Element {
  const navigate = useNavigate()
  const queryClient = useQueryClient()
  const [isModalOpen, setIsModalOpen] = useState(false)
  const [form, setForm] = useState<ProjectCreate>(EMPTY_FORM)

  const projectsQuery = usePagedList({
    queryKey: ['projects'],
    fetchPage: getProjects,
    retry: 3,
    retryDelay: (attemptIndex) => Math.min(1000 * (attemptIndex + 1), 5000),
    refetchOnReconnect: true,
  })

  const createMutation = useMutation({
    mutationFn: createProject,
    onSuccess: () => {
      void queryClient.invalidateQueries({ queryKey: ['projects'] })
      // The creator becomes project manager of the new project.
      void queryClient.invalidateQueries({ queryKey: ACCESS_QUERY_KEY })
      setForm(EMPTY_FORM)
      setIsModalOpen(false)
    },
  })

  const deleteMutation = useMutation({
    mutationFn: deleteProject,
    onSuccess: () => {
      void queryClient.invalidateQueries({ queryKey: ['projects'] })
      void queryClient.invalidateQueries({ queryKey: ACCESS_QUERY_KEY })
    },
  })

  const projects = projectsQuery.items

  return (
    <section className="space-y-5">
      <div className="flex items-center justify-between">
        <div>
          <p className="text-xs font-semibold uppercase tracking-[0.16em] text-slate-500">Projects</p>
          <h2 className="mt-1 text-2xl font-semibold text-ink">Building dossiers</h2>
        </div>
        <Can permission="projects.create">
          <button
            type="button"
            className="rounded-xl bg-accent px-4 py-2 text-sm font-semibold text-white"
            onClick={() => setIsModalOpen(true)}
          >
            New project
          </button>
        </Can>
      </div>

      {projectsQuery.isLoading && <p className="text-sm text-slate-600">Loading projects...</p>}
      {projectsQuery.isError && (
        <div role="alert" className="flex items-center justify-between gap-3 rounded-xl border border-red-200 bg-red-50 px-4 py-3 text-sm text-red-700">
          <span>Unable to load projects. {getErrorMessage(projectsQuery.error)}</span>
          <button
            type="button"
            className="rounded-lg border border-red-200 bg-white px-3 py-1 text-xs font-semibold text-red-700 hover:bg-red-100"
            onClick={() => {
              void projectsQuery.refetch()
            }}
          >
            Retry
          </button>
        </div>
      )}
      {deleteMutation.isError && (
        <p role="alert" className="text-sm font-medium text-red-600">
          Unable to delete the project. {getErrorMessage(deleteMutation.error)}
        </p>
      )}

      <div className="grid gap-4 md:grid-cols-2">
        {projects.map((project) => (
          <article key={project.id} className="panel p-4">
            <button
              type="button"
              className="w-full text-left"
              onClick={() => navigate(`/projects/${project.id}`)}
            >
              <h3 className="text-lg font-semibold text-ink">{project.name}</h3>
              <p className="mt-1 text-sm text-slate-600">{project.description || 'No description provided.'}</p>
              <p className="mt-2 text-xs text-slate-500">{project.address || 'No address'}</p>
              <p className="mt-3 text-xs font-semibold uppercase tracking-wide text-slate-500">
                Files: {project.file_count}
              </p>
            </button>
            <Can permission="projects.delete" projectId={project.id}>
              <button
                type="button"
                className="mt-3 rounded-md border border-slate-200 px-3 py-1 text-xs font-semibold text-slate-600 hover:border-red-200 hover:text-red-700"
                onClick={() => {
                  if (window.confirm(`Delete the project "${project.name}" and all its files?`)) {
                    deleteMutation.mutate(project.id)
                  }
                }}
                aria-label={`Delete project ${project.name}`}
              >
                Delete project
              </button>
            </Can>
          </article>
        ))}
      </div>
      <LoadMore
        hasMore={projectsQuery.hasNextPage}
        loading={projectsQuery.isFetchingNextPage}
        onClick={() => void projectsQuery.fetchNextPage()}
        label="Load more projects"
      />

      {projectsQuery.isSuccess && projects.length === 0 && (
        <div className="panel p-6 text-center text-sm text-slate-600">
          No projects yet.{' '}
          <Can permission="projects.create" fallback="Ask a project manager or a tenant admin to add you to a project.">
            Create your first dossier.
          </Can>
        </div>
      )}

      {isModalOpen && (
        <div className="fixed inset-0 z-20 grid place-items-center bg-slate-900/30 p-4">
          <form
            role="dialog"
            aria-modal="true"
            aria-labelledby="create-project-title"
            className="w-full max-w-lg rounded-2xl bg-white p-5 shadow-xl"
            onKeyDown={(event) => {
              if (event.key === 'Escape') {
                setIsModalOpen(false)
              }
            }}
            onSubmit={(event) => {
              event.preventDefault()
              if (!form.name.trim() || createMutation.isPending) {
                return
              }
              createMutation.mutate({
                name: form.name.trim(),
                description: form.description?.trim() || null,
                address: form.address?.trim() || null,
              })
            }}
          >
            <h3 id="create-project-title" className="text-lg font-semibold text-ink">
              Create project
            </h3>
            <div className="mt-4 space-y-3">
              <label className="block text-sm font-medium text-slate-700">
                Name
                <input
                  type="text"
                  required
                  autoFocus
                  maxLength={200}
                  value={form.name}
                  onChange={(event) => setForm((prev) => ({ ...prev, name: event.target.value }))}
                  className="mt-1 w-full rounded-lg border border-slate-200 px-3 py-2 text-sm font-normal"
                />
              </label>
              <label className="block text-sm font-medium text-slate-700">
                Description
                <textarea
                  maxLength={5000}
                  value={form.description ?? ''}
                  onChange={(event) => setForm((prev) => ({ ...prev, description: event.target.value }))}
                  className="mt-1 w-full rounded-lg border border-slate-200 px-3 py-2 text-sm font-normal"
                  rows={3}
                />
              </label>
              <label className="block text-sm font-medium text-slate-700">
                Address
                <input
                  type="text"
                  maxLength={500}
                  value={form.address ?? ''}
                  onChange={(event) => setForm((prev) => ({ ...prev, address: event.target.value }))}
                  aria-describedby="create-project-address-hint"
                  className="mt-1 w-full rounded-lg border border-slate-200 px-3 py-2 text-sm font-normal"
                />
                <span id="create-project-address-hint" className="mt-1 block text-xs font-normal text-slate-500">
                  Used to fetch cadastral data from Geoportail Luxembourg.
                </span>
              </label>
            </div>
            {createMutation.isError && (
              <p role="alert" className="mt-3 text-sm font-medium text-red-600">
                Unable to create the project. {getErrorMessage(createMutation.error)}
              </p>
            )}
            <div className="mt-5 flex items-center justify-end gap-2">
              <button
                type="button"
                className="rounded-lg border border-slate-200 px-3 py-2 text-sm"
                onClick={() => setIsModalOpen(false)}
              >
                Cancel
              </button>
              <button
                type="submit"
                className="rounded-lg bg-accent px-3 py-2 text-sm font-semibold text-white disabled:opacity-60"
                disabled={!form.name.trim() || createMutation.isPending}
              >
                {createMutation.isPending ? 'Creating...' : 'Create'}
              </button>
            </div>
          </form>
        </div>
      )}
    </section>
  )
}
