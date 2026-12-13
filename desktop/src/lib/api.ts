import { readUserId } from './userIds'
import { consumeRunEvents } from './chatStream'
import type { RunEvent } from './chatStream'
import { clearAuthSession, establishAuthSession, expireAuthSession, getAccessToken, getAuthSessionVersion } from './auth'
import type { ActivityCursor, LibraryPage, ArtifactSummary, TemporaryRun, AgentChatResponse, ChatRequest, ControlKind, QueueResponse, RunControlResponse, RunInspection, InteractionResponse, RunApproval, Conversation, ConversationProject, MessagePage, LoginRequest, ModelOption, Registration, TokenResponse, User } from './types'
export type { Conversation, User, LoginRequest, Registration } from './types'

const base = window.axis ? '/backend' : (import.meta.env.VITE_API_BASE || '/backend').replace(/\/$/, '')
const pendingRequests = new Set<AbortController>()
export function cancelPendingRequests() { for (const controller of pendingRequests) controller.abort(); pendingRequests.clear() }
export class ApiError extends Error {
  constructor(message: string, public status = 0, public code?: string) { super(message); this.name = 'ApiError' }
}
export function isAborted(error: unknown) { return error instanceof Error && error.name === 'AbortError' }
export function errorMessage(error: unknown) {
  if (error instanceof ApiError && error.status === 404 && error.message === 'Not Found') return '请求的接口或资源不存在，请确认后端已更新。'
  return error instanceof Error ? error.message : '操作失败，请稍后重试。'
}
function detailMessage(body: unknown): string | undefined {
  if (!body || typeof body !== 'object') return
  const data = body as Record<string, unknown>
  if (typeof data.message === 'string') return data.message
  if (typeof data.detail === 'string') return data.detail
  if (Array.isArray(data.detail)) return data.detail.map((entry: { loc?: (string | number)[]; msg?: string }) => `${entry.loc?.slice(1).join('.') || '参数'}：${entry.msg || '格式不正确'}`).join('；')
}

function publicErrorCode(body: unknown): string | undefined {
  if (!body || typeof body !== 'object') return undefined
  const envelope = body as { code?: unknown; detail?: { code?: unknown } }
  const code = envelope.detail?.code ?? envelope.code
  const safeCodes = ['RAG_UNAVAILABLE', 'RAG_BUSY', 'RAG_DEADLINE', 'RAG_SCOPE_TOO_LARGE', 'RAG_QUERY_INVALID', 'RERANK_PAIR_TOO_LONG', 'tools_unavailable', 'tool_access_revoked']
  return typeof code === 'string' && safeCodes.includes(code) ? code : undefined
}

const serverErrors: Readonly<Record<number, string>> = {
  429: '请求过于频繁，请稍后再试。',
  500: '服务内部出错。',
  502: '暂时无法取得服务响应，请稍后重试。',
  503: '服务繁忙。',
  504: '等待上游服务响应超时。',
}

export async function request<T>(path: string, options: RequestInit = {}, timeoutMs = 30_000, receiveHeaders?: (headers: Headers) => void, allowNull = false): Promise<T> {
  const publicRequest = path === '/api/auth/login' || path === '/api/auth/register'
  const token = publicRequest ? null : getAccessToken()
  if (!publicRequest && !token) { expireAuthSession(); throw new ApiError('请先登录后再操作。', 401) }
  const version = getAuthSessionVersion()
  const headers = new Headers(options.headers)
  headers.set('Accept', 'application/json')
  if (options.body) headers.set('Content-Type', 'application/json')
  if (token) headers.set('Authorization', `Bearer ${token}`)
  const controller = new AbortController()
  const onAbort = () => controller.abort()
  options.signal?.addEventListener('abort', onAbort, { once: true })
  if (options.signal?.aborted) controller.abort()
  pendingRequests.add(controller)
  let timedOut = false
  const timeout = setTimeout(() => { timedOut = true; controller.abort() }, timeoutMs)
  try {
    const response = await fetch(`${base}${path}`, { ...options, credentials: 'omit', cache: 'no-store', headers, signal: controller.signal })
    const text = await response.text()
    // 包括成功响应在内，退出/切换账号后的旧请求均不能写回状态。
    if (token && version !== getAuthSessionVersion()) throw new DOMException('登录状态已变更', 'AbortError')
    let body: unknown = null
    try { body = text ? JSON.parse(text) : null } catch { /* 下方统一处理非 JSON 响应。 */ }
    if (response.status === 401 && token && getAccessToken() === token) expireAuthSession()
    if (!response.ok) {
      const status = response.status
      // 不把上游 5xx 响应体带到页面，它可能包含供应商配置或诊断信息。
      const unreachable = status === 502 && response.headers.get('X-AXIS-Backend') === 'offline'
      const detail = unreachable ? '无法连接 AXIS 后端服务，请检查后端是否已启动。' : serverErrors[status] ?? (status < 500 ? detailMessage(body) : undefined)
      throw new ApiError(detail || `服务请求失败（${status}）。`, status, publicErrorCode(body))
    }
    if (response.status === 204) return undefined as T
    if (body === null && !(allowNull && text.trim() === 'null')) throw new ApiError('服务返回了无法识别的数据，请检查后端与代理配置。')
    if (token && !getAccessToken()) throw new ApiError('登录已失效，请重新登录。', 401)
    receiveHeaders?.(response.headers)
    return body as T
  } catch (error) {
    if (error instanceof ApiError) throw error
    if (isAborted(error)) {
      if (timedOut) throw new ApiError('等待服务响应超时。')
      throw error
    }
    throw new ApiError('暂时无法连接后端服务，请确认服务已启动。')
  } finally {
    clearTimeout(timeout)
    options.signal?.removeEventListener('abort', onAbort)
    pendingRequests.delete(controller)
  }
}

