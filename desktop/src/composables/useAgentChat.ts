import { publicRagCitations } from '../lib/ragCitations'
import { mergeActivity, type ToolProgress } from '../lib/toolProgress'
import { acceptAnswer, type AnswerFrame } from '../lib/replyStream'
import { mergeChatHistory } from '../lib/chatHistory'
import { receiptNotice, requestLabel } from '../lib/runPresentation'
import { projectDevice } from '../lib/projectFolder'
import { computed, onScopeDispose, reactive } from 'vue'
import { api, ApiError, errorMessage, isAborted } from '../lib/api'
import { publicMessageBlocks } from '../lib/agentContent'
import { AGENT_MESSAGE_LIMIT } from '../lib/types'
import type { AgentChatResponse, ChatMessage, ChatRequest, ControlKind, QueueResponse, RunControlResponse, RunInspection, RunStatus, PublicMessageBlock, PlanningMode } from '../lib/types'

type Submission = { data: ChatRequest; version: number; accepted: () => void }
type Followup = Submission & { kind: 'queue' | 'steer'; runId?: number }
const activeStatus = (status?: RunStatus) => !!status && ['pending', 'running', 'waiting', 'paused'].includes(status)
const unconfirmedFollowup = '尚未确认上次后续消息，已保留草稿。再次发送会先核对原请求。'
const accessError = (cause: unknown) => cause instanceof ApiError && [401, 403].includes(cause.status)

interface ChatThread {
  draft: string
  planningMode: PlanningMode
  connectionNotice: string
  historyError: string
  messages: ChatMessage[]
  sending: boolean
  submitting?: boolean
  draftVersion: number
  modelAttempt?: string
  answer?: AnswerFrame
  loading: boolean
  loaded: boolean
  cursor: number | null
  latestIds: number[]
  error: string
  contextNotice: string
  toolProgress: ToolProgress[]
  retry?: Submission
  runId?: number
  runStatus?: RunStatus
  runErrorCode?: string | null
  cancellationPending?: boolean
  desktopCheck?: boolean
  checkUntil?: number
  checkBusy?: boolean
  checkNotice?: string
  recoveredReply?: ChatMessage
  inspection?: RunInspection
  controlNotice?: string
  controlBusy?: boolean
  queue?: QueueResponse[]
  followupBusy?: boolean
  followupRetry?: Followup
  controlRequest?: { runId: number; kind: ControlKind | "steer"; id: string }
  eventRunId?: number
  eventCursor?: number
  preview?: ChatMessage
}

