import { deleteFile } from '../../services/api'
import type { FileResponse, PipelineStatus } from '../../types'

interface FileListProps {
  projectId: number
  files: FileResponse[]
  statuses: Record<number, PipelineStatus>
  onDeleted: () => void
}

function badgeClass(status: string): string {
  if (status === 'success') {
    return 'bg-emerald-100 text-emerald-700'
  }
  if (status === 'failed') {
    return 'bg-red-100 text-red-700'
  }
  if (status === 'processing' || status === 'running') {
    return 'bg-amber-100 text-amber-700'
  }
  return 'bg-slate-100 text-slate-700'
}

export function FileList({ projectId, files, statuses, onDeleted }: FileListProps): JSX.Element {
  if (!files.length) {
    return (
      <div className="panel p-4">
        <p className="text-sm text-slate-600">No files uploaded yet.</p>
      </div>
    )
  }

  async function handleDelete(fileId: number): Promise<void> {
    await deleteFile(projectId, fileId)
    onDeleted()
  }

  return (
    <div className="panel overflow-x-auto">
      <table className="min-w-full divide-y divide-slate-200">
        <thead className="bg-slate-50">
          <tr className="text-left text-xs uppercase tracking-wide text-slate-500">
            <th className="px-4 py-3">Filename</th>
            <th className="px-4 py-3">Type</th>
            <th className="px-4 py-3">Status</th>
            <th className="px-4 py-3">Date</th>
            <th className="px-4 py-3">Chunks</th>
            <th className="px-4 py-3">
              <span className="sr-only">Actions</span>
            </th>
          </tr>
        </thead>
        <tbody className="divide-y divide-slate-100 bg-white text-sm text-slate-700">
          {files.map((file) => {
            const pipeline = statuses[file.id]
            const statusLabel = pipeline?.status ?? file.status
            const chunkCount = pipeline?.chunk_count ?? 0
            return (
              <tr key={file.id}>
                <td className="px-4 py-3 font-medium">{file.filename}</td>
                <td className="px-4 py-3 uppercase">{file.file_type}</td>
                <td className="px-4 py-3">
                  <span className={`rounded-full px-2 py-1 text-xs font-semibold ${badgeClass(statusLabel)}`}>
                    {statusLabel}
                  </span>
                </td>
                <td className="px-4 py-3">{new Date(file.created_at).toLocaleString()}</td>
                <td className="px-4 py-3">{chunkCount}</td>
                <td className="px-4 py-3 text-right">
                  <button
                    type="button"
                    className="rounded-md border border-slate-200 px-2 py-1 text-xs font-semibold text-slate-600 hover:border-red-200 hover:text-red-700"
                    onClick={() => {
                      void handleDelete(file.id)
                    }}
                    aria-label={`Delete ${file.filename}`}
                  >
                    Delete
                  </button>
                </td>
              </tr>
            )
          })}
        </tbody>
      </table>
    </div>
  )
}
