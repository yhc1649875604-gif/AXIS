<script setup lang="ts">
import { computed, onBeforeUnmount, ref, watch } from 'vue'
import { Database, LoaderCircle, Plus } from 'lucide-vue-next'
import { errorMessage, isAborted } from '../../lib/api'
import { knowledgeBasePageSize, ragApi } from '../../lib/ragApi'
import { type KnowledgeBase, type LibraryStatus } from '../../lib/ragKnowledgeBases'
import AppDialog from '../AppDialog.vue'

const filter = ref<LibraryStatus | 'all'>('all')
const items = ref<KnowledgeBase[]>([])
const selected = ref<KnowledgeBase>()
const query = ref('')
const page = ref(0)
const more = ref(false)
const loading = ref(false)
const error = ref('')
const detailError = ref('')
const actionError = ref('')
const notice = ref('')
const busy = ref(false)
const shown = computed(() => items.value.filter(kb => kb.name.toLowerCase().includes(query.value.trim().toLowerCase())))
let listRequest: AbortController | undefined
let detailRequest: AbortController | undefined
let mounted = true

async function fetchList(reset = false) {
  if (reset) {
    listRequest?.abort()
    page.value = 0
    more.value = false
    items.value = []
  } else if (loading.value || !more.value) return
  const request = new AbortController()
  listRequest = request
  const next = page.value + 1
  loading.value = true
  error.value = ''
  try {
    const rows = await ragApi.libraries(filter.value, next, request.signal)
    if (listRequest !== request) return
    const byId = new Map(items.value.map(item => [item.id, item]))
    for (const row of rows) byId.set(row.id, row)
    items.value = [...byId.values()]
    page.value = next
    more.value = rows.length === knowledgeBasePageSize
  } catch (cause) {
    if (listRequest === request && !isAborted(cause)) error.value = errorMessage(cause)
  } finally {
    if (listRequest === request) { loading.value = false; listRequest = undefined }
  }
}
watch(filter, () => { detailRequest?.abort(); selected.value = undefined; detailError.value = ''; void fetchList(true) }, { immediate: true })
onBeforeUnmount(() => { mounted = false; listRequest?.abort(); detailRequest?.abort() })

async function open(kb: KnowledgeBase) {
  detailRequest?.abort()
  const request = new AbortController()
  detailRequest = request
  selected.value = undefined
  detailError.value = ''
  try {
    const result = await ragApi.library(kb.id, request.signal)
    if (detailRequest === request) selected.value = result
  } catch (cause) {
    if (detailRequest === request && !isAborted(cause)) detailError.value = errorMessage(cause)
  }
}

const dialog = ref<'new' | 'edit' | 'delete' | 'disable' | 'restore'>()
const formName = ref('')
const formDescription = ref('')
const titles = { new: '创建知识库', edit: '编辑知识库', delete: '删除知识库', disable: '停用知识库', restore: '恢复知识库' }

function edit() {
  const kb = selected.value
  if (kb?.is_owner) {
    formName.value = kb.name
    formDescription.value = kb.description ?? ''
    dialog.value = 'edit'
  } else {
    formName.value = ''
    formDescription.value = ''
    dialog.value = 'new'
  }
  actionError.value = ''
}

function confirmAction(action: 'delete' | 'disable' | 'restore') {
  actionError.value = ''
  dialog.value = action
}

async function submit() {
  const action = dialog.value
  const kb = selected.value
  if (!action || busy.value || (action !== 'new' && !kb?.is_owner)) return
  actionError.value = ''
  notice.value = ''
  busy.value = true
  try {
    if (action === 'new' || action === 'edit') {
      const name = formName.value.trim()
      if (!name || [...name].length > 100 || [...formDescription.value].length > 500) throw new Error('请检查名称和描述长度。')
      const description = formDescription.value || null
      const input: { name?: string; description?: string | null } = {}
      if (action === 'new' || name !== kb?.name) input.name = name
      if (action === 'new' || description !== kb?.description) input.description = description
      selected.value = await ragApi.saveLibrary(action === 'edit' ? kb?.id : undefined, input)
    } else if (action === 'delete' && kb) {
      await ragApi.deleteLibrary(kb.id)
      selected.value = undefined
    } else if (kb) {
      const status = action === 'disable' ? 'disabled' : 'active'
      selected.value = await ragApi.updateLibraryStatus(kb.id, status)
    }
    if (!mounted) return
    notice.value = action === 'delete' ? '知识库访问已撤销。' : '操作已保存。'
    dialog.value = undefined
    await fetchList(true)
  } catch (cause) {
    actionError.value = errorMessage(cause)
  } finally {
    busy.value = false
  }
}
</script>

