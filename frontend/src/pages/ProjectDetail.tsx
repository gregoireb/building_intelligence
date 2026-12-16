import { useMemo, useState } from 'react'
import { useQuery } from '@tanstack/react-query'
import { Link, useParams } from 'react-router-dom'

import { CadastrePanel } from '../components/Cadastre/CadastrePanel'
import { Chat } from '../components/Chat/Chat'
import { CarbonDashboard } from '../components/CarbonDashboard/CarbonDashboard'
import { FileList } from '../components/FileList/FileList'
import { FileUpload } from '../components/FileList/FileUpload'
import { getErrorMessage, getFileStatus, getFiles, getProject, isNotFoundError } from '../services/api'
import type { PipelineStatus } from '../types'

type DetailTab = 'cadastre' | 'files' | 'chat' | 'carbon'

export function ProjectDetail(): JSX.Element {
  const params = useParams<{ projectId: string }>()
  const projectId = Number(params.projectId)
  const [activeTab, setActiveTab] = useState<DetailTab>('cadastre')
  const [refreshTick, setRefreshTick] = useState(0)

  const projectQuery = useQuery({
    queryKey: ['project', projectId],
    queryFn: () => getProject(projectId),
    enabled: Number.isFinite(projectId),
    retry: (failureCount, error) => !isNotFoundError(error) && failureCount < 3,
  })

  const filesQuery = useQuery({
    queryKey: ['project-files', projectId, refreshTick],
    queryFn: () => getFiles(projectId),
    enabled: Number.isFinite(projectId),
    refetchInterval: 4000,
  })

  const statusesQuery = useQuery({
    queryKey: ['file-statuses', projectId, filesQuery.data?.map((file) => file.id).join(',') ?? ''],
    enabled: Number.isFinite(projectId) && Boolean(filesQuery.data?.length),
    queryFn: async () => {
      const files = filesQuery.data ?? []
      const statusPairs = await Promise.all(
        files.map(async (file) => {
          const status = await getFileStatus(projectId, file.id)
          return [file.id, status] as const
        }),
      )
      return Object.fromEntries(statusPairs) as Record<number, PipelineStatus>
    },
    refetchInterval: 2000,
  })

  const statuses = useMemo(() => statusesQuery.data ?? {}, [statusesQuery.data])

  if (!Number.isFinite(projectId) || (projectQuery.isError && isNotFoundError(projectQuery.error))) {
    return (
      <section className="panel space-y-3 p-6 text-center">
        <h2 className="text-lg font-semibold text-ink">Project not found</h2>
        <p className="text-sm text-slate-600">This project does not exist or has been deleted.</p>
        <Link to="/" className="inline-flex rounded-xl bg-accent px-4 py-2 text-sm font-semibold text-white">
          Back to projects
        </Link>
      </section>
    )
  }

  return (
    <section className="space-y-5">
      <Link to="/" className="text-xs font-semibold uppercase tracking-[0.12em] text-slate-500 hover:text-accent">
        Back to projects
      </Link>

      {projectQuery.isLoading && <p className="text-sm text-slate-600">Loading project...</p>}
      {projectQuery.isError && (
        <p role="alert" className="text-sm font-medium text-red-600">
          Unable to load the project. {getErrorMessage(projectQuery.error)}
        </p>
      )}
      {projectQuery.data && (
        <header className="space-y-1">
          <h2 className="text-2xl font-semibold text-ink">{projectQuery.data.name}</h2>
          <p className="text-sm text-slate-600">{projectQuery.data.description || 'No description.'}</p>
          <p className="text-xs text-slate-500">{projectQuery.data.address || 'No address'}</p>
        </header>
      )}

      <nav className="flex flex-wrap gap-2">
        {(['cadastre', 'files', 'chat', 'carbon'] as const).map((tab) => (
          <button
            key={tab}
            type="button"
            onClick={() => setActiveTab(tab)}
            className={`rounded-xl px-4 py-2 text-sm font-semibold ${
              activeTab === tab ? 'bg-accent text-white' : 'bg-slate-100 text-slate-700'
            }`}
          >
            {tab === 'files' ? 'Files' : tab === 'chat' ? 'Chat' : tab === 'cadastre' ? 'Cadastre' : 'Carbon'}
          </button>
        ))}
      </nav>

      {activeTab === 'files' && (
        <div className="space-y-4">
          <FileUpload
            projectId={projectId}
            onUploaded={() => {
              setRefreshTick((value) => value + 1)
              void filesQuery.refetch()
              void statusesQuery.refetch()
            }}
          />
          {filesQuery.isError && (
            <p role="alert" className="text-sm font-medium text-red-600">
              Unable to load files. {getErrorMessage(filesQuery.error)}
            </p>
          )}
          <FileList
            projectId={projectId}
            files={filesQuery.data ?? []}
            statuses={statuses}
            onDeleted={() => {
              setRefreshTick((value) => value + 1)
              void filesQuery.refetch()
              void statusesQuery.refetch()
            }}
          />
        </div>
      )}

      {activeTab === 'chat' && (
        <Chat projectId={projectId} />
      )}
      {activeTab === 'cadastre' && (
        <CadastrePanel projectId={projectId} />
      )}
      {activeTab === 'carbon' && (
        <CarbonDashboard projectId={projectId} />
      )}
    </section>
  )
}
