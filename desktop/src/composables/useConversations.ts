import { computed, onScopeDispose, reactive, ref } from 'vue'
import { api, errorMessage, isAborted } from '../lib/api'
import type { ActivityCursor, Conversation } from '../lib/types'
import { CONVERSATION_PAGE_SIZE, CONVERSATION_TITLE_LIMIT } from '../lib/types'

export function useConversations(userId: string) {
  const items = ref<Conversation[]>([])
  const selectedId = ref<number | null>(null)
  const loading = ref(false)
  const error = ref('')
  const hasMore = ref(true)
  const busy = ref<'create' | 'rename' | 'delete' | 'model' | null>(null)
  const mutationError = ref('')
  const modelChangingId = ref<number | null>(null)
  const modelErrors = reactive(new Map<number, string>())
  const namingEnabled = ref(false)
  const lifetime = new AbortController()
  let cursor: ActivityCursor | null = null
  const selected = computed(() => items.value.find(item => item.id === selectedId.value) || null)
  const selectionKey = `xuyan.selected-conversation.${userId}`
  let disposed = false
  let listVersion = 0
  let listController: AbortController | null = null
  let needsRefresh = false
  const restoreId = ref<number | null>(null)
  try { const n = Number(sessionStorage.getItem(selectionKey)); if (Number.isSafeInteger(n) && n > 0) restoreId.value = n } catch { /* 允许禁用存储。 */ }

  function remember(id: number | null) {
    try { if (id) sessionStorage.setItem(selectionKey, String(id)); else sessionStorage.removeItem(selectionKey) } catch { /* 仅保存选择，不保存消息或资料。 */ }
  }
  function select(id: number) {
    if (!items.value.some(item => item.id === id)) return
    restoreId.value = null
    selectedId.value = id
    remember(id)
  }
  function reconcileSelection() {
    if (restoreId.value && items.value.some(item => item.id === restoreId.value)) { selectedId.value = restoreId.value; restoreId.value = null; remember(selectedId.value) }
    if (restoreId.value && !hasMore.value) restoreId.value = null
    if (!restoreId.value && !items.value.some(item => item.id === selectedId.value)) { selectedId.value = items.value[0]?.id ?? null; remember(selectedId.value) }
  }

  async function fetchPage(reset: boolean) {
    if (disposed || (!reset && (loading.value || !hasMore.value))) return
    listController?.abort()
    const version = ++listVersion
    const controller = new AbortController()
    listController = controller
    loading.value = true
    error.value = ''
    try {
      const page = await api.library({after: reset ? null : cursor, limit: CONVERSATION_PAGE_SIZE}, controller.signal)
      const selectedBefore = selectedId.value ?? restoreId.value
      const extra = reset && selectedBefore && !page.items.some(c => c.id === selectedBefore)
        ? (await api.library({only_id:selectedBefore}, controller.signal)).items : []
      if (disposed || version !== listVersion) return
      const rows = [...page.items, ...extra]
      if (rows.some(item => item.user_id_str !== userId)) throw new Error('会话归属不匹配，已停止展示。')
      const pinned = selected.value && !rows.some(c => c.id === selectedId.value) && selectedId.value !== selectedBefore ? [selected.value] : []
      const merged = reset ? [...rows, ...pinned] : [...items.value, ...rows]
      items.value = Array.from(new Map(merged.map(row => [row.id, row])).values())
      cursor = page.next
      namingEnabled.value = page.naming_enabled
      hasMore.value = !!cursor
      needsRefresh = false
      if (restoreId.value && !rows.some(c => c.id === restoreId.value)) restoreId.value = null
      reconcileSelection()
    } catch (cause) { if (!disposed && version === listVersion && !isAborted(cause)) error.value = errorMessage(cause) }
    finally { if (!disposed && version === listVersion) loading.value = false }
  }
  async function refresh() { if (!busy.value) { mutationError.value = ''; await fetchPage(true) } }
  async function loadMore() { if (!busy.value) await fetchPage(needsRefresh) }
  async function initialize() { await fetchPage(true) }
  const pendingSelection = computed(() => !!restoreId.value && !selected.value)
  function include(item: Conversation) {
    if (item.user_id_str !== userId || disposed) return
    if (!items.value.some(row => row.id === item.id)) items.value.push(item)
    select(item.id)
  }
  async function nameChat(item: Conversation, confirmed: boolean) {
    if (!item.task_id || item.user_id_str !== userId || disposed) throw new Error('找不到命名所需的用户任务。')
    const result = await api.nameChat(item, confirmed, lifetime.signal)
    const current = items.value.find(row => row.id === item.id)
    if (current && !disposed && result.id === item.id && current.title_source !== 'manual') Object.assign(current, result)
    return result.title
  }
  const updating = new Set<number>()
  async function updateActivity(id: number) {
    if (updating.has(id)) return
    updating.add(id)
    try {
      const page = await api.library({only_id:id}, lifetime.signal)
      const row = page.items[0]
      const current = items.value.find(item => item.id === id)
      if (!row || !current || row.user_id_str !== userId || disposed || current.title_source === 'manual') return
      Object.assign(current,row)
      if (page.naming_enabled && row.title_source === 'new' && row.title_status === 'idle' && row.task_id) {
        current.title_status = 'running'
        try { await nameChat(row,false) }
        catch { if (current.title_status === 'running') current.title_status = 'failed' }
      }
    } finally { updating.delete(id) }
  }

  function validTitle(value: string) {
    const title = value.trim()
    if (!title) throw new Error('会话标题不能为空。')
    if (Array.from(title).length > CONVERSATION_TITLE_LIMIT) throw new Error('会话标题最多 200 个字符。')
    return title
  }
  function activity(id: number, text: string, done: boolean) {
    const item = items.value.find(item => item.id === id)
    if (!item) return
    const preview = text.trim().replace(/\s+/g, ' ')
    if (item.title_source !== 'manual' && ['新聊天', '新的 AI 会话'].includes(item.title) && preview && !/^(好的?|我授权了|嗯|继续|谢谢)[。！!]*$/.test(preview)) {
      item.title = Array.from(preview).slice(0, 30).join('')
    }
    items.value = [item, ...items.value.filter(row => row.id !== id)]
    if (!done || !item.last_activity_at) void updateActivity(id).catch(() => {})
  }
  async function create(projectId?: string) {
    if (busy.value || loading.value || disposed) return null
    busy.value = 'create'; mutationError.value = ''
    try {
      const item = await api.create('新聊天', projectId)
      if (disposed) return null
      if (item.user_id_str !== userId) throw new Error('服务返回的会话归属不正确。')
      items.value = [{...item, title_source: 'new', title_status: 'idle'}, ...items.value.filter(c => c.id !== item.id)]
      select(item.id)
      return item
    } catch (cause) { if (!disposed && !isAborted(cause)) mutationError.value = errorMessage(cause); return null }
    finally { if (!disposed) busy.value = null }
  }
  async function rename(id: number, value: string) {
    if (busy.value || loading.value || disposed) return false
    busy.value = 'rename'; mutationError.value = ''
    try {
      const item = await api.rename(id, validTitle(value))
      if (disposed) return false
      if (item.id !== id || item.user_id_str !== userId) throw new Error('服务返回的会话归属不正确。')
      items.value = items.value.map(c => c.id === id ? {...c,title:item.title,title_source:'manual',title_status:'ready'} : c)
      return true
    } catch (cause) { if (!disposed && !isAborted(cause)) mutationError.value = errorMessage(cause); return false }
    finally { if (!disposed) busy.value = null }
  }
  async function changeModel(id: number, modelId: string) {
    const current = items.value.find(item => item.id === id)
    if (!current || current.model_id === modelId || busy.value || loading.value || disposed) return false
    busy.value = 'model'
    modelChangingId.value = id
    modelErrors.delete(id)
    try {
      const updated = await api.changeModel(id, modelId)
      if (disposed) return false
      if (updated.id !== id || updated.user_id_str !== userId || updated.model_id !== modelId) {
        throw new Error('服务返回的会话或模型标识不匹配。')
      }
      // 响应归入发起请求的会话；切换模型不重建会话，也不清除临时消息。
      items.value = items.value.map(item => item.id === id ? {...item, model_id: updated.model_id} : item)
      return true
    } catch (cause) {
      if (!disposed && !isAborted(cause)) modelErrors.set(id, errorMessage(cause))
      return false
    } finally {
      if (!disposed) { busy.value = null; modelChangingId.value = null }
    }
  }
  async function remove(id: number) {
    if (busy.value || loading.value || disposed) return false
    busy.value = 'delete'; mutationError.value = ''
    try {
      await api.remove(id)
      if (disposed) return false
      items.value = items.value.filter(c => c.id !== id)
      modelErrors.delete(id)
      if (restoreId.value === id) restoreId.value = null
      if (selectedId.value === id) { selectedId.value = items.value[0]?.id ?? null; remember(selectedId.value) }
      needsRefresh = true
      await fetchPage(true)
      return true
    } catch (cause) { if (!disposed && !isAborted(cause)) mutationError.value = errorMessage(cause); return false }
    finally { if (!disposed) busy.value = null }
  }
  function forgetSelection() { remember(null) }
  onScopeDispose(() => { lifetime.abort(); disposed = true; listVersion++; listController?.abort() })
  return { activity, include, nameChat, namingEnabled, items, selected, selectedId, loading, error, hasMore, busy, mutationError, pendingSelection, modelChangingId, modelErrors, changeModel, select, initialize, refresh, loadMore, create, rename, remove, forgetSelection }
}
