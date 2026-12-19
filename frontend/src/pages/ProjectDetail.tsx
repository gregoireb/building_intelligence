import { useMemo, useState } from 'react'
import { useQuery } from '@tanstack/react-query'
import { Link, useParams } from 'react-router-dom'

import { Can } from '../components/auth/Can'
import { Forbidden, NotFound } from '../components/layout/StatusPage'
import { ProjectMembers } from '../components/Members/ProjectMembers'

import { CadastrePanel } from '../components/Cadastre/CadastrePanel'
import { Chat } from '../components/Chat/Chat'
import { CarbonDashboard } from '../components/CarbonDashboard/CarbonDashboard'
import { ProjectCorpora } from '../components/Corpora/ProjectCorpora'
import { FileList } from '../components/FileList/FileList'
import { FileUpload } from '../components/FileList/FileUpload'
import { LoadMore } from '../components/ui/LoadMore'
import { useAccess } from '../hooks/useAccess'
import { usePagedList } from '../hooks/usePagedList'
import { getErrorMessage, getFileStatus, getFilesPage, getProject, isForbiddenError, isNotFoundError } from '../services/api'
import { isModuleEnabled } from '../services/modules'
import { projectRoleLabel, projectRoleOf, tenantRoleLabel } from '../services/permissions'
import type { PipelineStatus } from '../types'

type DetailTab = 'cadastre' | 'files' | 'chat' | 'carbon' | 'corpora' | 'members'

/** Project tabs; `module` names the backend module (ADR 0003) a tab belongs to, none for core tabs. */
const TABS: { id: DetailTab; label: string; module?: string }[] = [
  { id: 'cadastre', label: 'Cadastre', module: 'cadastre' },
  { id: 'files', label: 'Files' },
  { id: 'chat', label: 'Chat' },
  { id: 'carbon', label: 'Carbon', module: 'carbon' },
  { id: 'corpora', label: 'Norms', module: 'corpora' },
  { id: 'members', label: 'Members' },
]

export function ProjectDetail(): JSX.Element {
  const params = useParams<{ projectId: string }>()
  const projectId = Number(params.projectId)
  const [selectedTab, setSelectedTab] = useState<DetailTab | null>(null)
  const [refreshTick, setRefreshTick] = useState(0)
  const access = useAccess().data
  // Tabs of modules disabled for the tenant are not shown (their API answers 404).
  const tabs = TABS.filter((tab) => isModuleEnabled(access, tab.module))
  const activeTab = tabs.find((tab) => tab.id === selectedTab)?.id ?? tabs[0].id
  const projectRole = projectRoleOf(access, projectId)

  const projectQuery = useQuery({
    queryKey: ['project', projectId],
    queryFn: () => getProject(projectId),
    enabled: Number.isFinite(projectId),
    retry: (failureCount, error) => !isNotFoundError(error) && !isForbiddenError(error) && failureCount < 3,
  })

  const filesQuery = usePagedList({
    queryKey: ['project-files', projectId, refreshTick],
    fetchPage: (cursor) => getFilesPage(projectId, cursor),
    enabled: Number.isFinite(projectId),
    refetchInterval: 4000,
  })
  const files = filesQuery.items

  const statusesQuery = useQuery({
    queryKey: ['file-statuses', projectId, files.map((file) => file.id).join(',')],
    enabled: Number.isFinite(projectId) && files.length > 0,
    queryFn: async () => {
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
    return <NotFound what="project" />
  }
  if (projectQuery.isError && isForbiddenError(projectQuery.error)) {
    return <Forbidden message={getErrorMessage(projectQuery.error)} />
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
          <div className="flex flex-wrap items-center gap-2">
            <h2 className="text-2xl font-semibold text-ink">{projectQuery.data.name}</h2>
            {access && (
              <span className="rounded-full bg-slate-100 px-2.5 py-1 text-xs font-semibold text-slate-700" title="Your role on this project">
                {projectRole ? projectRoleLabel(projectRole) : `${tenantRoleLabel(access.tenant_role)} (all projects)`}
              </span>
            )}
          </div>
          <p className="text-sm text-slate-600">{projectQuery.data.description || 'No description.'}</p>
          <p className="text-xs text-slate-500">{projectQuery.data.address || 'No address'}</p>
        </header>
      )}

      <nav aria-label="Project sections" className="flex flex-wrap gap-2">
        {tabs.map((tab) => (
          <button
            key={tab.id}
            type="button"
            aria-pressed={activeTab === tab.id}
            onClick={() => setSelectedTab(tab.id)}
            className={`rounded-xl px-4 py-2 text-sm font-semibold ${
              activeTab === tab.id ? 'bg-accent text-white' : 'bg-slate-100 text-slate-700'
            }`}
          >
            {tab.label}
          </button>
        ))}
      </nav>

      {activeTab === 'files' && (
        <div className="space-y-4">
          <Can permission="files.upload" projectId={projectId}>
            <FileUpload
              projectId={projectId}
              onUploaded={() => {
                setRefreshTick((value) => value + 1)
                void filesQuery.refetch()
                void statusesQuery.refetch()
              }}
            />
          </Can>
          {filesQuery.isError && (
            <p role="alert" className="text-sm font-medium text-red-600">
              Unable to load files. {getErrorMessage(filesQuery.error)}
            </p>
          )}
          <FileList
            projectId={projectId}
            files={files}
            statuses={statuses}
            onDeleted={() => {
              setRefreshTick((value) => value + 1)
              void filesQuery.refetch()
              void statusesQuery.refetch()
            }}
          />
          <LoadMore
            hasMore={filesQuery.hasNextPage}
            loading={filesQuery.isFetchingNextPage}
            onClick={() => void filesQuery.fetchNextPage()}
            label="Load more files"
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
      {activeTab === 'corpora' && <ProjectCorpora projectId={projectId} />}
      {activeTab === 'members' && <ProjectMembers projectId={projectId} />}
    </section>
  )
}
