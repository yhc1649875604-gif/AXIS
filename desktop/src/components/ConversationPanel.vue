<script setup lang="ts">
import { computed, nextTick, onMounted, onUnmounted, ref, watch } from 'vue'
import { ArrowUp, Check, ChevronDown, CodeXml, CircleCheck, Ellipsis, Pause, Play, Square, FileText, FolderOpen, Layers3, Lightbulb, LoaderCircle, Paperclip, Plus, RefreshCw, X } from 'lucide-vue-next'
import RunTimeline from './RunTimeline.vue'
import MessageActions from './MessageActions.vue'
import AppIcon from './AppIcon.vue'
import ArtifactCard from './ArtifactCard.vue'
import RunInteraction from './RunInteraction.vue'
import ProjectChanges from './ProjectChanges.vue'
import ChatMessageContent from './ChatMessageContent.vue'
import RagCitationList from './rag/RagCitationList.vue'
import ComposerAttachments from './ComposerAttachments.vue'
import type { AttachmentItem } from '../composables/useAttachments'
import { attachmentBlockReason } from '../lib/modelAttachments'
import { ASSET_ACCEPT } from '../lib/assetUpload'
import { pickProjectFolder, projectDevice } from '../lib/projectFolder'
import type { ChatMessage, Conversation, ControlKind, QueueResponse, RunInspection, RunStatus, RunApproval, RunTodo, ModelOption, PlanningMode } from '../lib/types'
import { approvalLabel, queueLabel, runLabel, todoLabel } from '../lib/runPresentation'
import type { ToolProgress } from '../lib/toolProgress'
import { AGENT_MESSAGE_LIMIT } from '../lib/types'

const props = defineProps<{
  conversation: Conversation | null
  axisStart: boolean
  creating: boolean
  loading: boolean
  pendingSelection: boolean
  models: readonly ModelOption[]
  modelsLoading: boolean
  modelsError: string
  modelError: string
  changingModel: boolean
  mutationBusy: boolean
  messages: readonly ChatMessage[]
  draft: string
  sending: boolean
  submitting: boolean
  activityRunId?: number
  controlPending?: string
  planningMode: PlanningMode
  connectionNotice: string
  runId?: number
  runStatus?: RunStatus
  runErrorCode?: string | null
  cancellationPending?: boolean
  desktopCheck?: boolean
  checkNotice?: string
  checkBusy?: boolean
  inspection?: RunInspection
  controlNotice?: string
  controlBusy?: boolean
  queue?: QueueResponse[]
  followupBusy?: boolean
  chatError: string
  contextNotice: string
  toolProgress: readonly ToolProgress[]
  olderAvailable: boolean
  historyLoading: boolean
  attachments: readonly AttachmentItem[]
  attachmentNotice: string
  attachmentBusy: boolean
}>()
const emit = defineEmits<{
  reconcile: []
  regenerate: [text: string]
  notify: [message: string, error?: boolean]
  inspect: [runId: number]; loadOlder: []; recover: []; knowledge: []; planningMode: [mode: PlanningMode]; control: [kind: ControlKind]; followup: [kind: "queue" | "steer"]; cancelQueue: [id: string]; create: []; retryModels: []; model: [modelId: string]; draft: [value: string]; send: []; attach: [files: File[]]; retryAttachment: [id: number]; removeAttachment: [id: number] }>()
const activeModel = computed(() => props.models.find(model => model.id === props.conversation?.model_id))
const modelUnknown = computed(() => !!props.conversation && !activeModel.value)
const count = computed(() => Array.from(props.draft.trim()).length)
const attachmentReason = computed(() => attachmentBlockReason(activeModel.value, props.attachments))
const attachmentsReady = computed(() => !attachmentReason.value)
const canSend = computed(() => !!props.conversation && activeModel.value?.available === true && activeModel.value.harnessEnabled && !props.modelsError && !props.modelsLoading && !props.sending && !props.mutationBusy && (count.value > 0 || props.attachments.length > 0) && count.value <= AGENT_MESSAGE_LIMIT && attachmentsReady.value)
const canFollowup = computed(() => !!props.conversation && activeModel.value?.harnessEnabled === true && activeModel.value.available && !props.modelsError && !props.mutationBusy && !props.followupBusy && (count.value > 0 || props.attachments.length > 0) && count.value <= AGENT_MESSAGE_LIMIT && attachmentsReady.value)
const draftValue = computed({ get: () => props.draft, set: (value: string) => emit('draft', value) })
const messageScroll = ref<HTMLElement | null>(null)
const pickingFolder = ref(false)
const canPickFolder = computed(() => !!projectDevice && activeModel.value?.harnessEnabled)

async function authorizeFolder() {
  if (!canPickFolder.value || pickingFolder.value) return
  const conversation = props.conversation?.id
  const run = props.runId
  const question = selectedApproval.value
  pickingFolder.value = true
  try {
    const grant = await pickProjectFolder()
    if (!grant || props.conversation?.id !== conversation) return
    // Granting access must not answer a question or approve an operation on behalf of the user.
    const waiting = question && question === selectedApproval.value
    if (run && props.runId === run && checkingExecution.value && props.desktopCheck && !props.checkBusy) emit('reconcile')
    emit('notify', waiting ? '文件夹已授权。请回复补充信息，继续核验目标。' : '文件夹已授权')
  } catch {
    if (props.conversation?.id === conversation) emit('notify', '未能授权文件夹，请检查设备连接或选择其他文件夹。', true)
  } finally { pickingFolder.value = false }
}

