<script setup lang="ts">
import { computed, nextTick, onBeforeUnmount, onMounted, ref, watch } from 'vue'
import { AlertCircle, CheckCircle2, Folder, Search, LoaderCircle, MessageSquare, Users, X } from 'lucide-vue-next'
import { attachmentBlockReason } from '../lib/modelAttachments'
import { api, errorMessage, isAborted } from '../lib/api'
import type { Conversation, ConversationProject, ModelOption, PublicMessageBlock, User } from '../lib/types'
import { useConversations } from '../composables/useConversations'
import { useAgentChat } from '../composables/useAgentChat'
import { useAttachments } from '../composables/useAttachments'
import NavigationRail from './NavigationRail.vue'
import AppDialog from './AppDialog.vue'
import ConversationSidebar from './ConversationSidebar.vue'
import ProjectSettings from './ProjectSettings.vue'
import ConversationPanel from './ConversationPanel.vue'
import RunInspectionPanel from './RunInspectionPanel.vue'
import UserProfile from './UserProfile.vue'
import ChatLibrary from './ChatLibrary.vue'
import KnowledgeBaseWorkspace from './rag/KnowledgeBaseWorkspace.vue'
import ArtifactPanel from './ArtifactPanel.vue'

const artifactPanel = ref<{ assetId?: string }>()
const props = defineProps<{ user: User }>()
const emit = defineEmits<{ logout: []; profile: [user: User] }>()
const store = useConversations(props.user.user_id_str)
const { items, selected, selectedId, loading, error, hasMore, busy, mutationError, pendingSelection, modelChangingId, modelErrors } = store
const chat = useAgentChat(props.user.user_id_str, (id, text, done) => store.activity(id, text, done))
const attachments = useAttachments()
const attachmentDraft = computed(() => selected.value ? attachments.get(selected.value.id) : undefined)
const { generatingIds } = chat
const models = ref<ModelOption[]>([])
const thread = computed(() => selectedId.value === null ? undefined : chat.getThread(selectedId.value))
watch(selectedId, async (id, previous) => {
  if (previous != null) chat.disconnect(previous)
  if (id !== null) { await chat.load(id); if (selectedId.value === id && models.value.length) if (models.value.some(model => model.harnessEnabled)) void chat.recover(id) }
}, { immediate: true })
const modelsLoading = ref(false)
const modelsError = ref('')
let modelsRequest: AbortController | undefined
async function loadModels() {
  if (modelsLoading.value) return
  modelsLoading.value = true
  modelsError.value = ''
  const controller = new AbortController()
  modelsRequest = controller
  try {
    const options = await api.models(controller.signal)
    if (active && modelsRequest === controller) {
      models.value = options
      if (selectedId.value !== null && options.some(model => model.harnessEnabled)) void chat.recover(selectedId.value)
    }
  } catch (cause) {
    if (active && modelsRequest === controller && !isAborted(cause)) modelsError.value = errorMessage(cause)
  } finally {
    if (active && modelsRequest === controller) modelsLoading.value = false
  }
}
async function setModel(modelId: string) {
  const item = selected.value
  if (!item || generatingIds.value.has(item.id) || modelsLoading.value || modelsError.value || !models.value.some(model => model.id === modelId && model.available)) return
  await store.changeModel(item.id, modelId)
}
function updateDraft(value: string) {
  const id = selected.value?.id
  if (id !== undefined) chat.setDraft(id, value)
}
async function sendMessage(kind?: "queue" | "steer") {
  const item = selected.value
  if (!item || busy.value || modelsLoading.value || modelsError.value || !models.value.some(model => model.id === item.model_id)) return
  const media: PublicMessageBlock[] = []
  const model = models.value.find(option => option.id === item.model_id)
  const files = attachments.get(item.id)?.items ?? []
  if (!model?.available || !model.harnessEnabled || attachmentBlockReason(model, files)) return
  for (const file of files) {
    if (file.status !== 'ready' || !file.assetId || !model?.media.includes(file.kind)) return
    media.push({ type: file.kind, asset_id: file.assetId })
  }
  const sentIds = files.map(file => file.id)
  const releaseSent = () => sentIds.forEach(id => attachments.remove(item.id, id))
  if (kind) await chat.followup(item.id, item.model_id, media, kind, releaseSent)
  else await chat.send(item.id, item.model_id, media, releaseSent)
}
function regenerate(text: string) {
  const item = selected.value
  if (!item || thread.value?.sending || thread.value?.draft || attachmentDraft.value?.items.length || busy.value) return
  chat.setDraft(item.id, text)
  void chat.send(item.id, item.model_id, [], () => {}, true)
}
const view = ref<'conversation' | 'profile' | 'knowledge'>('conversation')
const showChatStart = computed(() => view.value === 'conversation' && !!selected.value &&
  thread.value?.loaded === true && !thread.value.messages.length && !thread.value.submitting && thread.value.runId == null && !thread.value.error)
