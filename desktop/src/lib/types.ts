import type { RagCitation } from './ragCitations'

export interface User {
  id: number
  user_id_str: string
  username: string
  email: string | null
  is_active: boolean
  created_at: string
}
export interface TokenResponse { access_token: string; token_type: 'bearer' }
export interface LoginRequest { username: string; password: string }
export interface Registration extends LoginRequest { email?: string }
export interface Conversation {
  id: number; user_id: number; user_id_str: string; title: string; model_id: string; project_id?: string | null
  title_source?: 'new'|'manual'|'ai'|'legacy'|'custom'; title_status?: 'idle'|'candidate'|'running'|'failed'|'ready'|'empty'
  last_activity_at?: string | null; project_name?: string | null; match_id?: number | null; snippet?: string | null; task_id?: number | null
}
export interface ActivityCursor { at: string; id: number }
export interface LibraryPage { items: Conversation[]; next: ActivityCursor | null; naming_enabled: boolean }
export interface ConversationProject { id: string; name: string; default_device_id: string | null; default_grant_id: string | null }
export const CONVERSATION_TITLE_LIMIT = 200 // PostgreSQL conversations.title VARCHAR(200)
export const CONVERSATION_PAGE_SIZE = 10

export interface ModelOption {
  id: string; name: string; media: MediaKind[]
  available: boolean; unavailableReason?: string
  harnessEnabled: boolean; provider?: string
  mediaUnavailableReason?: string
  mediaMimeTypes?: Partial<Record<MediaKind, string[]>>
}
export type RunStatus = 'pending' | 'running' | 'waiting' | 'paused' | 'timed_out' | 'completed' | 'failed' | 'cancelled' | 'interrupted'
export interface AgentChatResponse {
  conversation_id: number
  run_id: number
  client_request_id: string
  user_message_id: number
  assistant_message_id: number | null
  status: RunStatus
  error_code: string | null
  result_completeness?: 'complete' | 'partial' | null
  context_incomplete?: boolean | null
  cancellation_pending?: boolean
  desktop_check?: boolean
  check_window_seconds?: number
  recoverable_reply?: boolean
  reply_paged?: boolean
  citations?: RagCitation[]
  content_blocks: PublicMessageBlock[]
}
export interface QueueResponse {
  summary?: string | null; kind: 'queue'; conversation_id: number; client_request_id: string; run_id: number | null
  status: 'pending' | 'applied' | 'cancelled' | 'timed_out' | 'rejected'; error_code: string | null
}
export type ControlKind = 'pause' | 'resume' | 'cancel'
export interface RunControlResponse {
  conversation_id: number; run_id: number; client_request_id: string
  kind: ControlKind | 'steer'; status: 'pending' | 'applied' | 'cancelled' | 'rejected'
}
export interface RunTodo { id: string; content: string; status: string; reason?: string | null }
export interface RunApproval {
  id: number; run_id: number; kind: 'plan' | 'operation' | 'input'; request_hash: string
  status: string; decision: string | null; consumed: boolean; payload: Record<string, unknown>
  decision_payload?: { todos?: RunTodo[] } | null; decision_reason?: string | null
}
export type InteractionDecision = 'approve' | 'amend_and_approve' | 'reject' | 'replan' | 'provide_input'
export interface InteractionResponse {
  response_id: string; request_hash: string; decision: InteractionDecision
  text?: string; todos?: RunTodo[]; reason?: string
}
export interface RunLog {
  reconciled_status?: 'succeeded' | 'not_started' | 'failed' | null
  execution_id?: string; attempt?: number; action?: string; outcome?: string; progress?: string; error_code?: string; phase?: string
  seq: number; run_id: number; event_type: string; timestamp: string; operation?: string | null
}
export interface ArtifactSummary {
  artifact_id: string; run_id: number; filename: string; title: string; size_bytes: number
  mime_type: string; published_at: string; available: boolean
}
export interface TemporaryRun { run_id: number; root_run_id: number; expires_at: string }
export interface TemporaryFile { path: string; size: number }

export interface RunInspection {
  run_id: number; root_run_id: number; cursor: number
  data: { status: RunStatus }
  temporary_output: 'available' | 'unavailable'
  observation?: {
    worker_missing?: boolean | null; error_code?: string | null; created_at: string; finished_at: string | null; model_id: string; planning_mode: PlanningMode | null
    statistics: {
      tool_attempts: number; model_attempts?: number; errors: number; retries: number; published_artifacts: number | null
      input_tokens: number | null; output_tokens: number | null
      estimated_tokens: number | null; reserved_tokens: number | null
      effective_execution_seconds?: number | null
      active: { run_id: number; execution_id: string; kind: string; operation: string; started_at: string | null }[]
    } | null
    logs: { items: RunLog[]; next_cursor: number | null } | null
    artifacts?: ArtifactSummary[] | null
    limits?: { tools: number; tokens: number }
    result_completeness?: "complete" | "partial" | null
    execution_reconciliation_required?: boolean
    checks?: { name: string; required: boolean; result: 'passed' | 'failed' | 'incomplete'; source: 'run_checkpoint' | 'verified_asset' | 'tool_execution'; artifact_id?: string; filename?: string; sha256?: string; reason?: string | null }[] | null
  }
  history_available: boolean; planning_available: boolean; planning_completed: boolean
  todos: RunTodo[]; approvals: RunApproval[]
  subagents?: { run_id: string; name: string; status: RunStatus; error_code?: string | null }[]
}
export type PlanningMode = 'auto' | 'required'
export interface ChatRequest { answer_only?: boolean; planning_mode: PlanningMode; client_request_id: string; model_id: string; content_blocks: PublicMessageBlock[] }
export interface MessagePage {
  messages: { id: number; role: 'user' | 'assistant'; content_blocks: PublicMessageBlock[]; artifacts?: ArtifactSummary[]; reply_paged?: boolean; citations?: RagCitation[]; run_status: RunStatus | null; error_code?: string | null; harness_run_id?: number | null; reply_run_id?: number | null; tool_count?: number | null; elapsed_seconds?: number | null; result_completeness?: "complete" | "partial" | null; approvals?: RunApproval[] }[]
  has_more: boolean
  next_cursor: number | null
}
export type MediaKind = 'image' | 'file' | 'audio' | 'video'
export type PublicMessageBlock = { type: 'text'; text: string } | { type: MediaKind; asset_id: string }
export interface ChatMessage {
  id: number
  role: 'user' | 'assistant'
  blocks: PublicMessageBlock[]
  artifacts?: ArtifactSummary[]
  replyRunId?: number
  toolCount?: number
  elapsed?: number
  provisional?: boolean
  failed?: boolean
  runId?: number
  runStatus?: RunStatus
  errorCode?: string | null
  resultCompleteness?: "complete" | "partial" | null
  approvals?: RunApproval[]
  citations?: RagCitation[]
}
export const AGENT_MESSAGE_LIMIT = 10_000