function approvalsFor(message: ChatMessage): RunApproval[] {
  if (!message.runId) return []
  if (props.inspection?.run_id === message.runId) return props.inspection.history_available
    ? (props.inspection.approvals ?? []).map(effectiveApproval).filter(row => row.status !== 'pending') : []
  return (message.approvals ?? []).map(effectiveApproval)
}
const resolvedApprovals = ref<Record<string, RunApproval>>({})
function approvalKey(row: RunApproval) { return `${row.run_id}:${row.id}:${row.request_hash}` }
function effectiveApproval(row: RunApproval) { return row.status === 'pending' ? resolvedApprovals.value[approvalKey(row)] ?? row : row }
function recordResolution(row: RunApproval) { resolvedApprovals.value[approvalKey(row)] = row }
const activeApprovals = computed(() => props.inspection?.run_id === props.runId ? (props.inspection?.approvals ?? []).map(effectiveApproval) : [])
const pendingApprovals = computed(() => props.runId != null && props.runStatus === 'waiting' ? activeApprovals.value.filter(row => row.status === 'pending') : [])
const selectedApproval = ref('')
watch(pendingApprovals, rows => {
  if (!rows.some(row => approvalKey(row) === selectedApproval.value)) selectedApproval.value = rows[0] ? approvalKey(rows[0]) : ''
}, { immediate: true })
watch(() => props.conversation?.id, () => { resolvedApprovals.value = {}; selectedApproval.value = pendingApprovals.value[0] ? approvalKey(pendingApprovals.value[0]) : '' })
function planChanges(row: RunApproval) {
  const previous = Array.isArray(row.payload.previous) ? row.payload.previous as RunTodo[] : []
  const candidate = row.decision_payload?.todos ?? (Array.isArray(row.payload.candidate) ? row.payload.candidate as RunTodo[] : [])
  const prior = new Map(previous.map(todo => [todo.id, todo]))
  return candidate.map(todo => {
    const before = prior.get(todo.id)
    const change = todo.status === 'cancelled' ? '取消' : todo.status === 'skipped' ? '跳过'
      : !before ? '新增' : before.content !== todo.content || before.status !== todo.status || before.reason !== todo.reason ? '修改' : ''
    return { todo, change, before: before && before.content !== todo.content ? before.content : undefined }
  })
}
const followupMode = ref<'queue' | 'steer'>('queue')
const active = computed(() => !!props.runId && !!props.runStatus && ['pending','running','paused','waiting'].includes(props.runStatus))
const hasDraft = computed(() => count.value > 0 || props.attachments.length > 0)
const stopping = computed(() => props.cancellationPending || props.controlPending === 'cancel')
const busyControl = computed(() => props.controlBusy || stopping.value || (!checkingExecution.value && !!props.controlPending && props.controlPending !== 'steer'))
const pauseAllowed = computed(() => props.runStatus === 'running' && !checkingExecution.value)
watch([() => props.conversation?.id, () => props.runId], () => { followupMode.value = 'queue'; closeMenu() })
const runMessages = computed(() => new Map(props.messages.filter(m => m.runId).map(m => [m.runId, m])))
function editPrompt(text: string) {
  if (draftValue.value.trim() || props.attachments.length) {
    emit('notify', '请先处理当前草稿和附件，以免覆盖。', true)
    return
  }
  draftValue.value = text
  void nextTick(() => messageInput.value?.focus())
}
const checkingExecution = computed(() => props.runErrorCode === 'execution_reconciliation_required')
const statusLabel = computed(() => {
  if (checkingExecution.value) {
    if (props.checkBusy) return '正在核实上次操作…'
    if (props.cancellationPending) return '已请求停止，等待核实'
    return props.desktopCheck ? '本机文件操作结果待确认' : '操作结果待确认'
  }
  if (stopping.value) return props.cancellationPending ? '已请求停止' : '正在提交停止请求…'
  return runLabel(props.sending && !props.runId ? undefined : props.runStatus, activeApprovals.value)
})
const explicitQueue = computed(() => active.value && (checkingExecution.value || stopping.value))
const checkDetails = computed(() => props.checkNotice || (props.cancellationPending
  ? '还不能确认原操作是否已停止。请先不要重复提交。'
  : props.desktopCheck ? '未能确认文件是否已写入。核实只读取原设备记录，不会再次写入。'
    : '上次操作的结果还不确定，请先不要重复执行。'))
const queuePending = computed(() => props.queue?.filter(row => row.status === 'pending') ?? [])
const activePlan = computed(() => props.inspection?.history_available && props.inspection.planning_available && props.inspection.planning_completed ? props.inspection.todos : [])
const hasCurrentTaskMessage = computed(() => props.messages.some(message => message.runId === props.runId && props.runId !== undefined))
const pendingPlans = computed(() => pendingApprovals.value.filter(row => row.kind === 'plan'))
function viewPendingPlan(approval: RunApproval) {
  const element = messageScroll.value?.querySelector<HTMLDetailsElement>(`[data-plan-id="${approval.id}"]`)
  if (!element) return
  element.open = true
  element.scrollIntoView({ block: 'start', behavior: 'smooth' })
}