function asConversation(value: unknown): Conversation {
  const c = value as Conversation | null
  const owner = readUserId(c?.user_id_str, c?.user_id)
  if (!c || !Number.isSafeInteger(c.id) || c.id < 1 || !owner || typeof c.title !== 'string' || typeof c.model_id !== 'string' || !c.model_id.trim()) throw new ApiError('会话数据格式与接口约定不一致。')
  return { ...c, user_id_str: owner }
}
function asUser(value: unknown): User {
  const user = value as User | null
  const id = readUserId(user?.user_id_str, user?.id)
  if (!user || !id || typeof user.username !== 'string' || !user.username || (user.email !== null && typeof user.email !== 'string') || typeof user.is_active !== 'boolean' || typeof user.created_at !== 'string' || !Number.isFinite(Date.parse(user.created_at))) throw new ApiError('当前用户信息格式与接口约定不一致。')
  return { ...user, user_id_str: id }
}

export async function requestBlob(path: string, signal: AbortSignal, receiveHeaders?: (headers: Headers) => void, maxBytes?: number) {
  const token = getAccessToken()
  if (!token) throw new ApiError('请先登录。', 401)
  const version = getAuthSessionVersion()
  const response = await fetch(`${base}${path}`, {
    headers: { Authorization: `Bearer ${token}` }, credentials: 'omit', cache: 'no-store', signal,
    redirect: 'error',
  })
  if (response.status === 401 && token === getAccessToken()) expireAuthSession()
  if (!response.ok) throw new ApiError('原件或附件暂时不可访问。', response.status)
  let blob: Blob
  if (maxBytes === undefined) {
    blob = await response.blob()
  } else {
    const reader = response.body?.getReader()
    if (!reader) throw new ApiError('文件预览不可用。')
    const chunks: ArrayBuffer[] = []
    let total = 0
    try {
      while (true) {
        const { value, done } = await reader.read()
        if (done) break
        total += value.byteLength
        if (total > maxBytes) throw new ApiError('文件超出预览限制，可保存原件。', 413)
        chunks.push(Uint8Array.from(value).buffer)
      }
    } finally {
      await reader.cancel().catch(() => {})
      reader.releaseLock()
    }
    blob = new Blob(chunks)
  }
  signal.throwIfAborted()
  if (version !== getAuthSessionVersion()) throw new DOMException('登录状态已变更', 'AbortError')
  receiveHeaders?.(response.headers)
  return blob
}

