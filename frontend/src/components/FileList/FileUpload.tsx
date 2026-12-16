import { useState } from 'react'
import type { ChangeEvent, DragEvent } from 'react'

import { getErrorMessage, getFileStatus, uploadFile } from '../../services/api'
import type { PipelineStatus } from '../../types'

interface FileUploadProps {
  projectId: number
  onUploaded: () => void
}

// Mirrors the backend ALLOWED_UPLOAD_EXTENSIONS default; the backend also checks content and size.
const ACCEPTED_EXTENSIONS = ['.pdf', '.ifc']

export function FileUpload({ projectId, onUploaded }: FileUploadProps): JSX.Element {
  const [isUploading, setIsUploading] = useState(false)
  const [progress, setProgress] = useState(0)
  const [lastStatus, setLastStatus] = useState<PipelineStatus | null>(null)
  const [error, setError] = useState<string>('')

  async function pollPipelineStatus(fileId: number): Promise<PipelineStatus> {
    // Pipeline ingestion is async on the backend, so the UI polls until a terminal state
    // to provide near real-time feedback without blocking the upload request.
    let status = await getFileStatus(projectId, fileId)
    while (status.status !== 'success' && status.status !== 'failed') {
      await new Promise((resolve) => {
        window.setTimeout(resolve, 2000)
      })
      status = await getFileStatus(projectId, fileId)
      setLastStatus(status)
      setProgress((current) => Math.min(current + 12, 95))
    }
    return status
  }

  function isAcceptedFile(file: File): boolean {
    const lowerName = file.name.toLowerCase()
    return ACCEPTED_EXTENSIONS.some((ext) => lowerName.endsWith(ext))
  }

  async function handleFile(file: File): Promise<void> {
    if (!isAcceptedFile(file)) {
      setError('Only .pdf and .ifc files are accepted.')
      return
    }

    setError('')
    setLastStatus(null)
    setIsUploading(true)
    setProgress(10)

    try {
      const created = await uploadFile(projectId, file)
      setProgress(30)
      const status = await pollPipelineStatus(created.id)
      setLastStatus(status)
      setProgress(100)
      onUploaded()
    } catch (uploadError) {
      setError(getErrorMessage(uploadError, 'Upload failed unexpectedly.'))
    } finally {
      setIsUploading(false)
    }
  }

  async function handleInputChange(event: ChangeEvent<HTMLInputElement>): Promise<void> {
    const file = event.target.files?.[0]
    if (!file) {
      return
    }
    await handleFile(file)
    event.target.value = ''
  }

  async function handleDrop(event: DragEvent<HTMLDivElement>): Promise<void> {
    event.preventDefault()
    const file = event.dataTransfer.files?.[0]
    if (!file) {
      return
    }
    await handleFile(file)
  }

  return (
    <div className="panel p-4">
      <h3 className="text-base font-semibold text-ink">Upload files</h3>
      <p className="mt-1 text-sm text-slate-600">Drag and drop or browse a PDF, IFC, or CSV file.</p>

      <div
        className="mt-4 rounded-xl border-2 border-dashed border-slate-300 bg-slate-50 p-6 text-center"
        onDrop={(event) => {
          void handleDrop(event)
        }}
        onDragOver={(event) => event.preventDefault()}
      >
        <label className="inline-flex cursor-pointer items-center rounded-lg bg-accent px-4 py-2 text-sm font-semibold text-white focus-within:ring-2 focus-within:ring-accent focus-within:ring-offset-2">
          Browse file
          <input
            type="file"
            className="sr-only"
            accept=".pdf,.ifc"
            onChange={(event) => {
              void handleInputChange(event)
            }}
          />
        </label>
      </div>

      {isUploading && (
        <div className="mt-4">
          <div className="h-2 w-full rounded-full bg-slate-200">
            <div
              className="h-2 rounded-full bg-accent transition-all"
              style={{ width: `${progress}%` }}
            />
          </div>
          <p role="status" className="mt-2 text-xs text-slate-600">Uploading and processing...</p>
        </div>
      )}

      {lastStatus && (
        <p className="mt-3 text-sm text-slate-700">
          Pipeline status: <span className="font-semibold">{lastStatus.status}</span> - extracted
          chunks: <span className="font-semibold">{lastStatus.chunk_count}</span>
        </p>
      )}

      {error && <p role="alert" className="mt-3 text-sm font-medium text-red-600">{error}</p>}
    </div>
  )
}