type ComposerMenu = 'tools' | 'model' | 'control' | 'send'
const controlPicker = ref<HTMLElement | null>(null)
const sendPicker = ref<HTMLElement | null>(null)
const toolsPicker = ref<HTMLElement | null>(null)
const modelPicker = ref<HTMLElement | null>(null)
const openMenu = ref<ComposerMenu | null>(null)
const menuRoot = computed(() => openMenu.value ? ({model:modelPicker, tools:toolsPicker, control:controlPicker, send:sendPicker})[openMenu.value].value : null)
const modelDisabled = computed(() => active.value || props.modelsLoading || !!props.modelsError || !props.models.length || props.changingModel || props.sending || props.mutationBusy || props.loading)
const modelLabel = computed(() => activeModel.value?.name ?? (props.modelsLoading ? '加载模型…' : props.modelsError ? '模型加载失败' : '选择模型'))

function closeMenu(restoreFocus = false) {
  if (restoreFocus) menuRoot.value?.querySelector<HTMLButtonElement>('[aria-haspopup="menu"]')?.focus()
  openMenu.value = null
}
function menuItems() {
  return Array.from(menuRoot.value?.querySelectorAll<HTMLButtonElement>('[role="menu"] button:not(:disabled)') ?? [])
}
async function showMenu(menu: ComposerMenu, last = false) {
  if (menu === 'model' && modelDisabled.value) return
  openMenu.value = menu
  await nextTick()
  if (openMenu.value !== menu) return
  const options = menuItems()
  const target = last ? options.at(-1) : options.find(option => option.getAttribute('aria-checked') === 'true') ?? options[0]
  target?.focus()
}
function toggleMenu(menu: ComposerMenu) {
  if (openMenu.value === menu) closeMenu(true)
  else void showMenu(menu)
}
function navigateMenu(event: KeyboardEvent) {
  if (!['ArrowDown', 'ArrowUp', 'Home', 'End'].includes(event.key)) return
  event.preventDefault()
  const options = menuItems()
  if (!options.length) return
  const current = options.indexOf(document.activeElement as HTMLButtonElement)
  if (event.key === 'Home') options[0]?.focus()
  else if (event.key === 'End') options.at(-1)?.focus()
  else {
    const direction = event.key === 'ArrowDown' ? 1 : -1
    options[(current + direction + options.length) % options.length]?.focus()
  }
}
function chooseModel(id: string) {
  if (modelDisabled.value || !props.models.some(model => model.id === id && model.available)) return
  closeMenu(true)
  // 当前选中项只由后端确认的会话模型驱动。
  if (id !== props.conversation?.model_id) emit('model', id)
}
function useComposerTool(action: () => void) {
  closeMenu(true)
  action()
}
function togglePlanningMode() {
  emit('planningMode', props.planningMode === 'required' ? 'auto' : 'required')
}
function disablePlanningMode() {
  emit('planningMode', 'auto')
  void nextTick(() => toolsPicker.value?.querySelector<HTMLButtonElement>('[aria-haspopup="menu"]')?.focus())
}
function onMenuFocusOut(event: FocusEvent) {
  if (openMenu.value && event.currentTarget === menuRoot.value && !menuRoot.value?.contains(event.relatedTarget as Node | null)) closeMenu()
}
function dismissMenu(event: KeyboardEvent) {
  if (event.currentTarget !== menuRoot.value) return
  event.preventDefault()
  event.stopPropagation()
  closeMenu(true)
}
function onOutsidePointer(event: PointerEvent) {
  if (openMenu.value && !menuRoot.value?.contains(event.target as Node | null)) closeMenu()
}
watch(modelDisabled, disabled => {
  if (disabled && openMenu.value === 'model') closeMenu(menuRoot.value?.contains(document.activeElement))
})
watch(() => props.conversation?.id, () => {
  if (openMenu.value) closeMenu(menuRoot.value?.contains(document.activeElement))
})
watch(() => pendingApprovals.value.length, count => { if (count) closeMenu() })
onMounted(() => document.addEventListener('pointerdown', onOutsidePointer))
onUnmounted(() => document.removeEventListener('pointerdown', onOutsidePointer))

