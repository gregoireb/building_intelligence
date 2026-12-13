import axios from 'axios'

import type {
  CadastreSummary,
  CarbonSummary,
  ChatMessage,
  ChatResponse,
  FileResponse,
  PipelineStatus,
  ProjectCreate,
  ProjectResponse,
} from '../types'

// Base URL comes from Vite env (`VITE_API_URL`) to decouple frontend code from deployment URL.
// Every HTTP call goes through this module so changing backend host/version is a single-file edit.
const api = axios.create({
  baseURL: import.meta.env.VITE_API_URL ?? 'http://localhost:8000',
  timeout: 30000,
})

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
export function getChatExportUrl(projectId: number): string {
  const baseUrl = String(api.defaults.baseURL ?? 'http://localhost:8000').replace(/\/$/, '')
  return `${baseUrl}/api/v1/projects/${projectId}/chat/export`
}

export async function getCadastreSummary(projectId: number): Promise<CadastreSummary> {
  const { data } = await api.get<CadastreSummary>(`/api/v1/projects/${projectId}/cadastre`)
  return data
}

export function getCadastreKmlUrl(projectId: number): string {
  const baseUrl = String(api.defaults.baseURL ?? 'http://localhost:8000').replace(/\/$/, '')
  return `${baseUrl}/api/v1/projects/${projectId}/cadastre/kml`
}

export async function getCarbonSummary(projectId: number): Promise<CarbonSummary> {
  const { data } = await api.get<CarbonSummary>(`/api/v1/projects/${projectId}/carbon`)
  return data
}