export function useAgentChat(userId: string, onActivity: (id: number, text: string, done: boolean) => void) {
  const threads = reactive(new Map<number, ChatThread>())
  const generatingIds = computed(() => new Set([...threads].filter(([, t]) => t.submitting ||
    (t.sending && t.runId != null && (t.runStatus === 'pending' || t.runStatus === 'running') &&
     t.runErrorCode !== 'execution_reconciliation_required' && !t.cancellationPending)).map(([id]) => id)))
  const scope = new AbortController()
  const loads = new Map<number, Promise<void>>()
  const streams = new Map<number, AbortController>()
  const wakeChecks = new Map<number, () => void>()
  const pendingKey = (id: number) => `agent:pending:${userId}:${id}`

  function threadFor(id: number): ChatThread {
    if (!threads.has(id)) threads.set(id, { draft: '', draftVersion: 0, planningMode: 'auto', connectionNotice: '', historyError: '', messages: [], sending: false, loading: false, loaded: false, cursor: null, latestIds: [], error: '', contextNotice: '', toolProgress: [] })
    return threads.get(id)!
  }

  async function load(id: number, older = false) {
    const pending = loads.get(id)
    if (pending) await pending
    if (scope.signal.aborted) return
    const next = fetchHistory(id, older)
    loads.set(id, next)
    try { await next } finally { if (loads.get(id) === next) loads.delete(id) }
  }
  async function fetchHistory(id: number, older: boolean) {
    const thread = threadFor(id)
    if (thread.loading || (older && thread.cursor === null)) return
    thread.loading = true
    try {
      const page = await api.history(id, older ? thread.cursor ?? undefined : undefined, scope.signal)
      const incoming: ChatMessage[] = []
      for (const row of page.messages) {
        let blocks = publicMessageBlocks(row.content_blocks)
        if (row.reply_paged) {
          const cached = thread.messages.find(message => message.id === row.id)
          if (cached?.blocks.length) blocks = cached.blocks
          else {
            const chunks: string[] = []
            let offset = 0
            do {
              const piece = await api.messageReply(id, row.id, offset, scope.signal)
              if (piece.next_offset !== null && piece.next_offset <= offset) throw new ApiError('回复续读位置无效。')
              chunks.push(piece.text)
              if (piece.next_offset === null) break
              offset = piece.next_offset
            } while (!scope.signal.aborted)
            blocks = publicMessageBlocks(chunks.join(''))
          }
        }
        incoming.push({
          id: row.id, role: row.role, blocks, artifacts: row.artifacts,
          citations: row.role === 'assistant' ? publicRagCitations(row.citations) : [],
          failed: row.run_status === 'failed' || row.run_status === 'interrupted' || row.run_status === 'cancelled',
          replyRunId: row.reply_run_id ?? undefined, toolCount: row.tool_count ?? undefined, elapsed: row.elapsed_seconds ?? undefined,
          runId: row.harness_run_id ?? undefined, runStatus: row.run_status ?? undefined,
          errorCode: row.error_code, approvals: row.approvals, resultCompleteness: row.result_completeness,
        })
      }
      // A stale row must not reopen a terminal run. Still merge newer messages on the page.
      for (const [index, row] of incoming.entries()) {
        if (!row.runId || !activeStatus(row.runStatus)) continue
        const saved = thread.messages.find(m => m.id === row.id && m.runId === row.runId)
        if (!saved?.runStatus || activeStatus(saved.runStatus)) continue
        Object.assign(row, { runStatus: saved.runStatus, errorCode: saved.errorCode, failed: saved.failed,
          resultCompleteness: saved.resultCompleteness, approvals: saved.approvals })
        const reply = thread.messages.find(m => m.replyRunId === row.runId)
        if (reply && !incoming.some(m => m.replyRunId === row.runId)) incoming.splice(index + 1, 0, reply)
      }
      const prior = older ? thread.messages : thread.messages.map(message => ({ ...message, citations: [] }))
      Object.assign(thread, mergeChatHistory(prior, thread.latestIds, incoming,
        thread.cursor, page.next_cursor, older))
      if (thread.preview && thread.messages.some(m => m.replyRunId === thread.preview?.replyRunId)) {
        thread.preview = undefined
        thread.answer = undefined
      }
      thread.loaded = true
      thread.historyError = ''
    } catch (cause) {
      if (!isAborted(cause)) thread.historyError = errorMessage(cause)
    } finally {
      thread.loading = false
    }
  }

  async function receive(id: number, result: AgentChatResponse) {
    const thread = threadFor(id)
    if (result.conversation_id !== id) throw new ApiError('会话标识不匹配。')
    thread.runStatus = result.status
    thread.runErrorCode = result.error_code
    thread.cancellationPending = result.cancellation_pending === true
    thread.desktopCheck = result.desktop_check === true
    if (result.error_code !== 'execution_reconciliation_required') {
      thread.checkUntil = undefined
      thread.checkNotice = undefined
      thread.recoveredReply = undefined
    }
    if (activeStatus(result.status)) { thread.runId = result.run_id; return false }
    thread.runId = undefined
    thread.inspection = undefined
    thread.controlRequest = undefined
    thread.controlNotice = undefined
    sessionStorage.removeItem(pendingKey(id))
    const source = thread.messages.find(row => row.id === result.user_message_id)
    if (source) Object.assign(source, {runStatus: result.status, errorCode: result.error_code,
      resultCompleteness: result.result_completeness, runId: result.run_id, failed: result.status !== 'completed'})
    // Replace the matching stream and its saved row in one Vue render, including paged replies.
    if (result.assistant_message_id !== null && !result.reply_paged) {
      const saved: ChatMessage = {
        id: result.assistant_message_id, role: 'assistant', replyRunId: result.run_id,
        blocks: publicMessageBlocks(result.content_blocks), citations: publicRagCitations(result.citations),
        failed: result.result_completeness === 'partial',
      }
      const existing = thread.messages.findIndex(row => row.id === saved.id)
      if (existing < 0) thread.messages.push(saved)
      else Object.assign(thread.messages[existing], saved)
    }
    if (!result.reply_paged) {
      thread.preview = undefined
      thread.recoveredReply = undefined
      thread.answer = undefined
    }
    await load(id)
    if (thread.messages.some(row => row.id === result.assistant_message_id)) {
      thread.preview = undefined
      thread.recoveredReply = undefined
      thread.answer = undefined
    }
    thread.contextNotice = result.context_incomplete ? '部分较早消息未纳入这次回答。' : ''
    thread.toolProgress = thread.toolProgress.map(item => item.status === 'running' ? { ...item, status: 'unknown' } : item)
    const text = source?.blocks.find(block => block.type === 'text')?.text ?? ''
    onActivity(id, text, true)
    return true
  }

  async function watchHarness(id: number, runId: number, signal: AbortSignal) {
    const thread = threadFor(id)
    if (thread.eventRunId !== runId) {
      thread.eventRunId = runId
      thread.eventCursor = undefined
      thread.answer = undefined
      thread.modelAttempt = undefined
      thread.toolProgress = []
      thread.inspection = undefined
      thread.preview = undefined
      thread.recoveredReply = undefined
      thread.checkUntil = undefined
      thread.checkNotice = undefined
      await load(id)
    }
    while (!signal.aborted) {
      try {
        const run = await api.run(id, runId, signal)
        if (signal.aborted || run.run_id !== runId) return false
        thread.connectionNotice = ''
        // The run is authoritative. Neither a missing inspection nor a broken
        // queue listing may delay a completed reply or an acknowledged stop.
        if (await receive(id, run)) return true
        if (run.error_code === 'execution_reconciliation_required') {
          const seconds = Math.max(0, Math.min(120, run.check_window_seconds ?? 0))
          thread.checkUntil = Math.min(thread.checkUntil ?? Infinity, Date.now() + seconds * 1000)
        }
        const snapshot = await api.inspectRun(id, runId, signal).catch(cause => {
          if (signal.aborted || isAborted(cause) || accessError(cause)) throw cause
          thread.connectionNotice = '暂时无法刷新运行详情。'
        })
        if (signal.aborted || (snapshot && snapshot.run_id !== runId)) return false
        if (snapshot) thread.inspection = snapshot
        if (snapshot && (thread.eventCursor === undefined || !snapshot.history_available)) {
          thread.eventCursor = snapshot.cursor
          thread.toolProgress = []
        }
        if (snapshot?.history_available) {
          const logs = snapshot.observation?.logs?.items ?? []
          thread.toolProgress = mergeActivity(thread.toolProgress, logs)
          const activeModel = snapshot.observation?.statistics?.active.find(item => item.kind === 'model' && item.run_id === runId)
          const start = logs.find(row => row.event_type === 'model.started' && row.run_id === runId && row.execution_id === activeModel?.execution_id)
          if (start?.execution_id) thread.modelAttempt = `${start.execution_id}:${start.attempt}`
        }
        await refreshQueue(id, thread, signal)
        const control = thread.controlRequest
        if (control?.runId === runId && !thread.controlBusy) {
          const result = await api.queryControl(id, runId, control.id, signal).catch(cause => {
            if (accessError(cause) || signal.aborted) throw cause
            if (cause instanceof ApiError && cause.status === 404 && thread.controlRequest?.id === control.id) {
              thread.controlRequest = undefined
              thread.controlNotice = '操作尚未确认，请检查任务状态。'
            }
            return undefined
          })
          if (result && thread.controlRequest?.id === control.id) {
            thread.controlNotice = result.status === 'pending' ? '正在确认操作…' : result.status === 'applied' ? '' : requestLabel(result.status)
            if (result.status !== 'pending') thread.controlRequest = undefined
          }
        }
        if (thread.historyError) await load(id)
        if (run.recoverable_reply && !thread.recoveredReply && !thread.preview) {
          const chunks: string[] = []
          let version: string | null = null
          let offset = 0
          do {
            const page = await api.runReply(id, runId, offset, version, signal)
            if (page.next_offset !== null && page.next_offset <= offset) throw new ApiError('回复续读位置无效。')
            chunks.push(page.text)
            version = page.version
            if (page.next_offset === null) break
            offset = page.next_offset
          } while (!signal.aborted)
          if (chunks.some(Boolean) && !signal.aborted) {
            thread.preview = undefined
            thread.recoveredReply = { id: -runId, role: 'assistant', replyRunId: runId, provisional: true,
              blocks: [{ type: 'text', text: chunks.join('') }], failed: true }
          }
        }
        if (run.error_code === 'execution_reconciliation_required') {
          // Receipt checks belong to the Worker. This loop only reads status, and
          // neither a refresh nor the original queue can restart an expired window.
          const remaining = (thread.checkUntil ?? 0) - Date.now()
          if (remaining <= 0) {
            if (thread.desktopCheck && run.check_window_seconds != null && !thread.checkNotice) {
              thread.checkNotice = '自动核实时间已到，仍无法确认写入结果。可手动核实本机记录，请勿重复写入。'
            }
            return true
          }
          await new Promise<void>(resolve => {
            const wake = () => {
              clearTimeout(timer)
              signal.removeEventListener('abort', wake)
              if (wakeChecks.get(id) === wake) wakeChecks.delete(id)
              resolve()
            }
            const timer = setTimeout(wake, Math.min(5000, remaining))
            wakeChecks.set(id, wake)
            signal.addEventListener('abort', wake, { once: true })
            if (signal.aborted) wake()
          })
          continue
        }
      } catch (cause) {
        if (signal.aborted || cause instanceof ApiError && [401, 403, 404].includes(cause.status)) throw cause
        if (thread.checkUntil !== undefined && thread.checkUntil <= Date.now()) {
          thread.checkNotice = '暂时无法读取最新状态，请检查连接后再核实。'
          return true
        }
        thread.connectionNotice = '连接中断，正在重新连接原任务…'
        await new Promise(resolve => setTimeout(resolve, 1_000))
        continue
      }
      const window = new AbortController()
      const wake = () => window.abort()
      wakeChecks.set(id, wake)
      const timer = setTimeout(wake, 4_000)
      try {
        await api.watchRun(id, runId, thread.eventCursor ?? 0, event => {
          if (thread.runId !== runId || signal.aborted) return
          if (event.seq === null) {
            const frame = acceptAnswer(thread.answer, runId, event, thread.modelAttempt)
            if (frame && frame !== thread.answer && !thread.messages.some(m => m.replyRunId === runId)) {
              thread.answer = frame
              thread.preview = { id: -runId, role: 'assistant', replyRunId: runId, provisional: true,
                blocks: [{ type: 'text', text: frame.text }] }
            }
            return
          }
          if (event.seq <= (thread.eventCursor ?? 0)) return
          thread.eventCursor = event.seq
          if (!event.data || typeof event.data !== 'object') return
          const data = event.data as { execution_id?: string; attempt?: number; operation?: string; action?: string; outcome?: string; progress?: string; error_code?: string }
          if (typeof data.execution_id !== 'string' || !Number.isSafeInteger(data.attempt)) return
          if (event.event_type === 'model.started' && event.run_id === runId) thread.modelAttempt = `${data.execution_id}:${data.attempt}`
          thread.toolProgress = mergeActivity(thread.toolProgress, [{ ...data, seq: event.seq, run_id: event.run_id, event_type: event.event_type, timestamp: '' }])
        }, AbortSignal.any([window.signal, signal]))
      } catch (cause) {
        if (signal.aborted || cause instanceof ApiError && [401, 403, 404].includes(cause.status)) throw cause
        if (!window.signal.aborted) { thread.connectionNotice = '连接中断，正在重新连接原任务…'; await new Promise(resolve => setTimeout(resolve, 1_000)) }
      } finally {
        clearTimeout(timer)
        if (wakeChecks.get(id) === wake) wakeChecks.delete(id)
      }
    }
    return false
  }

  async function recover(id: number) {
    const thread = threadFor(id)
    if (thread.sending || scope.signal.aborted) return
    thread.sending = true
    const controller = new AbortController()
    streams.set(id, controller)
    const signal = AbortSignal.any([controller.signal, scope.signal])
    let previousKey = sessionStorage.getItem(pendingKey(id))
    try {
      while (!signal.aborted) {
        try {
          let run: AgentChatResponse | null = null
          if (previousKey) {
            try { run = await api.runByRequest(id, previousKey, signal) }
            catch (cause) {
              if (!(cause instanceof ApiError && cause.status === 404)) throw cause
              sessionStorage.removeItem(pendingKey(id))
              previousKey = null
            }
          }
          if (!run) run = await api.activeRun(id, signal)
          if (signal.aborted) break
          if (run && (run.conversation_id !== id || (previousKey && previousKey !== run.client_request_id))) {
            thread.error = '会话或请求标识不匹配。'
            break
          }
          previousKey = null
          thread.connectionNotice = ''
          if (thread.historyError) await load(id)
          if (run) {
            if (thread.retry?.data.client_request_id === run.client_request_id) {
              acknowledge(thread, thread.retry)
              await load(id)
            }
            sessionStorage.setItem(pendingKey(id), run.client_request_id)
            thread.runId = run.run_id
            if (!await receive(id, run)) await watchHarness(id, run.run_id, signal)
            if (thread.runErrorCode === 'execution_reconciliation_required') break
            continue
          }
          const pending = new Set(thread.queue?.filter(row => row.status === 'pending').map(row => row.client_request_id))
          const lost = thread.followupRetry
          if (lost?.kind === 'queue') pending.add(lost.data.client_request_id)
          const refreshed = await refreshQueue(id, thread, signal)
          if (signal.aborted) break
          if (refreshed && thread.queue?.some(row => pending.has(row.client_request_id) && row.status === 'applied')) {
            // Promotion can race the preceding activeRun read.
            if (!lost) await load(id)
            continue
          }
          if (!refreshed || !thread.queue?.some(row => row.status === 'pending')) {
            thread.runId = undefined
            if (thread.retry) thread.error = '尚未确认上次发送。内容未变时再次发送会核对同一请求。'
            break
          }
        } catch (cause) {
          if (signal.aborted) break
          if (cause instanceof ApiError && [401, 403, 404].includes(cause.status)) {
            thread.connectionNotice = ''
            thread.error = errorMessage(cause)
            break
          }
          thread.connectionNotice = '连接中断，正在重新连接原任务…'
        }
        await new Promise(resolve => setTimeout(resolve, 1_000))
      }
    } finally {
      if (streams.get(id) === controller) streams.delete(id)
      thread.sending = false
      if (signal.aborted) thread.connectionNotice = ''
    }
  }

  function acknowledge(thread: ChatThread, snapshot: Submission) {
    if (thread.draftVersion === snapshot.version) thread.draft = ''
    snapshot.accepted()
    if (thread.retry?.data.client_request_id === snapshot.data.client_request_id) thread.retry = undefined
  }

  async function send(id: number, modelId: string, media: PublicMessageBlock[], accepted: () => void, answerOnly = false) {
    const thread = threadFor(id)
    if (thread.sending || thread.followupBusy || thread.runId != null || scope.signal.aborted) return
    const message = thread.draft.trim()
    if ((!message && !media.length) || Array.from(message).length > AGENT_MESSAGE_LIMIT) return
    if (thread.followupRetry) {
      // Enter changed from follow-up to normal send while offline. Never turn
      // an unconfirmed steer/queue request into a fresh task.
      return followup(id, modelId, media, thread.followupRetry.kind, accepted)
    }
    if (thread.retry?.data.answer_only && thread.draftVersion === thread.retry.version) answerOnly = true
    const data: ChatRequest = {
      client_request_id: '', model_id: modelId, planning_mode: answerOnly ? 'auto' : thread.planningMode,
      ...(answerOnly ? {answer_only: true} : {}),
      content_blocks: [...(message ? [{ type: 'text' as const, text: message }] : []), ...media],
    }
    const previous = thread.retry?.data
    data.client_request_id = previous && JSON.stringify({...previous, client_request_id: ''}) === JSON.stringify(data)
      ? previous.client_request_id : crypto.randomUUID()
    const snapshot = {data, version: thread.draftVersion, accepted}
    thread.submitting = true
    thread.sending = true
    thread.connectionNotice = ''
    thread.error = ''
    thread.contextNotice = ''
    thread.toolProgress = []
    thread.retry = snapshot
    sessionStorage.setItem(pendingKey(id), data.client_request_id)
    const controller = new AbortController()
    streams.set(id, controller)
    let unresolved = false
    function showAccepted(result: AgentChatResponse) {
      if (result.conversation_id !== id || result.client_request_id !== data.client_request_id) throw new ApiError('会话或请求标识不匹配。')
      thread.runId = result.run_id
      thread.submitting = false
      acknowledge(thread, snapshot)
      if (!thread.messages.some(row => row.id === result.user_message_id)) {
        thread.messages.push({ id: result.user_message_id, role: 'user', blocks: data.content_blocks,
          runId: result.run_id, runStatus: result.status })
      }
      onActivity(id, message, false)
    }
    try {
      const result = await api.admitChat(id, data, controller.signal)
      showAccepted(result)
      unresolved = !await receive(id, result) && !await watchHarness(id, result.run_id, controller.signal)
    } catch (cause) {
      if (scope.signal.aborted) return
      if (cause instanceof ApiError && cause.status >= 400 && cause.status < 500) {
        sessionStorage.removeItem(pendingKey(id))
        thread.retry = undefined
      } else {
        unresolved = !controller.signal.aborted
      }
      if (!isAborted(cause)) {
        if (unresolved) thread.connectionNotice = '连接中断，正在核对原请求…'
        else thread.error = errorMessage(cause)
      }
    } finally {
      if (streams.get(id) === controller) streams.delete(id)
      thread.submitting = false
      thread.sending = false
    }
    if ((unresolved || thread.followupRetry || thread.queue?.some(row => row.status === "pending")) && !controller.signal.aborted
        && thread.runErrorCode !== 'execution_reconciliation_required') void recover(id)
  }

  function disconnect(id: number) {
    streams.get(id)?.abort()
    for (const message of threads.get(id)?.messages ?? []) message.citations = []
  }

  function acceptFollowup(id: number, thread: ChatThread, sent: Followup, response: QueueResponse | RunControlResponse | AgentChatResponse) {
    const key = sent.data.client_request_id
    if (thread.followupRetry?.data.client_request_id !== key) return
    if (response.client_request_id !== key || response.conversation_id !== id ||
        ('kind' in response ? response.kind !== sent.kind : sent.kind !== 'queue') ||
        (sent.kind === 'steer' && response.run_id !== sent.runId)) throw new ApiError('后续消息标识不匹配。')
    thread.followupRetry = undefined
    if ('kind' in response && response.status !== 'pending' && response.status !== 'applied') {
      thread.error = `后续消息${requestLabel(response.status)}，请核对后再发送。`
      return
    }
    if ('kind' in response && response.kind === 'queue' && response.status === 'pending' &&
        !thread.queue?.some(row => row.client_request_id === key)) {
      thread.queue = [...(thread.queue ?? []), response]
    }
    if (sent.kind === 'steer' && thread.runId === sent.runId) {
      if (response.status === 'pending' && !thread.controlRequest) thread.controlRequest = { runId: sent.runId!, kind: 'steer', id: key }
      thread.controlNotice = `引导当前任务 · ${requestLabel(response.status)}`
    }
    if (thread.error === unconfirmedFollowup) thread.error = ''
    acknowledge(thread, sent)
  }

  async function lookupFollowup(id: number, sent: Followup, signal: AbortSignal, rows?: QueueResponse[]) {
    const key = sent.data.client_request_id
    return sent.kind === 'queue'
      ? rows?.find(row => row.client_request_id === key) ?? api.queuedRequest(id, key, signal)
      : api.queryControl(id, sent.runId!, key, signal)
  }

  async function refreshQueue(id: number, thread: ChatThread, signal: AbortSignal) {
    const rows = await api.queueRequests(id, signal).catch(cause => {
      if (signal.aborted || isAborted(cause) || accessError(cause)) throw cause
      thread.connectionNotice = '暂时无法刷新排队列表。'
      return undefined
    })
    if (signal.aborted) return false
    if (rows) thread.queue = rows.filter(row => row.conversation_id === id)
    const sent = thread.followupRetry
    if (sent && !thread.followupBusy) {
      try {
        const result = await lookupFollowup(id, sent, signal, rows)
        if (!signal.aborted) {
          acceptFollowup(id, thread, sent, result)
          await load(id)
        }
      } catch (cause) {
        if (signal.aborted || isAborted(cause) || accessError(cause)) throw cause
        // Even a 404 during reconnect can race a commit. Keep the original ID.
        if (thread.followupRetry === sent && !thread.error) thread.error = unconfirmedFollowup
      }
    }
    return !!rows
  }

  async function followup(id: number, modelId: string, media: PublicMessageBlock[], kind: 'queue' | 'steer', accepted: () => void) {
    const thread = threadFor(id)
    const previous = thread.followupRetry
    if (thread.followupBusy || scope.signal.aborted) return
    if (!previous && kind === 'steer' && (thread.runId === undefined || thread.runErrorCode === 'execution_reconciliation_required' || thread.cancellationPending)) return
    const text = thread.draft.trim()
    if ((!text && !media.length) || Array.from(text).length > AGENT_MESSAGE_LIMIT) return
    const request: ChatRequest = { client_request_id: previous?.data.client_request_id ?? crypto.randomUUID(), model_id: modelId,
      planning_mode: kind === 'steer' ? 'auto' : thread.planningMode, content_blocks: [...(text ? [{ type: 'text' as const, text }] : []), ...media] }
    const runId = kind === 'steer' ? thread.runId : undefined
    const sent = previous ?? { kind, runId, data: request, version: thread.draftVersion, accepted }
    thread.followupBusy = true
    thread.error = ''
    try {
      let response
      if (previous) {
        try { response = await lookupFollowup(id, previous, scope.signal) }
        catch (cause) {
          if (!(cause instanceof ApiError && cause.status === 404)) throw cause
          // Only an explicit retry of the same action may reuse its request ID.
          if (previous.kind !== kind || previous.runId !== runId || JSON.stringify(previous.data) !== JSON.stringify(request)) {
            thread.followupRetry = undefined
            thread.error = '未查到上次后续消息，草稿已保留。请核对后再发送。'
            return
          }
          if (kind === 'steer' && (thread.cancellationPending || thread.runErrorCode === 'execution_reconciliation_required')) return
        }
      }
      if (!response) {
        thread.followupRetry = sent
        try {
          response = kind === 'queue' ? await api.queueChat(id, request) : await api.steerRun(id, runId!, request)
        } catch (cause) {
          if (cause instanceof ApiError && cause.status >= 400 && cause.status < 500) {
            thread.followupRetry = undefined
            throw cause
          }
          if (isAborted(cause)) throw cause
          response = await lookupFollowup(id, sent, scope.signal)
        }
      }
      acceptFollowup(id, thread, sent, response)
      if (kind === 'queue') await refreshQueue(id, thread, scope.signal)
      await load(id)
    } catch (cause) {
      if (!isAborted(cause)) thread.error = thread.followupRetry && !accessError(cause) ? unconfirmedFollowup : errorMessage(cause)
    } finally { thread.followupBusy = false }
    if (!thread.sending) void recover(id)
  }

  async function cancelQueue(id: number, requestId: string) {
    const thread = threadFor(id)
    try { await api.cancelQueue(id, requestId); thread.queue = await api.queueRequests(id, scope.signal) }
    catch (cause) { if (!isAborted(cause)) thread.error = errorMessage(cause) }
  }

  async function control(id: number, kind: ControlKind) {
    const thread = threadFor(id)
    const runId = thread.runId
    if (runId === undefined || thread.controlBusy || thread.cancellationPending) return
    const previous = thread.controlRequest
    const requestId = previous?.runId === runId && previous.kind === kind ? previous.id : crypto.randomUUID()
    thread.controlRequest = { runId, kind, id: requestId }
    thread.controlBusy = true
    try {
      const result = await api.controlRun(id, runId, kind, requestId)
      if (thread.runId !== runId) return
      if (kind === 'cancel' && result.status === 'pending') thread.cancellationPending = true
      thread.controlNotice = result.status === 'pending' ? '正在确认操作…' : result.status === 'applied' ? '' : requestLabel(result.status)
      if (result.status !== 'pending') thread.controlRequest = undefined
    } catch (cause) {
      if (thread.runId === runId && !isAborted(cause)) {
        if (cause instanceof ApiError && cause.status >= 400 && cause.status < 500) thread.controlRequest = undefined
        thread.error = errorMessage(cause)
      }
    } finally {
      thread.controlBusy = false
      if (thread.runId === runId && !scope.signal.aborted) {
        wakeChecks.get(id)?.()
        if (!thread.sending) void recover(id)
      }
    }
  }

  async function reconcile(id: number) {
    const thread = threadFor(id)
    const runId = thread.runId
    if (!runId || thread.checkBusy || thread.runErrorCode !== 'execution_reconciliation_required') return
    thread.checkBusy = true
    let notice = ''
    try {
      if (thread.desktopCheck) {
        if (!projectDevice || !(await projectDevice.status()).online) notice = '请先在设置中连接原设备。'
        else if (thread.runId === runId) notice = receiptNotice(await projectDevice.reconcile(String(runId)))
      }
      if (scope.signal.aborted || thread.runId !== runId) return
      const current = await api.run(id, runId, scope.signal)
      if (current.run_id !== runId || thread.runId !== runId) return
      if (current.error_code === 'execution_reconciliation_required') {
        const time = new Date().toLocaleTimeString([], {hour: '2-digit', minute: '2-digit', second: '2-digit'})
        thread.checkNotice = `${time} · ${notice || '上次操作的结果仍未确认。'}`
        // A successful receipt still needs the Worker to process it. Give that
        // transition a few status reads, not another automatic device check.
        if (thread.desktopCheck && !current.desktop_check) thread.checkUntil = Date.now() + 8_000
      }
    } catch {
      if (thread.runId === runId) thread.checkNotice = '这次核实没有收到确认，请检查原设备和服务连接。'
    } finally {
      thread.checkBusy = false
      if (!scope.signal.aborted && thread.runId === runId) {
        wakeChecks.get(id)?.()
        if (!thread.sending) void recover(id)
      }
    }
  }

  function expireHistory(id: number, rootRunId: number) {
    const thread = threads.get(id)
    if (!thread) return
    for (const message of thread.messages) {
      if (message.runId === rootRunId) message.approvals = []
    }
    if (thread.inspection?.root_run_id === rootRunId) {
      thread.inspection = undefined
    }
    if (thread.eventRunId === rootRunId) thread.toolProgress = []
  }

  function forget(id: number) {
    disconnect(id)
    threads.delete(id)
    sessionStorage.removeItem(pendingKey(id))
  }
  onScopeDispose(() => { scope.abort(); for (const stream of streams.values()) stream.abort(); threads.clear() })
  return {
    getThread: (id: number) => threads.get(id),
    setDraft: (id: number, value: string) => { if (!scope.signal.aborted) { const thread = threadFor(id); thread.draft = value; thread.draftVersion++ } },
    setPlanningMode: (id: number, mode: PlanningMode) => { if (!scope.signal.aborted) threadFor(id).planningMode = mode },
    generatingIds, send, load, recover, forget, disconnect, control, reconcile, followup, cancelQueue, expireHistory,
  }
}