const inspectedRun = ref<{ conversationId: number; runId: number }>()
const sidebarCollapsed = ref(false)
const narrowWindow = window.matchMedia('(max-width: 990px)')
const narrow = ref(narrowWindow.matches)
function onWindowChange() { narrow.value = narrowWindow.matches }
const compactDetail = computed(() => narrow.value && view.value === 'conversation' &&
  (!!artifactPanel.value || inspectedRun.value?.conversationId === selectedId.value))
const sidebarHidden = computed(() => sidebarCollapsed.value || compactDetail.value)
const recentExpanded = ref(true)
let removeActionListener: (() => void) | undefined
let layoutChanged = false
function toggleSidebar() {
  const hide = !sidebarHidden.value
  if (compactDetail.value) {
    artifactPanel.value = undefined
    inspectedRun.value = undefined
    if (!sidebarCollapsed.value) return
  }
  layoutChanged = true
  sidebarCollapsed.value = hide
  void window.axis?.preferences.setSidebar(sidebarCollapsed.value).catch(() => {})
}
function toggleRecent() {
  layoutChanged = true
  recentExpanded.value = !recentExpanded.value
  void window.axis?.preferences.setRecent(recentExpanded.value).catch(() => {})
}
const profileLoading = ref(false)
const profileError = ref('')
let active = true
let profileRequest = 0
const toast = ref('')
const toastError = ref(false)
let toastTimer: ReturnType<typeof setTimeout> | undefined
function notify(value: string, error = false) {
  toast.value = value
  toastError.value = error
  clearTimeout(toastTimer)
  toastTimer = setTimeout(() => toast.value = '', error ? 5000 : 3000)
}
const avatar = computed(() => props.user.username.charAt(0).toUpperCase())
const library = ref<'search'|'titles'>()
const settingsStart = ref<'account'|'appearance'>('account')
const dialog = ref<'rename' | 'delete' | 'help' | null>(null)
const projects = ref<ConversationProject[]>([])
const currentProject = computed(() => projects.value.find(project => project.id === selected.value?.project_id))
const projectError = ref('')
const projectSettingsOpen = ref(false)
const editingProject = ref<ConversationProject | null>(null)
async function loadProjects() {
  projectError.value = ''
  try { const list = await api.projects(); if (active) projects.value = list }
  catch (cause) { if (active && !isAborted(cause)) projectError.value = errorMessage(cause) }
}
function editProject(project: ConversationProject | null) {
  editingProject.value = project
  projectSettingsOpen.value = true
}
function saveProject(project: ConversationProject) {
  projects.value = [...projects.value.filter(item => item.id !== project.id), project].sort((a, b) => a.name.localeCompare(b.name))
  projectSettingsOpen.value = false
}
function removeProject(id: string) {
  projects.value = projects.value.filter(item => item.id !== id)
  projectSettingsOpen.value = false
}
const modalOpen = computed(() => projectSettingsOpen.value || dialog.value !== null || !!library.value)
const target = ref<Conversation | null>(null)
const title = ref('')
const dialogError = ref('')
function go(value: typeof view.value) {
  artifactPanel.value = undefined
  view.value = value
  if (value === 'profile') { settingsStart.value = 'account'; void refreshProfile() }
}
function toggleArtifacts() {
  const show = !artifactPanel.value || view.value !== 'conversation'
  view.value = 'conversation'
  artifactPanel.value = show ? {} : undefined
}
function select(id: number) { store.select(id); go('conversation') }
async function create(projectId?: string) {
  const empty = items.value.find(item => (item.project_id ?? undefined) === projectId &&
    ['new','legacy'].includes(item.title_source ?? '') && !item.last_activity_at && !item.task_id &&
    !chat.getThread(item.id)?.messages.length && !chat.getThread(item.id)?.draft && !chat.getThread(item.id)?.sending &&
    !attachments.get(item.id)?.items.length)
  if (empty) select(empty.id)
  else {
    const item = await store.create(projectId)
    if (!active || !item) return
    go('conversation')
  }
  await nextTick()
  document.querySelector<HTMLTextAreaElement>('#agent-message')?.focus()
}
function keyboard(event: KeyboardEvent) {
  if ((!event.metaKey && !event.ctrlKey) || event.key.toLowerCase() !== 'k' || event.isComposing) return
  if (modalOpen.value || document.querySelector('[role="dialog"]')) return
  event.preventDefault()
  library.value = 'search'
}
async function openHit(item: Conversation) {
  library.value = undefined
  store.include(item)
  go('conversation')
  if (!item.match_id) return
  await nextTick()
  const current = () => active && selectedId.value === item.id && view.value === 'conversation'
  if (!current()) return
  await chat.load(item.id)
  let last: number | undefined
  while (current() && thread.value?.cursor && thread.value.cursor !== last && !thread.value.messages.some(row => row.id === item.match_id)) {
    last = thread.value.cursor
    await chat.load(item.id, true)
  }
  await nextTick()
  if (!current()) return
  const target = document.querySelector<HTMLElement>(`[data-message-id="${item.match_id}"]`)
  if (!target) { notify('未能定位这条消息，请刷新聊天后重试。', true); return }
  target.scrollIntoView({block:'center'})
  target.classList.add('highlight')
  setTimeout(() => target.classList.remove('highlight'), 2200)
}
function openProject(id: string) {
  library.value = undefined
  const project = projects.value.find(p => p.id === id)
  if (project) editProject(project)
}
function openDialog(kind: 'rename' | 'delete', item: Conversation) {
  if (busy.value || loading.value || (kind === 'delete' && generatingIds.value.has(item.id))) return
  target.value = { ...item }; title.value = item.title; dialogError.value = ''; mutationError.value = ''; dialog.value = kind
}
function closeDialog() { if (!busy.value) { dialog.value = null; target.value = null; dialogError.value = '' } }
async function submitRename() {
  if (!target.value || busy.value) return
  dialogError.value = ''
  if (await store.rename(target.value.id, title.value)) { if (active) { closeDialog(); notify('会话标题已更新') } }
  else if (active) dialogError.value = mutationError.value
}
async function submitDelete() {
  const id = target.value?.id
  if (id === undefined || busy.value || generatingIds.value.has(id)) return
  dialogError.value = ''
  if (await store.remove(id)) {
    if (active) { chat.forget(id); attachments.forget(id); closeDialog(); notify('会话已删除') }
  }
  else if (active) dialogError.value = mutationError.value
}
async function refreshProfile() {
  if (profileLoading.value) return
  const version = ++profileRequest
  profileLoading.value = true; profileError.value = ''
  try { const user = await api.me(); if (active && version === profileRequest) { if (user.user_id_str !== props.user.user_id_str) throw new Error('账号状态已变化，请重新登录。'); emit('profile', user) } }
  catch (cause) { if (active && version === profileRequest && !isAborted(cause)) profileError.value = errorMessage(cause) }
  finally { if (active && version === profileRequest) profileLoading.value = false }
}
function logout() { store.forgetSelection(); emit('logout') }
onMounted(() => {
  document.addEventListener('keydown', keyboard)
  narrowWindow.addEventListener('change', onWindowChange)
  void store.initialize()
  void loadProjects()
  void loadModels()
  removeActionListener = window.axis?.onAction(action => {
    if (modalOpen.value) return
    if (action === 'toggle-sidebar') toggleSidebar()
    if (action === 'new-conversation') void create()
  })
  void window.axis?.preferences.read().then(preferences => {
    if (!active || layoutChanged) return
    sidebarCollapsed.value = preferences.sidebarCollapsed
    recentExpanded.value = preferences.recentExpanded
  }).catch(() => {})
})
onBeforeUnmount(() => {
  active = false
  document.removeEventListener('keydown', keyboard)
  narrowWindow.removeEventListener('change', onWindowChange)
  modelsRequest?.abort()
  profileRequest++
  clearTimeout(toastTimer)
  removeActionListener?.()
})
</script>