const fileInput = ref<HTMLInputElement | null>(null)
const messageInput = ref<HTMLTextAreaElement | null>(null)
function composeCode() {
  if (!draftValue.value.trim()) draftValue.value = '帮我编写代码，实现以下需求：'
  messageInput.value?.focus()
}
let pickingFor: number | undefined
function pickFile() {
  if (!props.conversation) return
  pickingFor = props.conversation.id
  fileInput.value?.click()
}
function fileSelected(event: Event) {
  const input = event.currentTarget as HTMLInputElement
  const files = Array.from(input.files ?? [])
  input.value = ''
  if (files.length && props.conversation?.id === pickingFor) emit('attach', files)
  pickingFor = undefined
}
function attachDropped(event: DragEvent) {
  const files = Array.from(event.dataTransfer?.files ?? [])
  if (files.length && props.conversation) emit('attach', files)
}
function pasteImages(event: ClipboardEvent) {
  const files = Array.from(event.clipboardData?.files ?? []).filter(file => file.type.startsWith('image/'))
  if (!files.length || !props.conversation) return
  event.preventDefault()
  emit('attach', files)
}
function send() {
  if (explicitQueue.value) {
    if (hasDraft.value) emit('notify', '草稿已保留。要作为后续任务发送，请点「加入队列」。')
    return
  }
  if (pendingApprovals.value.length || stopping.value || props.submitting || props.controlPending || props.controlBusy) return
  if (active.value && activeModel.value?.harnessEnabled) {
    if (canFollowup.value && (followupMode.value === 'queue' || props.runId)) emit('followup', followupMode.value)
  } else if (canSend.value) emit('send')
}
function onEnter(event: KeyboardEvent) {
  if (event.shiftKey || event.isComposing || event.keyCode === 229) return
  event.preventDefault()
  send()
}
// Resizing the composer, sidebar or inspector should not lose the last reply or
// pull a reader away from an earlier message.
watch(messageScroll, (scroll, _, onCleanup) => {
  if (!scroll) return
  let following = true
  const track = () => { following = scroll.scrollHeight - scroll.clientHeight - scroll.scrollTop < 48 }
  const observer = new ResizeObserver(() => {
    if (following) scroll.scrollTop = scroll.scrollHeight
  })
  observer.observe(scroll)
  const messages = scroll.querySelector('.message-list')
  if (messages) observer.observe(messages)
  scroll.addEventListener('scroll', track)
  onCleanup(() => {
    observer.disconnect()
    scroll.removeEventListener('scroll', track)
  })
}, { flush: 'post' })
watch(() => ({
  id: props.conversation?.id,
  ids: props.messages.map(message => message.id),
  last: props.messages.at(-1),
  sending: props.sending,
  steps: props.toolProgress.map(row => row.seq).join(),
  interactions: props.inspection?.approvals.map(row => `${row.id}:${row.status}:${row.consumed}`).join(','),
}), async (current, previous) => {
  const scroll = messageScroll.value
  const oldHeight = scroll?.scrollHeight ?? 0
  const oldTop = scroll?.scrollTop ?? 0
  const nearBottom = !scroll || oldHeight - scroll.clientHeight - oldTop < 90
  const prepended = previous !== undefined && previous.id === current.id && previous.ids[0] !== undefined && current.ids.indexOf(previous.ids[0]) > 0
  await nextTick()
  const target = messageScroll.value
  if (!target) return
  if (prepended) target.scrollTop = oldTop + target.scrollHeight - oldHeight
  else if (current.id !== previous?.id || nearBottom) target.scrollTop = target.scrollHeight
}, { immediate: true, flush: 'pre' })
</script>