export const api = {
  async login(data: LoginRequest): Promise<User> {
    const response = await request<TokenResponse>('/api/auth/login', { method: 'POST', body: JSON.stringify(data) })
    await establishAuthSession(response)
    const version = getAuthSessionVersion()
    try {
      const user = await api.me()
      if (!user.is_active) throw new ApiError('该账号已停用，请联系管理员。', 401)
      return user
    } catch (error) { if (version === getAuthSessionVersion()) clearAuthSession(); throw error }
  },
  async register(data: Registration) { return asUser(await request('/api/auth/register', { method: 'POST', body: JSON.stringify(data) })) },
  async me(signal?: AbortSignal) { return asUser(await request('/api/users/me', { signal })) },
  async library(params: {query?: string; after?: ActivityCursor | null; only_id?:number; limit?:number; candidates?:boolean}, signal?: AbortSignal) {
    const result = await request<LibraryPage>('/conversations/library', {method:'POST', body: JSON.stringify(params), signal})
    if (!Array.isArray(result?.items)) throw new ApiError('会话列表格式无效。')
    return {...result, items: result.items.map(asConversation)}
  },
  async nameChat(item: Conversation, confirmed: boolean, signal?: AbortSignal) {
    return request<Pick<Conversation, 'id' | 'title' | 'title_source' | 'title_status'>>(`/conversations/${item.id}/name`, {
      method:'POST', signal, body: JSON.stringify({model_id:item.model_id, task_id:item.task_id, confirmed,
        retry: confirmed && ['failed','running'].includes(item.title_status ?? '')}),
    })
  },
  async create(title: string, project_id?: string) {
    return asConversation(await request('/conversations', { method: 'POST', body: JSON.stringify({ title, project_id }) }))
  },
  projects() { return request<ConversationProject[]>('/conversations/projects') },
  saveProject(id: string | undefined, name: string, default_grant_id: string | null) {
    return request<ConversationProject>(id ? `/conversations/projects/${id}` : '/conversations/projects', {
      method: id ? 'PUT' : 'POST', body: JSON.stringify({ name, default_grant_id }),
    })
  },
  deleteProject(id: string) { return request<void>(`/conversations/projects/${id}`, { method: 'DELETE' }) },
  async rename(id: number, title: string) { return asConversation(await request(`/conversations/${id}`, { method: 'PATCH', body: JSON.stringify({ title }) })) },
  async models(signal?: AbortSignal): Promise<ModelOption[]> {
    const result = await request<unknown>('/api/models', { signal })
    if (!Array.isArray(result) || result.some(model => !model || typeof model.id !== 'string' || !model.id.trim() || typeof model.name !== 'string' || !model.name.trim())) {
      throw new ApiError('模型列表格式与接口约定不一致。')
    }
    const models = result.map(({ id, name, media, available, unavailable_reason, media_mime_types, media_unavailable_reason, harness_enabled, harness_available, provider }) => ({
      id, name, available: harness_enabled === true ? harness_available === true : available !== false,
      harnessEnabled: harness_enabled === true,
      provider: provider === 'dashscope' ? '阿里云百炼' : provider === 'deepseek' ? 'DeepSeek' : undefined,
      unavailableReason: typeof unavailable_reason === 'string' ? unavailable_reason : undefined,
      mediaUnavailableReason: typeof media_unavailable_reason === 'string' ? media_unavailable_reason : undefined,
      mediaMimeTypes: media_mime_types && typeof media_mime_types === 'object' ? media_mime_types : undefined,
      media: Array.isArray(media) ? media.filter(kind => ['image', 'file', 'audio', 'video'].includes(kind)) : [],
    }))
    if (new Set(models.map(model => model.id)).size !== models.length) throw new ApiError('模型列表包含重复的模型 ID。')
    return models
  },
  async changeModel(id: number, modelId: string) {
    return asConversation(await request(`/conversations/${id}/model`, { method: 'PATCH', body: JSON.stringify({ model_id: modelId }) }))
  },
  admitChat(id: number, data: ChatRequest, signal: AbortSignal) {
    return request<AgentChatResponse>(`/conversations/${id}/chat`, {
      method: 'POST', body: JSON.stringify(data), signal,
    })
  },
  run(id: number, runId: number, signal: AbortSignal) {
    return request<AgentChatResponse>(`/conversations/${id}/runs/${runId}?page_long_reply=true`, { signal })
  },
  queueRequests(id: number, signal: AbortSignal) {
    return request<QueueResponse[]>(`/conversations/${id}/queue`, { signal })
  },
  queuedRequest(id: number, requestId: string, signal: AbortSignal) {
    return request<QueueResponse>(`/conversations/${id}/queue/${requestId}`, { signal })
  },
  queueChat(id: number, data: ChatRequest) {
    return request<QueueResponse | AgentChatResponse>(`/conversations/${id}/queue`, { method: 'POST', body: JSON.stringify(data) })
  },
  cancelQueue(id: number, requestId: string) {
    return request<QueueResponse>(`/conversations/${id}/queue/${requestId}/cancel`, { method: 'POST' })
  },
  steerRun(id: number, runId: number, data: ChatRequest) {
    return request<RunControlResponse>(`/conversations/${id}/runs/${runId}/steer`, { method: 'POST', body: JSON.stringify(data) })
  },
  runReply(id: number, runId: number, offset: number, version: string | null, signal: AbortSignal) {
    const params = new URLSearchParams({ offset: String(offset) })
    if (version) params.set('version', version)
    return request<{ text: string; next_offset: number | null; version: string | null }>(`/conversations/${id}/runs/${runId}/reply?${params}`, { signal })
  },
  queryControl(id: number, runId: number, requestId: string, signal: AbortSignal) {
    return request<RunControlResponse>(`/conversations/${id}/runs/${runId}/controls/${requestId}`, { signal })
  },
  activeRun(id: number, signal: AbortSignal) {
    return request<AgentChatResponse | null>(`/conversations/${id}/runs/active`, { signal }, 30_000, undefined, true)
  },
  inspectRun(id: number, runId: number, signal: AbortSignal, before?: number) {
    const query = before === undefined ? '' : `?before=${before}`
    return request<RunInspection>(`/conversations/${id}/runs/${runId}/inspection${query}`, { signal })
  },
  artifacts(signal: AbortSignal, before?: string) {
    return request<{ items: ArtifactSummary[]; next_cursor: string | null }>(
      `/api/assets/artifacts${before ? `?before=${encodeURIComponent(before)}` : ''}`, { signal },
    )
  },
  artifact(id: string, signal: AbortSignal) {
    return request<ArtifactSummary>(`/api/assets/artifacts/${encodeURIComponent(id)}`, { signal })
  },
  temporaryRuns(signal: AbortSignal, before?: number) {
    return request<{ runs: TemporaryRun[]; next_cursor: number | null }>(
      `/api/assets/artifacts/temporary/runs${before ? `?before=${before}` : ''}`, { signal },
    )
  },
  publishTemporary(runId: number, path: string, title: string, requestId: string, signal: AbortSignal) {
    return request<{ artifact_id: string }>(`/api/assets/artifacts/temporary/runs/${runId}/publish`, {
      method: 'POST', body: JSON.stringify({ path, title, request_id: requestId }), signal,
    }, 120_000)
  },
  discardTemporary(runId: number, path: string, signal: AbortSignal) {
    return request<void>(`/api/assets/artifacts/temporary/runs/${runId}/discard`, {
      method: 'POST', body: JSON.stringify({ path }), signal,
    })
  },
  temporaryRunFiles(runId: number, signal: AbortSignal) {
    return request<{ entries: { path: string; size: number }[]; truncated: boolean }>(
      `/api/assets/artifacts/temporary/runs/${runId}/files`, { signal },
    )
  },
  controlRun(id: number, runId: number, kind: ControlKind, requestId: string) {
    return request<RunControlResponse>(`/conversations/${id}/runs/${runId}/controls`, {
      method: 'POST', body: JSON.stringify({ client_request_id: requestId, kind }),
    })
  },
  respondToApproval(id: number, runId: number, approvalId: number, data: InteractionResponse) {
    return request<RunApproval>(`/conversations/${id}/runs/${runId}/approvals/${approvalId}/response`, {
      method: 'POST', body: JSON.stringify(data),
    })
  },
  async watchRun(id: number, runId: number, cursor: number, receive: (event: RunEvent) => void, signal: AbortSignal) {
    const token = getAccessToken()
    if (!token) throw new ApiError('请先登录后再操作。', 401)
    const version = getAuthSessionVersion()
    const response = await fetch(`${base}/conversations/${id}/runs/${runId}/events`, {
      credentials: 'omit', cache: 'no-store', signal,
      headers: { Authorization: `Bearer ${token}`, Accept: 'text/event-stream', 'Last-Event-ID': String(cursor) },
    })
    if (response.status === 401 && token === getAccessToken()) expireAuthSession()
    if (!response.ok || !response.body || !response.headers.get('Content-Type')?.startsWith('text/event-stream')) {
      throw new ApiError('运行事件暂不可用，将回查执行结果。', response.status)
    }
    return consumeRunEvents(response.body, runId, event => {
      if (version !== getAuthSessionVersion()) throw new DOMException('登录状态已变更', 'AbortError')
      receive(event)
    }, cursor)
  },
  runByRequest(id: number, requestId: string, signal?: AbortSignal) {
    return request<AgentChatResponse>(`/conversations/${id}/runs/by-request/${requestId}?page_long_reply=true`, { signal })
  },
  history(id: number, before?: number, signal?: AbortSignal) {
    const cursor = before === undefined ? '' : `&before_id=${before}`
    return request<MessagePage>(`/conversations/${id}/messages?limit=30&page_long_replies=true${cursor}`, { signal })
  },
  messageReply(id: number, messageId: number, offset: number, signal: AbortSignal) {
    return request<{ text: string; next_offset: number | null }>(`/conversations/${id}/messages/${messageId}/reply?offset=${offset}`, { signal })
  },
  assetContent(id: string, signal: AbortSignal) {
    return requestBlob(`/api/assets/${id}/content`, signal)
  },
  remove(id: number) { return request<void>(`/conversations/${id}`, { method: 'DELETE' }) },
}
