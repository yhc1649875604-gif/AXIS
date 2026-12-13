<script setup lang="ts">
import { computed, onScopeDispose, ref, watch } from 'vue'
import { Folder, LoaderCircle, Search } from 'lucide-vue-next'
import AppDialog from './AppDialog.vue'
import { api, errorMessage, isAborted } from '../lib/api'
import type { ActivityCursor, Conversation, ConversationProject, ModelOption } from '../lib/types'

const props = defineProps<{
  mode: 'search' | 'titles'; projects: ConversationProject[]; models: ModelOption[]; userId: string
  nameChat: (item: Conversation, confirmed: boolean) => Promise<string>
}>()
const emit = defineEmits<{close: []; select: [item: Conversation]; project: [id: string]}>()
const naming = props.mode === 'titles'
const query = ref('')
const matches = ref<Conversation[]>([])
const excluded = ref(new Set<number>())
const results = ref(new Map<number, string>())
const failures = ref(new Set<number>())
const cursor = ref<ActivityCursor | null>(null)
const loading = ref(false)
const processing = ref(false)
const paused = ref(false)
const started = ref(false)
const enabled = ref(false)
const error = ref('')
const selected = computed(() => matches.value.filter(item => !excluded.value.has(item.id)))
const projects = computed(() => query.value.trim() ? props.projects.filter(p => p.name.toLocaleLowerCase().includes(query.value.trim().toLocaleLowerCase())) : [])
const providers = computed(() => [...new Set(selected.value.map(item => {
  const model = props.models.find(m => m.id === item.model_id)
  return model ? `${model.name}${model.provider ? `（${model.provider}）` : ''}` : item.model_id
}))].join('、'))
let pending: AbortController | undefined
let timer: ReturnType<typeof setTimeout>
async function load(reset = true) {
  pending?.abort()
  const controller = pending = new AbortController()
  if (reset) { cursor.value = null; matches.value = [] }
  loading.value = true; error.value = ''
  try {
    do {
      const page = await api.library({query:query.value.trim(), after:cursor.value, candidates:naming, limit:naming ? 100 : 20},controller.signal)
      if (controller.signal.aborted) return
      if (page.items.some(item => item.user_id_str !== props.userId)) throw new Error('会话归属不符。')
      enabled.value = page.naming_enabled
      const rows = new Map(matches.value.map(item => [item.id,item]))
      for (const item of page.items) rows.set(item.id,item)
      matches.value = [...rows.values()]
      cursor.value = page.next
    } while (naming && cursor.value && !controller.signal.aborted)
  } catch (cause) { if (!isAborted(cause)) error.value = errorMessage(cause) }
  finally { if (pending === controller) loading.value = false }
}
watch(query, () => {
  clearTimeout(timer); pending?.abort(); matches.value = []; loading.value = true
  timer = setTimeout(() => load(), 180)
}, {immediate:true})
async function processBatch(retry = false) {
  if (processing.value || loading.value || !enabled.value) return
  started.value = true; paused.value = false; processing.value = true
  try {
    for (const item of selected.value) {
      if (paused.value) break
      if (results.value.has(item.id) || (retry ? !failures.value.has(item.id) : failures.value.has(item.id))) continue
      try {
        const title = await props.nameChat(item,true)
        results.value.set(item.id,title)
        failures.value.delete(item.id)
      } catch { item.title_status = 'failed'; failures.value.add(item.id) }
    }
  } finally { processing.value = false }
}
onScopeDispose(() => { clearTimeout(timer); pending?.abort(); paused.value = true })
</script>
<template>
  <AppDialog class="library-dialog" :title="naming ? '整理聊天标题' : '搜索聊天'" :busy="processing" @close="emit('close')">
    <template v-if="!naming">
      <label class="search-input"><Search :size="17"/><input v-model="query" type="search" maxlength="128" placeholder="搜索项目、聊天标题和消息" aria-label="搜索项目、聊天标题和消息" @keydown.enter.prevent="matches[0] && emit('select',matches[0])"/></label>
      <div class="library-list">
        <button v-for="project in projects" :key="project.id" class="search-hit" @click="emit('project',project.id)"><Folder :size="15"/> {{ project.name }}</button>
        <button v-for="item in matches" :key="item.id" class="search-hit" @click="emit('select',item)">
          <span>{{ item.title }}</span><small>{{ item.project_name || '最近' }}{{ item.last_activity_at ? ' · ' + new Date(item.last_activity_at).toLocaleString() : '' }}</small>
          <p v-if="item.snippet">{{ item.snippet }}</p>
        </button>
        <button v-if="cursor" type="button" class="text-button" :disabled="loading" @click="load(false)">更多结果</button>
      </div>
    </template>
    <template v-else-if="!loading && !error">
      <p v-if="!enabled">智能命名尚未启用，目前使用首条任务的摘要。不会向模型发送历史消息。</p>
      <template v-else-if="matches.length">
        <p>仅整理待确认的默认标题。每条最多向对应模型发送首条有效任务的前 480 个字符，不发送附件、工具记录和完整聊天。</p>
        <p class="estimate">{{ providers }} · 最多 {{ selected.length }} 次调用，每次最多输出 64 Token。按模型实际用量计费。</p>
        <div class="library-list">
          <label v-for="item in matches" :key="item.id" class="name-row">
            <input type="checkbox" :disabled="started" :checked="!excluded.has(item.id)" @change="excluded.has(item.id) ? excluded.delete(item.id) : excluded.add(item.id)"/>
            <span>{{ results.get(item.id) || item.title }}</span><small>{{ failures.has(item.id) ? '未改名' : results.has(item.id) ? '已命名' : item.model_id }}</small>
          </label>
        </div>
        <div class="dialog-actions">
          <span v-if="started" role="status">已处理 {{ results.size + failures.size }} / {{ selected.length }}</span>
          <button v-if="processing" class="secondary-button" :disabled="paused" @click="paused = true">{{ paused ? '本条结束后暂停' : '暂停' }}</button>
          <button v-else-if="!started || paused" class="primary-button" :disabled="!selected.length" @click="processBatch()">{{ started ? '继续整理' : `确认整理 ${selected.length} 个标题` }}</button>
          <button v-else-if="failures.size" class="secondary-button" @click="processBatch(true)">重试未完成的 {{ failures.size }} 条</button>
          <button v-else class="primary-button" @click="emit('close')">完成</button>
        </div>
      </template>
    </template>
    <p v-if="loading" class="library-note" role="status"><LoaderCircle :size="16" class="spinning"/> 正在读取聊天…</p>
    <p v-else-if="error" role="alert" class="error-box">{{ error }}<button class="text-button" @click="load()">重试</button></p>
    <p v-else-if="!matches.length && !projects.length && (!naming || enabled)" class="library-note">{{ naming ? '暂无待整理的聊天' : '没有找到相关聊天' }}</p>
  </AppDialog>