<template>
  <main class="axis-chat-surface" :class="{ 'axis-chat-start': axisStart }">
    <template v-if="conversation">
      <div v-if="modelsError" class="error-box chat-error agent-inline-error" role="alert"><span>{{ modelsError }}</span><button class="secondary-button" :disabled="modelsLoading" @click="emit('retryModels')"><RefreshCw :size="14"/>重试</button></div>
      <div v-else-if="modelUnknown && !modelsLoading" class="info-box warning">{{ models.length ? '会话保存的模型不在可用列表中，请先选择一个可用模型。' : '当前没有可用模型。' }}<button v-if="!models.length" class="text-button" @click="emit('retryModels')">重新加载</button></div>
      <div v-if="axisStart" class="axis-chat-intro">
        <div class="axis-chat-intro-content">
          <div class="axis-brand"><AppIcon/><span>AXIS</span></div>
          <h1>有什么可以帮你的？</h1>
          <div class="axis-chat-cards">
            <button type="button" @click="composeCode"><CodeXml :size="17"/>编写代码</button>
            <button type="button" :disabled="attachmentBusy" @click="pickFile"><FileText :size="16"/>分析文件</button>
            <button type="button" @click="emit('knowledge')"><Layers3 :size="16"/>检索知识</button>
          </div>
        </div>
      </div>
      <div v-else ref="messageScroll" class="message-scroll agent-scroll" aria-label="本页聊天记录">
        <button v-if="olderAvailable" type="button" class="text-button" :disabled="historyLoading" @click="emit('loadOlder')">加载更早消息</button>
        <div v-if="!messages.length && !chatError && !submitting" class="axis-chat-empty">
          <AppIcon/>
          <h1>{{ conversation.title }}</h1>
          <p>{{ historyLoading ? '正在加载聊天记录…' : '还没有已加载的聊天记录。' }}</p>
        </div>
        <div class="message-list">
          <template v-for="message in messages" :key="message.replyRunId ? `reply-${message.replyRunId}` : message.id">
            <div :data-message-id="message.id" class="message-anchor">
            <article class="message agent-message" :class="message.role" :aria-label="message.role === 'assistant' ? 'AXIS 回复' : '你的消息'">
              <div class="message-body">
                <small v-if="message.provisional && checkingExecution && message.replyRunId === runId" class="task-context">先前的回复 · 操作结果尚未确认</small>
                <ChatMessageContent v-if="message.blocks.length || !message.artifacts?.length" :blocks="message.blocks" :markdown="message.role === 'assistant'"/>
                <ArtifactCard v-for="item in message.artifacts" :key="item.artifact_id" :item="item"/>
                <RagCitationList v-if="message.role === 'assistant' && message.id > 0 && message.citations?.length"
                  :conversation-id="conversation.id" :message-id="message.id" :items="message.citations"/>
                <MessageActions :message="message" :source="runMessages.get(message.replyRunId)" :busy="sending || active || hasDraft" @edit="editPrompt" @regenerate="emit('regenerate', $event)" @inspect="emit('inspect', $event)"/>
              </div>
            </article>
            </div>
            <div v-if="message.runId" class="task-interactions">
              <RunTimeline :conversation-id="conversation.id" :message="message" :active="active && message.runId === runId"
                :status="statusLabel" :notice="checkingExecution ? checkDetails : stopping ? '' : controlNotice"
                :checking="checkingExecution && message.runId === runId" :check-busy="checkBusy" :desktop-check="desktopCheck"
                @reconcile="emit('reconcile')"
                :inspection="inspection?.run_id === message.runId ? inspection : undefined"
                :activity="activityRunId === message.runId ? toolProgress : []" @inspect="emit('inspect', $event)"/>
              <template v-for="approval in approvalsFor(message)" :key="approvalKey(approval)">
                <details v-if="approval.kind === 'plan'" class="task-plan" :open="approval.status === 'pending'">
                  <summary>执行计划 · {{ approvalLabel(approval) }}</summary>
                  <p v-if="approval.payload.reason">{{ approval.payload.reason }}</p>
                  <small v-if="approval.payload.source === 'user_guidance'">依据你的引导调整</small>
                  <small v-else-if="approval.payload.source === 'agent_proposal'">由 Agent 提议</small>
                  <ol><li v-for="item in planChanges(approval)" :key="item.todo.id"><div>
                    <span>{{ item.todo.content }}</span>
                    <small v-if="item.change">{{ item.change }}<template v-if="item.todo.reason"> · {{ item.todo.reason }}</template></small>
                    <small v-if="item.before">原任务：{{ item.before }}</small>
                  </div></li></ol>
                </details>
                <p v-else-if="approval.status !== 'pending'" class="task-context">{{ approval.kind === 'input' ? '补充信息' : '操作确认' }} · {{ approvalLabel(approval) }}</p>
              </template>
              <ProjectChanges v-if="message.runId !== runId" :run-id="message.runId" :status="message.runStatus"/>
            </div>
          </template>
          <template v-for="approval in hasCurrentTaskMessage ? pendingPlans : activeApprovals" :key="approvalKey(approval)">
            <details v-if="approval.kind === 'plan'" class="task-plan" :data-plan-id="approval.id" :open="approval.status === 'pending'">
              <summary>{{ approval.status === 'pending' ? '待确认计划' : '执行计划' }} · {{ approvalLabel(approval) }}</summary>
              <p v-if="approval.payload.reason">{{ approval.payload.reason }}</p>
              <small v-if="approval.payload.source === 'user_guidance'">依据你的引导调整</small>
                  <small v-else-if="approval.payload.source === 'agent_proposal'">由 Agent 提议</small>
                  <ol><li v-for="item in planChanges(approval)" :key="item.todo.id"><div>
                    <span>{{ item.todo.content }}</span>
                    <small v-if="item.change">{{ item.change }}<template v-if="item.todo.reason"> · {{ item.todo.reason }}</template></small>
                    <small v-if="item.before">原任务：{{ item.before }}</small>
                  </div></li></ol>
            </details>
          </template>
          <details v-if="activePlan.length && !pendingPlans.length" class="task-plan" aria-label="执行计划" :open="sending">
            <summary>执行计划 · {{ activePlan.filter(todo => todo.status === 'completed').length }} / {{ activePlan.length }} 项完成</summary>
            <ul><li v-for="todo in activePlan" :key="todo.id"><CircleCheck v-if="todo.status === 'completed'" :size="16" class="plan-complete"/><span v-else class="plan-circle"/><div><span>{{ todo.content }}</span><small>{{ todoLabel(todo.status) }} <template v-if="todo.reason">• {{ todo.reason }}</template></small></div></li></ul>
          </details>
          <details v-if="queue?.some(item => item.status !== 'pending')" class="task-details">
            <summary>已处理的排队请求</summary>
            <ul><li v-for="item in queue.filter(row => row.status !== 'pending')" :key="item.client_request_id"><span>{{ item.summary || '排队消息' }} · {{ queueLabel(item.status) }}</span></li></ul>
          </details>
          <p v-if="contextNotice" class="task-context" role="status">{{ contextNotice }}</p>
          <p v-if="chatError" class="inline-problem" role="alert">{{ chatError }} <button v-if="!sending" type="button" class="text-button" @click="emit('recover')">重新检查</button></p>
        </div>
      </div>
      <div class="composer-area">
        <div class="composer-notices">
          <p v-if="submitting" role="status" class="task-context">正在发送…</p>
          <p v-if="active && !hasCurrentTaskMessage" role="status" class="task-context">{{ statusLabel }}
            <button v-if="checkingExecution" type="button" class="text-button" :disabled="checkBusy" @click="emit('reconcile')">重新核实</button>
          </p>
          <p v-if="conversation && !activeModel && !active && !modelsLoading && !modelsError && models.length" class="task-context" role="status">
            此会话原来的模型已停用。
            <button v-if="models.some(model => model.id === 'deepseek' && model.available)" class="text-button" type="button" :disabled="modelDisabled" @click="chooseModel('deepseek')">切换到 DeepSeek</button>
          </p>
          <p v-if="activeModel && !activeModel.available" class="info-box warning">{{ activeModel.unavailableReason || '当前模型不可用，请选择其他模型。' }}</p>
          <p v-if="attachmentReason" class="info-box" role="status">{{ attachmentReason }}</p>
          <p v-if="modelError" class="error-box agent-inline-error" role="alert">{{ modelError }}</p>
          <p v-if="connectionNotice" class="task-context" role="status">{{ connectionNotice }}</p>
          <details v-if="queuePending.length" class="queue-preview">
            <summary>{{ queuePending.length }} 项已加入队列</summary>
            <div class="queue-preview-list"><div v-for="(item, index) in queuePending" :key="item.client_request_id" class="queue-item">
              <span>{{ item.summary || `消息 ${index+1}` }} · 等待执行</span><button class="text-button" @click="emit('cancelQueue', item.client_request_id)">取消排队</button>
            </div></div>
          </details>
        </div>
        <section v-if="pendingApprovals.length" class="pending-interactions" aria-label="待处理人工确认">
          <div v-if="pendingApprovals.length > 1" class="pending-tabs" role="group" aria-label="切换待处理请求">
            <button v-for="(approval, index) in pendingApprovals" :key="approvalKey(approval)" type="button" class="text-button" :aria-pressed="selectedApproval === approvalKey(approval)" @click="selectedApproval = approvalKey(approval)">{{ index + 1 }}. {{ approval.kind === 'input' ? '补充信息' : approval.kind === 'plan' ? '计划确认' : '操作确认' }}</button>
          </div>
          <RunInteraction v-for="approval in pendingApprovals" v-show="selectedApproval === approvalKey(approval)" :key="approvalKey(approval)" :conversation-id="conversation.id" :approval="approval" :active="true" @resolved="recordResolution" @view-plan="viewPendingPlan(approval)">
            <template #stop><button type="button" class="text-button" :disabled="busyControl" @click="emit('control','cancel')"><Square :size="12" fill="currentColor"/>{{ stopping ? '正在停止…' : '停止任务' }}</button></template>
            <template #input-action="{ busy }">
              <button v-if="canPickFolder" type="button" class="text-button" :disabled="busy || pickingFolder" @click="authorizeFolder">
                <FolderOpen :size="16"/>授权文件夹…
              </button>
            </template>
          </RunInteraction>
        </section>
        <form v-show="!pendingApprovals.length" class="composer" @submit.prevent="send" @dragover.prevent @drop.prevent="attachDropped">
          <ComposerAttachments :items="attachments" :notice="attachmentNotice" :busy="attachmentBusy"
            @retry="emit('retryAttachment', $event)" @remove="emit('removeAttachment', $event)"/>
          <label class="sr-only" for="agent-message">会话消息输入</label>
          <textarea id="agent-message" ref="messageInput" v-model="draftValue" :placeholder="explicitQueue ? '可以先写草稿，不会自动排队…' : active ? (followupMode === 'steer' ? '补充当前任务的要求…' : '发送后续消息…') : '输入你的任务或问题…'" :title="explicitQueue ? '点击加入队列才会发送' : 'Enter 发送，Shift + Enter 换行'" rows="1" @paste="pasteImages" @keydown.enter="onEnter"></textarea>
          <div class="composer-bottom">
            <div ref="toolsPicker" class="agent-composer-tools" @focusout="onMenuFocusOut" @keydown.esc="dismissMenu">
              <input ref="fileInput" type="file" multiple :accept="ASSET_ACCEPT" hidden @change="fileSelected"/>
              <button type="button" class="axis-icon-button axis-composer-add" aria-label="添加附件或工具" title="添加附件或工具"
                aria-haspopup="menu" :aria-expanded="openMenu === 'tools'" :aria-controls="openMenu === 'tools' ? 'agent-tools-menu' : undefined"
                @click="toggleMenu('tools')" @keydown.down.prevent="showMenu('tools')" @keydown.up.prevent="showMenu('tools', true)">
                <LoaderCircle v-if="pickingFolder" :size="16" class="spinning"/><Plus v-else :size="20"/>
              </button>
              <button
                v-if="planningMode === 'required'"
                type="button"
                class="planning-mode-chip"
                aria-label="关闭计划模式"
                aria-pressed="true"
                title="关闭计划模式（仅影响新任务或排队任务）"
                @click="disablePlanningMode"
              ><Lightbulb :size="15" aria-hidden="true"/><span>计划</span><X :size="14" class="planning-mode-chip-close" aria-hidden="true"/></button>
              <div v-if="openMenu === 'tools'" id="agent-tools-menu" class="composer-menu tools-menu" role="menu" aria-label="附件与工具" @keydown="navigateMenu">
                <button type="button" class="composer-menu-item" role="menuitem" tabindex="-1" @click="useComposerTool(pickFile)"><Paperclip :size="17"/>添加文件</button>
                <button v-if="canPickFolder" type="button" class="composer-menu-item" role="menuitem" tabindex="-1" :disabled="pickingFolder" @click="useComposerTool(authorizeFolder)"><FolderOpen :size="17"/>授权文件夹…</button>
                <div class="menu-divider" role="separator"/>
                <button type="button" class="composer-menu-item" role="menuitem" tabindex="-1" @click="useComposerTool(composeCode)"><CodeXml :size="17"/>编写代码</button>
                <button type="button" class="composer-menu-item" role="menuitem" tabindex="-1" @click="useComposerTool(() => emit('knowledge'))"><Layers3 :size="17"/>检索知识</button>
                <button type="button" class="composer-menu-item planning-mode-option" role="menuitemcheckbox" tabindex="-1" :aria-checked="planningMode === 'required'" @click="useComposerTool(togglePlanningMode)">
                  <Lightbulb :size="17" aria-hidden="true"/><span>计划模式</span><Check v-if="planningMode === 'required'" :size="16" aria-hidden="true"/>
                </button>
              </div>
            </div>
            <div class="agent-composer-actions">
              <span v-if="count >= AGENT_MESSAGE_LIMIT * 0.9" class="agent-count" :class="{ 'danger-text': count > AGENT_MESSAGE_LIMIT }">{{ count.toLocaleString() }} / {{ AGENT_MESSAGE_LIMIT.toLocaleString() }}</span>
              <div v-if="active" ref="controlPicker" @focusout="onMenuFocusOut" @keydown.esc="dismissMenu">
                <button type="button" aria-label="任务操作" title="任务操作" class="axis-icon-button" aria-haspopup="menu" :aria-expanded="openMenu === 'control'" @click="toggleMenu('control')" @keydown.down.prevent="showMenu('control')"><Ellipsis :size="18"/></button>
                <div v-if="openMenu === 'control'" class="composer-menu control-menu" role="menu" @keydown="navigateMenu">
                  <button v-if="pauseAllowed" type="button" role="menuitem" tabindex="-1" class="composer-menu-item" :disabled="busyControl" @click="useComposerTool(() => emit('control','pause'))"><Pause :size="15"/>暂停任务</button>
                  <button v-if="runId" type="button" role="menuitem" tabindex="-1" class="composer-menu-item" @click="useComposerTool(() => emit('inspect',runId!))">查看运行详情</button>
                  <button v-if="runStatus === 'paused'" type="button" role="menuitem" tabindex="-1" class="composer-menu-item" :disabled="busyControl" @click="useComposerTool(() => emit('control','cancel'))"><Square :size="13"/>停止任务</button>
                </div>
              </div>
              <div ref="modelPicker" class="model-picker" @focusout="onMenuFocusOut" @keydown.esc="dismissMenu">
                <button
                  id="agent-model-trigger"
                  type="button"
                  class="model-trigger"
                  aria-haspopup="menu"
                  :aria-expanded="openMenu === 'model'"
                  :aria-controls="openMenu === 'model' ? 'agent-model-menu' : undefined"
                  :aria-disabled="modelDisabled"
                  :aria-label="changingModel ? `正在保存模型，当前模型：${modelLabel}` : `选择模型，当前：${modelLabel}`"
                  @click="toggleMenu('model')"
                  @keydown.down.prevent="showMenu('model')"
                  @keydown.up.prevent="showMenu('model', true)"
                >
                  <span>{{ modelLabel }}</span>
                  <LoaderCircle v-if="changingModel" :size="14" class="spinning" aria-hidden="true"/>
                  <ChevronDown v-else :size="14" aria-hidden="true"/>
                </button>
                <div v-if="openMenu === 'model'" class="composer-menu model-menu">
                  <p class="model-menu-title">选择模型</p>
                  <div id="agent-model-menu" class="model-options" role="menu" aria-label="可用模型" @keydown="navigateMenu">
                    <button
                      v-for="model in models"
                      :key="model.id"
                      type="button"
                      role="menuitemradio"
                      class="composer-menu-item model-option"
                      tabindex="-1"
                      :aria-checked="model.id === conversation.model_id"
                      :disabled="!model.available"
                      :title="model.unavailableReason"
                      @click="chooseModel(model.id)"
                    >
                      <span>{{ model.name }}{{ model.available ? '' : '（不可用）' }}</span>
                      <Check v-if="model.id === conversation.model_id" :size="16" aria-hidden="true"/>
                    </button>
                  </div>
                  <p v-if="activeModel?.harnessEnabled && activeModel.provider" class="model-disclosure">对话上下文和所选附件将发送给 {{ activeModel.provider }}。</p>
                </div>
              </div>
              <template v-if="active">
                <button v-if="runStatus === 'paused' && !explicitQueue" type="button" class="send-button" aria-label="继续任务" title="继续任务" :disabled="busyControl" @click="emit('control','resume')"><Play :size="15" fill="currentColor"/></button>
                <button v-else type="button" class="send-button" :aria-label="stopping ? statusLabel : '停止任务'" :title="stopping ? statusLabel : '停止当前任务，不撤销已完成的操作'" :disabled="busyControl" @click="emit('control','cancel')">
                  <LoaderCircle v-if="controlBusy" class="spinning" :size="15"/><Square v-else :size="13" fill="currentColor"/>
                </button>
                <button v-if="hasDraft && explicitQueue" type="button" class="text-button explicit-queue" :disabled="!canFollowup || controlBusy" @click="emit('followup', 'queue')">加入队列</button>
                <div v-else-if="hasDraft" ref="sendPicker" class="followup-actions" @focusout="onMenuFocusOut" @keydown.esc="dismissMenu">
                  <button type="submit" class="send-button" :disabled="!canFollowup || !!controlPending || controlBusy" :aria-label="followupMode === 'queue' ? '加入队列' : '引导当前任务'" :title="followupMode === 'queue' ? '加入队列' : '引导当前任务'"><ArrowUp :size="18"/></button>
                  <button type="button" class="axis-icon-button" aria-label="选择发送方式" aria-haspopup="menu" :aria-expanded="openMenu === 'send'" @click="toggleMenu('send')" @keydown.down.prevent="showMenu('send')"><ChevronDown :size="13"/></button>
                  <div v-if="openMenu === 'send'" class="composer-menu control-menu" role="menu" @keydown="navigateMenu">
                    <button v-for="kind in (['queue','steer'] as const)" :key="kind" type="button" role="menuitemradio" tabindex="-1" class="composer-menu-item" :aria-checked="followupMode === kind" @click="followupMode = kind; closeMenu(true)">{{ kind === 'queue' ? '加入队列' : '引导当前任务' }}<Check v-if="followupMode === kind" :size="15"/></button>
                  </div>
                </div>
              </template>
              <button v-else type="submit" class="send-button" :disabled="!canSend" :aria-label="submitting ? '正在发送' : '发送消息'"><LoaderCircle v-if="submitting" :size="16" class="spinning"/><ArrowUp v-else :size="19"/></button>
            </div>
          </div>
        </form>
      </div>
    </template>

    <div v-else class="axis-chat-empty">
      <AppIcon/>
      <h1>新聊天</h1>
      <p>{{ pendingSelection ? '继续加载列表可恢复先前选择的会话。' : '从左侧选择会话，或开始新的聊天。' }}</p>
      <button type="button" class="primary-button" :disabled="creating || loading || mutationBusy" @click="emit('create')"><LoaderCircle v-if="creating" class="spinning" :size="17"/><Plus v-else :size="17"/>{{ creating ? '正在创建…' : '新聊天' }}</button>
    </div>
  </main>
