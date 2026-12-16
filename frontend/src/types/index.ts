export interface ProjectCreate {
  name: string
  description?: string | null
  address?: string | null
}

export interface ProjectResponse {
  id: number
  name: string
  description?: string | null
  address?: string | null
  created_at: string
  file_count: number
}

export interface FileResponse {
  id: number
  project_id: number
  filename: string
  file_type: string
  status: string
  created_at: string
}

export interface PipelineStatus {
  file_id: number
  status: string
  chunk_count: number
  error_msg: string
  run_at: string
}

export interface ChatRequest {
  question: string
}

export interface SourceChunk {
  text: string
  source_type: string
  source_id: string
  page?: number | null
  storey?: string | null
  score?: number | null
}

// Machine-readable marker of AI-generated content (EU AI Act Art. 50).
export interface AIProvenance {
  ai_generated: boolean
  generated_by?: { provider: string; model: string } | null
  generated_at?: string | null
  system: string
  system_version?: string | null
}

export interface ChatResponse {
  answer: string
  sources: SourceChunk[]
  route_used: string
  created_at: string
  provenance: AIProvenance
}

export interface ChatMessage {
  id: number
  role: string
  content: string
  sources: SourceChunk[]
  created_at: string
  provenance?: AIProvenance | null
}

export interface CadastreCoordinates {
  lat?: number | null
  lon?: number | null
}

export interface CadastreGeometry {
  type: string
  coordinates: unknown[]
}

export interface CadastreSummary {
  project_id: number
  status: string
  source: string
  normalized_address?: string | null
  cadastral_reference?: string | null
  surface_m2?: number | null
  coordinates?: CadastreCoordinates | null
  parcel_label?: string | null
  parcel_objectid?: number | null
  parcel_nature_code?: number | null
  has_parcel_geometry: boolean
  parcel_geometry?: CadastreGeometry | null
  last_updated?: string | null
  error_message?: string | null
}

export interface CarbonRow {
  material: string
  volume_m3: number
  carbon_kgco2e: number
  factor_source: string
}

export interface CarbonSummary {
  project_id: number
  total_kgco2e: number
  rows: CarbonRow[]
  disclaimer: string
}

export interface CurrentUser {
  sub: string
  email?: string | null
  name?: string | null
  preferred_username?: string | null
  roles: string[]
  groups: string[]
  tenant_id?: string | null
  issuer?: string | null
}