<template>
  <div class="axis-shell" :inert="modalOpen">
    <NavigationRail :view="view" :avatar="avatar" :username="user.username" :collapsed="sidebarHidden" :artifacts="!!artifactPanel && view === 'conversation'"
      @go="go" @artifacts="toggleArtifacts" @settings="go('profile'); settingsStart = 'appearance'" @expand="toggleSidebar"/>
    <ConversationSidebar v-if="!sidebarHidden && view !== 'profile'" @search="library = 'search'" @titles="library = 'titles'" :items="items" :projects="projects" :project-error="projectError" :selected-id="view === 'conversation' ? selectedId : null" :loading="loading" :error="error"
      :has-more="hasMore" :busy="!!busy" :creating="busy === 'create'" :recent-expanded="recentExpanded" :generating-ids="generatingIds"
      @select="select" @rename="openDialog('rename', $event)" @remove="openDialog('delete', $event)" @more="store.loadMore"
      @refresh="store.refresh" @create="create" @edit-project="editProject" @reload-projects="loadProjects" @collapse="toggleSidebar" @toggle-recent="toggleRecent"/>
    <div class="workspace">
      <header v-if="view === 'conversation'" class="axis-chat-header">
        <div class="axis-chat-title">
          <template v-if="currentProject">
            <Folder :size="16"/><span :title="currentProject.name">{{ currentProject.name }}</span><span aria-hidden="true">/</span>
          </template>
          <strong :title="selected?.title">{{ selected?.title || '新聊天' }}</strong>
        </div>
        <button v-if="sidebarHidden" type="button" class="axis-icon-button" aria-label="搜索聊天" title="搜索聊天" @click="library = 'search'"><Search :size="17"/></button>
      </header>
      <div v-if="mutationError && !dialog" class="error-box workspace-error" role="alert"><AlertCircle :size="17"/><span>{{ mutationError }}</span><button class="icon-button" aria-label="关闭错误提示" @click="mutationError = ''"><X :size="15"/></button></div>
      <ConversationPanel v-if="view === 'conversation'" :conversation="selected" :axis-start="showChatStart" @knowledge="go('knowledge')" @notify="notify" @regenerate="regenerate"
        :submitting="!!thread?.submitting" :activity-run-id="thread?.eventRunId" :control-pending="thread?.controlRequest?.kind"
        @inspect="selected && (inspectedRun = { conversationId: selected.id, runId: $event }, artifactPanel = undefined)"
        :creating="busy === 'create'" :loading="loading" :pending-selection="pendingSelection" :mutation-busy="!!busy"
        :models="models" :models-loading="modelsLoading" :models-error="modelsError"
        :model-error="selectedId === null ? '' : (modelErrors.get(selectedId) || '')"
        :changing-model="modelChangingId !== null && modelChangingId === selectedId"
        :messages="thread?.recoveredReply ? [...thread.messages, thread.recoveredReply] : thread?.preview ? [...thread.messages, thread.preview] : (thread?.messages ?? [])" :draft="thread?.draft ?? ''" :sending="thread?.sending ?? false"
        :tool-progress="thread?.toolProgress ?? []" :chat-error="thread?.error || thread?.historyError || ''" :connection-notice="thread?.connectionNotice ?? ''" :planning-mode="thread?.planningMode ?? 'auto'" @planning-mode="selected && chat.setPlanningMode(selected.id, $event)" :context-notice="thread?.contextNotice ?? ''"
        :run-id="thread?.runId" :run-status="thread?.runStatus" :run-error-code="thread?.runErrorCode" :cancellation-pending="thread?.cancellationPending" :inspection="thread?.inspection" :control-notice="thread?.controlNotice" :control-busy="thread?.controlBusy" :queue="thread?.queue" :followup-busy="thread?.followupBusy" @followup="sendMessage" @cancel-queue="selected && chat.cancelQueue(selected.id, $event)" @control="selected && chat.control(selected.id, $event)"
        :older-available="thread?.cursor != null" :history-loading="thread?.loading ?? false"
        @load-older="selected && chat.load(selected.id, true)"
        @recover="selected && chat.recover(selected.id)"
        :check-busy="thread?.checkBusy" :check-notice="thread?.checkNotice" :desktop-check="thread?.desktopCheck"
        @reconcile="selected && chat.reconcile(selected.id)"
        :attachments="attachmentDraft?.items ?? []" :attachment-notice="attachmentDraft?.notice ?? ''" :attachment-busy="attachmentDraft?.active ?? false"
        @attach="selected && attachments.add(selected.id, $event)"
        @retry-attachment="selected && attachments.retry(selected.id, $event)"
        @remove-attachment="selected && attachments.remove(selected.id, $event)"
        @create="create" @retry-models="loadModels" @model="setModel" @draft="updateDraft" @send="sendMessage()"/>
      <KnowledgeBaseWorkspace v-else-if="view === 'knowledge'"/>
      <UserProfile v-else :key="settingsStart" :start="settingsStart" :models="models" :user="user" :loading="profileLoading" :error="profileError"
        @refresh="refreshProfile" @logout="logout" @help="dialog = 'help'" @titles="library = 'titles'" @back="go('conversation')"/>
    </div>
    <ArtifactPanel v-if="view === 'conversation' && artifactPanel"
      :key="artifactPanel.assetId ?? 'library'" :initial-asset-id="artifactPanel.assetId"
      @close="artifactPanel = undefined"/>
    <RunInspectionPanel v-else-if="view === 'conversation' && selected && inspectedRun?.conversationId === selected.id"
      :key="`${selected.id}:${inspectedRun.runId}`" :conversation-id="selected.id" :run-id="inspectedRun.runId"
      :live="thread?.inspection" @artifact="artifactPanel = { assetId: $event }" @history-expired="chat.expireHistory(selected.id, $event)" @close="inspectedRun = undefined"/>
  </div>
  <ProjectSettings v-if="projectSettingsOpen" :project="editingProject" @close="projectSettingsOpen = false" @saved="saveProject" @removed="removeProject"/>
  <ChatLibrary v-if="library" :mode="library" :user-id="user.user_id_str" :models="models" :projects="projects" :name-chat="store.nameChat"
    @close="library = undefined" @select="openHit" @project="openProject"/>
  <AppDialog v-if="dialog" class="axis-workspace-dialog" :title="dialog === 'rename' ? '给会话一个新标题' : dialog === 'delete' ? '确认删除这个会话？' : '当前工作空间能做什么'" :busy="!!busy" @close="closeDialog">
    <template v-if="dialog === 'rename' && target"><p>会话 #{{ target.id }}</p><form @submit.prevent="submitRename"><label for="edit-title">会话标题</label><input id="edit-title" v-model="title" maxlength="200" required :disabled="!!busy"/><small class="field-hint">{{ Array.from(title).length }} / 200</small><div v-if="dialogError" class="error-box" role="alert"><AlertCircle :size="17"/><span>{{ dialogError }}</span></div><button class="primary-button full-width" :disabled="!!busy || !title.trim()"><LoaderCircle v-if="busy" class="spinning" :size="16"/>{{ busy ? '保存中…' : '保存标题' }}</button></form></template>
    <template v-else-if="dialog === 'delete' && target"><p>即将删除「{{ target.title }}」。</p><div class="info-box warning"><AlertCircle :size="18"/><span>后端会同时删除该会话关联的全部聊天记录，此操作无法撤销。</span></div><div v-if="dialogError" class="error-box" role="alert"><AlertCircle :size="17"/><span>{{ dialogError }}</span></div><div class="dialog-actions"><button class="secondary-button" :disabled="!!busy" @click="closeDialog">取消</button><button class="primary-button danger-button" :disabled="!!busy" @click="submitDelete"><LoaderCircle v-if="busy" class="spinning" :size="16"/>{{ busy ? '删除中…' : '确认删除' }}</button></div></template>
    <template v-else><p>在当前会话里选择模型并与 Agent 对话。</p><div class="help-item"><Users :size="20"/><div><strong>已接通：用户与会话管理</strong><p>注册、登录、个人信息，以及当前用户会话的分页、新建、重命名与删除。</p></div></div><div class="help-item"><MessageSquare :size="20"/><div><strong>聊天记录与上下文</strong><p>生成过程中实时显示回复。刷新可回看已提交的消息，服务重启后可继续对话。离开会话会关闭当前生成连接，返回后可查询正式结果。</p></div></div><button class="primary-button full-width" @click="closeDialog">知道了</button></template>
  </AppDialog>
  <div v-if="toast" class="axis-toast" :role="toastError ? 'alert' : 'status'"><AlertCircle v-if="toastError" :size="16"/><CheckCircle2 v-else :size="16"/>{{ toast }}</div>
</template>