<template>
  <div class="rag-library-view">
    <div class="list-top">
      <strong>我的知识库</strong>
      <button type="button" class="primary-button" :disabled="busy" @click="selected = undefined; edit()"><Plus :size="16"/>新建知识库</button>
    </div>
    <div class="list-filters rag-library-filters">
      <label>状态 <select v-model="filter" :disabled="busy"><option value="all">全部</option><option value="active">已启用</option><option value="disabled">已停用</option></select></label>
      <input v-model="query" placeholder="筛选已加载的名称" aria-label="筛选已加载的知识库"/>
    </div>
    <div v-if="error" class="error-box list-error" role="alert">{{ error }} <button class="text-button" @click="fetchList(true)">重试</button></div>
    <div v-if="detailError" class="error-box list-error" role="alert">{{ detailError }}</div>
    <div v-if="notice" class="info-box" role="status">{{ notice }}</div>
    <div v-if="shown.length" class="table-wrap">
      <table><thead><tr><th>知识库</th><th>状态</th></tr></thead>
        <tbody><tr v-for="kb in shown" :key="kb.id" :class="{ 'selected-row': selected?.id === kb.id }">
          <td><button class="conversation-title" :disabled="busy" @click="open(kb)">{{ kb.name }}</button></td>
          <td>{{ kb.status === 'active' ? '已启用' : '已停用' }}</td>
        </tr></tbody>
      </table>
    </div>
    <div v-else-if="loading" class="empty-state" role="status"><LoaderCircle class="spinning" :size="24"/>正在加载知识库…</div>
    <div v-else-if="!error" class="empty-state"><Database :size="24"/><strong>{{ query ? '已加载项中无匹配' : '当前范围没有知识库' }}</strong></div>
    <div v-if="more" class="list-footer"><button class="text-button" :disabled="loading" @click="fetchList()">加载更多</button></div>
    <section v-if="selected" class="rag-library-detail" aria-labelledby="rag-library-title">
      <h2 id="rag-library-title">{{ selected.name }}</h2>
      <p>{{ selected.description || '暂无描述' }}</p>
      <div v-if="selected.is_owner" class="rag-library-actions">
        <button class="secondary-button" :disabled="busy" @click="edit">编辑</button>
        <button v-if="selected.status === 'active'" class="secondary-button" :disabled="busy" @click="confirmAction('disable')">停用</button>
        <button v-else class="secondary-button" :disabled="busy" @click="confirmAction('restore')">恢复</button>
        <button class="secondary-button danger-text" :disabled="busy" @click="confirmAction('delete')">删除</button>
      </div>
      <slot name="detail" :library="selected"/>
    </section>
  </div>
  <AppDialog v-if="dialog" class="axis-workspace-dialog" :title="titles[dialog]" :busy="busy" @close="dialog = undefined">
    <form class="rag-library-form" @submit.prevent="submit">
      <template v-if="dialog === 'new' || dialog === 'edit'">
        <label for="rag-name">名称</label><input id="rag-name" v-model="formName" required :disabled="busy"/>
        <label for="rag-description">描述</label><textarea id="rag-description" v-model="formDescription" :disabled="busy"/>
      </template>
      <p v-else-if="dialog === 'restore'">启用后可以检索知识库及导入新文档。</p>
      <p v-else-if="dialog === 'disable'">停用后禁止检索和新导入，仍可以管理知识库及下载原件。</p>
      <p v-else>删除将撤销该库的访问。物理资源由后端清理。</p>
      <div v-if="actionError" class="error-box" role="alert">{{ actionError }}</div>
      <button class="primary-button" :disabled="busy" type="submit">{{ busy ? '处理中…' : '确认' }}</button>
    </form>
  </AppDialog>
</template>

<style scoped>
.rag-library-filters, .rag-library-actions { display: flex; flex-wrap: wrap; gap: 10px; align-items: center; }
.rag-library-detail { border-top: 1px solid var(--axis-line); padding: 20px; overflow-wrap: anywhere; }
.rag-library-form { display: grid; gap: 10px; }
.rag-library-form textarea { resize: vertical; font: inherit; }
</style>