</template>
<style scoped>
.library-dialog :deep(.modal) { width:min(580px, 94vw); }
.search-input { display:flex; align-items:center; gap:9px; background:var(--axis-field); padding:5px 12px; margin:16px 0 10px; border-radius:12px; }
.search-input input { flex:1; padding:0; background:transparent; border:none; font-size:15px; }
.search-input:focus-within { outline:1px solid var(--axis-input-focus); }
.library-list { max-height:46dvh; overflow:auto; overscroll-behavior:contain; }
.search-hit, .name-row { display:flex; align-items:center; gap:6px 10px; flex-wrap:wrap; width:100%; padding:10px; border-radius:10px; text-align:left; font-size:14px; color:var(--axis-text); }
.search-hit:hover, .name-row:hover { background:var(--axis-active); }
.search-hit span, .name-row span { flex:1; min-width:0; overflow:hidden; text-overflow:ellipsis; white-space:nowrap; }
.search-hit small, .name-row small, .estimate, .search-hit p { color:var(--axis-muted); font-size:12px; }
.estimate { margin:10px 0; }
.search-hit p { flex-basis:100%; overflow:hidden; text-overflow:ellipsis; white-space:nowrap; }
.dialog-actions { align-items:center; }
.library-note { display:flex; gap:8px; justify-content:center; align-items:center; padding:22px; }
</style>
