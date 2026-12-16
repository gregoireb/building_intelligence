import axios, { AxiosError, isAxiosError, type InternalAxiosRequestConfig } from 'axios'

import type {
  CadastreSummary,
  CarbonSummary,
  ChatMessage,
  ChatResponse,
  CurrentUser,
  FileResponse,
  PipelineStatus,
  ProjectCreate,
  ProjectResponse,
} from '../types'
import { authEnabled, getAccessToken, login, renewToken } from './auth'

// Base URL comes from Vite env (`VITE_API_URL`) to decouple frontend code from deployment URL.
// Every HTTP call goes through this module so changing backend host/version is a single-file edit.
const api = axios.create({
  baseURL: import.meta.env.VITE_API_URL ?? 'http://localhost:8000',
  timeout: 30000,
})

// Attach the OIDC access token (no-op when auth is disabled).
api.interceptors.request.use(async (config) => {
  const token = await getAccessToken()
  if (token) {
    config.headers.Authorization = `Bearer ${token}`
  }
  return config
})

type RetriableConfig = InternalAxiosRequestConfig & { _authRetried?: boolean }

// On 401: renew the token once and replay the request; otherwise send the user to sign in.
api.interceptors.response.use(undefined, async (error: AxiosError) => {
  const config = error.config as RetriableConfig | undefined
  if (!authEnabled || error.response?.status !== 401 || !config) {
    throw error
  }
  if (!config._authRetried) {
    config._authRetried = true
    const token = await renewToken()
    if (token) {
      config.headers.Authorization = `Bearer ${token}`
      return api.request(config)
    }
  }
  await login()
  throw error
})

export async function getCurrentUser(): Promise<CurrentUser> {
  const { data } = await api.get<CurrentUser>('/api/v1/me')
  return data
}

/** True when the backend answered 404 (e.g. unknown project id). */
export function isNotFoundError(error: unknown): boolean {
  return isAxiosError(error) && error.response?.status === 404
}

/** Turn any request error into a short message suitable for the UI. */
export function getErrorMessage(error: unknown, fallback = 'Something went wrong. Please retry.'): string {
  if (isAxiosError(error)) {
    const detail: unknown = error.response?.data?.detail
    if (typeof detail === 'string' && detail.trim()) {
      return detail
    }
    if (error.code === 'ECONNABORTED') {
      return 'The server took too long to respond. Please retry.'
    }
    if (!error.response) {
      return 'Cannot reach the server. Check your connection and retry.'
    }
  }
  return fallback
}

export async function getProjects(): Promise<ProjectResponse[]> {
  const { data } = await api.get<ProjectResponse[]>('/api/v1/projects')
  return data
}

export async function createProject(payload: ProjectCreate): Promise<ProjectResponse> {
  const { data } = await api.post<ProjectResponse>('/api/v1/projects', payload)
  return data
}

export async function getProject(projectId: number): Promise<ProjectResponse> {
  const { data } = await api.get<ProjectResponse>(`/api/v1/projects/${projectId}`)
  return data
}

export async function deleteProject(projectId: number): Promise<void> {
  await api.delete(`/api/v1/projects/${projectId}`)
}

export async function uploadFile(projectId: number, file: File): Promise<FileResponse> {
  const formData = new FormData()
  formData.append('uploaded_file', file)
  const { data } = await api.post<FileResponse>(`/api/v1/projects/${projectId}/files`, formData)
  return data
}

export async function getFiles(projectId: number): Promise<FileResponse[]> {
  const { data } = await api.get<FileResponse[]>(`/api/v1/projects/${projectId}/files`)
  return data
}

export async function getFileStatus(projectId: number, fileId: number): Promise<PipelineStatus> {
  const { data } = await api.get<PipelineStatus>(`/api/v1/projects/${projectId}/files/${fileId}/status`)
  return data
}

export async function deleteFile(projectId: number, fileId: number): Promise<void> {
  await api.delete(`/api/v1/projects/${projectId}/files/${fileId}`)
}

export async function sendMessage(projectId: number, question: string): Promise<ChatResponse> {
  const { data } = await api.post<ChatResponse>(`/api/v1/projects/${projectId}/chat`, { question })
  return data
}

export async function getChatHistory(projectId: number): Promise<ChatMessage[]> {
  const { data } = await api.get<ChatMessage[]>(`/api/v1/projects/${projectId}/chat`)
  return data
}

export async function clearChat(projectId: number): Promise<void> {
  await api.delete(`/api/v1/projects/${projectId}/chat`)
}

// JSON export of the conversation; carries machine-readable AI-generated content markers.
// Fetched through the client (not a plain link) so the bearer token is sent.
export async function getChatExport(projectId: number): Promise<Blob> {
  const { data } = await api.get<Blob>(`/api/v1/projects/${projectId}/chat/export`, {
    responseType: 'blob',
  })
  return data
}

export async function getCadastreSummary(projectId: number): Promise<CadastreSummary> {
  const { data } = await api.get<CadastreSummary>(`/api/v1/projects/${projectId}/cadastre`)
  return data
}

// Fetched through the client (not a plain link) so the bearer token is sent.
export async function getCadastreKml(projectId: number): Promise<Blob> {
  const { data } = await api.get<Blob>(`/api/v1/projects/${projectId}/cadastre/kml`, {
    responseType: 'blob',
  })
  return data
}

export async function getCarbonSummary(projectId: number): Promise<CarbonSummary> {
  const { data } = await api.get<CarbonSummary>(`/api/v1/projects/${projectId}/carbon`)
  return data
}
