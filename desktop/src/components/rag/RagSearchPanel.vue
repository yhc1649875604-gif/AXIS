<script setup lang="ts">
import { computed, onBeforeUnmount, onMounted, ref } from 'vue'
import { ApiError, isAborted } from '../../lib/api'
import { documentApi, type RagDocument } from '../../lib/ragDocuments'
import { downloadRagOriginal, locationLabel, originalPath, parentFor, searchError, searchKnowledgeBase, type EvidenceHit, type SearchResult } from '../../lib/ragSearch'
import { ragApi } from '../../lib/ragApi'

const { kbId } = defineProps<{ kbId: string }>()
const opened = ref(false)
const query = ref('')
const documentId = ref('')
const result = ref<SearchResult>()
const scopeDocs = ref<RagDocument[]>([])
const scopePage = ref(0)
const scopeMore = ref(true)
const busy = ref(false)
const openingError = ref('')
const error = ref('')
const available = ref(false)
let search: AbortController | undefined
const actions = new AbortController()
const rendered = computed(() => result.value?.hits.map(hit => ({ hit, parent: parentFor(hit, result.value!) })) ?? [])
let download: AbortController | undefined
let scopeLoading = false

async function listScope() {
  if (scopeLoading || !scopeMore.value) return
  scopeLoading = true
  try {
    const rows = await documentApi.list(kbId, scopePage.value + 1, actions.signal)
    const unique = new Map(scopeDocs.value.map(row => [row.document_id, row]))
    for (const row of rows) if (row.status === 'ready') unique.set(row.document_id, row)
    scopeDocs.value = [...unique.values()]
    scopePage.value++
    scopeMore.value = rows.length === 20
  } catch (cause) {
    if (!isAborted(cause)) openingError.value = '无法列出可选的已发布文档。'
  } finally {
    scopeLoading = false
  }
}
async function probe() {
  openingError.value = ''
  try {
    const response = await ragApi.capabilities(kbId, actions.signal)
    available.value = response.retrieval.available
    if (!available.value) openingError.value = '当前知识库检索暂不可用。'
    else if (!scopePage.value) await listScope()
  } catch (cause) {
    if (!isAborted(cause)) openingError.value = searchError(cause)
  }
}
onMounted(probe)
function resetResult() { search?.abort(); search = undefined; busy.value = false; result.value = undefined; error.value = '' }
onBeforeUnmount(() => { resetResult(); actions.abort(); download?.abort() })
async function execute() {
  if (!query.value.trim() || !available.value || busy.value) return
  resetResult()
  const controller = new AbortController()
  search = controller
  busy.value = true
  try {
    const response = await searchKnowledgeBase(kbId, query.value.trim(), documentId.value || undefined, controller.signal)
    if (search === controller) result.value = response
  } catch (cause) {
    if (search === controller && !isAborted(cause)) error.value = searchError(cause)
  } finally {
    if (search === controller) busy.value = false
  }
}
async function original(hit: EvidenceHit) {
  download?.abort()
  const controller = new AbortController()
  download = controller
  try {
    await downloadRagOriginal(originalPath(kbId, hit.document_id, hit.document_version_id), controller.signal)
  } catch (cause) {
    if (download !== controller || isAborted(cause)) return
    if (cause instanceof ApiError && cause.status === 404) resetResult()
    error.value = '原件不可访问，权限或文档版本可能已变更。'
  }
}
</script>

<template>
  <section class="rag-search" aria-label="检索测试">
    <button class="secondary-button" type="button" :aria-expanded="opened" @click="opened = !opened; if (!opened) resetResult()">{{ opened ? '收起检索测试' : '检索测试' }}</button>
    <template v-if="opened">
      <p v-if="openingError" class="error-box" role="alert">{{ openingError }} <button class="text-button" @click="probe">重试</button></p>
      <form class="rag-search-form" @submit.prevent="execute">
        <label for="rag-query">问题</label><textarea id="rag-query" v-model="query" required @input="resetResult"/>
        <label for="rag-search-doc">文档范围</label>
        <select id="rag-search-doc" v-model="documentId" @change="resetResult"><option value="">全部已发布文档</option><option v-for="row in scopeDocs" :key="row.document_id" :value="row.document_id">{{ row.name }}</option></select>
        <button v-if="scopeMore && available" type="button" class="text-button" @click="listScope">加载更多可选文档</button>
        <button class="primary-button" :disabled="!available || !query.trim() || busy">{{ busy ? '检索中…' : '检索' }}</button>
      </form>
      <p v-if="error" class="error-box" role="alert">{{ error }}</p>
      <p v-if="result?.status === 'no_evidence'" role="status">没有返回可用证据。</p>
      <p v-if="result?.status === 'budget_insufficient'" role="status">证据预算不足，未返回完整证据。</p>
      <p v-if="result?.budget_limited && result.status === 'ok'" role="status">结果受证据预算限制。</p>
      <article v-for="{ hit, parent } in rendered" :key="hit.id" class="rag-hit">
        <h3>{{ hit.rank }}. {{ hit.document_name }}</h3>
        <p>{{ hit.chunk_type }} · <template v-if="hit.fusion_score !== null">融合 {{ hit.fusion_score.toFixed(3) }} · </template>精排 {{ hit.rerank_score.toFixed(3) }}</p>
        <p class="rag-evidence-text">{{ hit.chunk.text }}</p>
        <ul><li v-for="(source, i) in hit.chunk.source_spans" :key="i">{{ locationLabel(source) }}</li></ul>
        <details v-if="hit.context"><summary>补充上下文</summary><p class="rag-evidence-text">{{ hit.context.text }}</p><ul><li v-for="(source, i) in hit.context.source_spans" :key="i">{{ locationLabel(source) }}</li></ul></details>
        <details v-if="parent"><summary>父块</summary><p class="rag-evidence-text">{{ parent.text }}</p><ul><li v-for="(source, i) in parent.source_spans" :key="i">{{ locationLabel(source) }}</li></ul></details>
        <p v-else-if="hit.parent_status === 'omitted_budget'">父块因预算限制未返回。</p>
        <button class="text-button" type="button" @click="original(hit)">下载该版本原件</button>
      </article>
    </template>
  </section>
</template>

<style scoped>
.rag-search { margin-top: 18px; }
.rag-search-form { display: grid; gap: 8px; margin-block: 12px; }
.rag-search-form textarea { font: inherit; resize: vertical; }
.rag-hit { padding-block: 12px; border-top: 1px solid var(--axis-line); overflow-wrap: anywhere; }
.rag-evidence-text { white-space: pre-wrap; }
</style>