</template>

<style scoped>
.message-body { position: relative; }
.message-anchor { scroll-margin: 30px; }
.message-anchor.highlight { border-radius:14px; background: var(--axis-hover); }
.task-interactions { margin: -11px 0 15px; min-width: 0; }
.task-details summary { display: inline-flex; color:var(--axis-muted); cursor:pointer; }
.inline-problem { color:var(--axis-secondary); font-size:13px; padding:6px 0; }
.followup-actions { display:flex; align-items:center; gap:1px; }
.explicit-queue { white-space:nowrap; font-size:12px; }
.followup-actions .axis-icon-button { width:17px; }
.control-menu { right:0; width:174px; }
.task-plan { margin: 12px 0; overflow-wrap: anywhere; }
.task-plan summary { cursor: pointer; }
.task-plan, .task-details { color: var(--axis-secondary); font-size: 13px; }
.task-details li, .queue-item { display: flex; flex-wrap: wrap; align-items: center; justify-content: space-between; gap: 9px; }
.task-plan small, .task-context { color: var(--axis-muted); font-size: 12px; }
.task-plan ul, .task-details ul { list-style: none; padding: 0 0 0 18px; margin: 8px 0; }
.task-plan li { display: flex; align-items: flex-start; gap: 10px; padding: 5px 0; }
.task-plan li > div { min-width: 0; white-space: pre-wrap; }
.task-plan small { display: block; margin-top: 2px; }
.plan-circle { width: 15px; height: 15px; border: 1px solid var(--axis-muted); border-radius: 50%; margin-top: 3px; flex: none; }
.plan-complete { color: var(--axis-success); margin-top: 3px; flex: none; }
.task-details { margin: 4px 0; overflow-wrap: anywhere; }
.task-details li { margin-bottom: 6px; }
.queue-preview { color: var(--axis-secondary); font-size: 13px; padding: 4px 0 8px; }
.queue-preview summary { cursor: pointer; }
.pending-tabs { display: flex; flex: none; gap: 6px; margin-bottom: 6px; overflow-x: auto; }
.pending-tabs button { flex: none; }
.pending-tabs button[aria-pressed="true"] { background: var(--axis-raised); color: var(--axis-text); }
.followup-mode:hover { background-color: var(--axis-active); }
.composer-bottom { position: relative; }
.composer-bottom > .agent-composer-tools { flex: none; }
.model-picker { min-width: 0; }
.model-trigger {
  display: flex; align-items: center; gap: 4px; min-height: 30px; max-width: min(220px, 100%); padding: 4px 8px;
  border-radius: 9px; color: var(--axis-secondary); font-size: 13px;
}
.model-trigger:not([aria-disabled='true']):hover, .model-trigger[aria-expanded='true'] { background: var(--axis-active); color: var(--axis-text); }
.model-trigger[aria-disabled='true'] { cursor: default; }
.model-trigger span { min-width: 0; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
.model-trigger svg, .composer-menu-item svg { flex: none; }
.composer-menu {
  position: absolute; z-index: 10; bottom: calc(100% + 7px); padding: 5px;
  max-height: min(60dvh, 400px); overflow: auto; overscroll-behavior: contain; max-width: 100%;
}
.tools-menu { left: 0; width: 196px; }
.menu-divider { margin: 4px 8px; border-top: 1px solid var(--axis-line); }
.model-menu { right: 32px; width: min(260px, 100% - 32px); }
.model-menu-title { padding: 6px 10px; color: var(--axis-muted); font-size: 12px; }
.model-options { max-height: min(200px, 32dvh); overflow: auto; }
.model-disclosure { border-top: 1px solid var(--axis-line); padding: 9px 5px 5px; margin: 5px 5px 0; color: var(--axis-muted); font-size: 12px; overflow-wrap: anywhere; }
.composer-menu-item { display: flex; align-items: center; gap: 10px; width: 100%; min-height: 34px; padding: 6px 10px; border-radius: 9px; color: var(--axis-text); font-size: 13.5px; text-align: left; }
.composer-menu-item:is(:hover, :focus-visible):not(:disabled) { background: var(--axis-active); }
.composer-menu-item svg { color: var(--axis-secondary); }
.model-option { justify-content: space-between; }
.model-option span { overflow-wrap: anywhere; }
.planning-mode-option svg:last-child { margin-left: auto; }
.planning-mode-chip { display: inline-flex; align-items: center; gap: 5px; height: 27px; padding: 4px 7px; border-radius: 8px; color: var(--axis-secondary); background: var(--axis-active); font-size: 12px; }
.planning-mode-chip:hover, .planning-mode-chip:focus-visible { color: var(--axis-text); }
.planning-mode-chip-close { opacity: .65; }
.planning-mode-chip:is(:hover, :focus-visible) .planning-mode-chip-close { opacity: 1; }
.agent-composer-actions > .send-button { flex: none; }
@container (max-width: 510px) {
  .agent-composer-actions > .agent-count { position: absolute; right: 0; bottom: 100%; font-size: 10px; }
  .composer:has(.agent-count) textarea { margin-bottom: 16px; }
  .planning-mode-chip span { display: none; }
  .model-trigger { padding-inline: 5px; }
}
</style>
