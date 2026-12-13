<script setup lang="ts">
import { onBeforeUnmount, onMounted, ref } from 'vue'
import { Database, LoaderCircle, RefreshCw } from 'lucide-vue-next'
import { ApiError, isAborted } from '../../lib/api'
import { ragApi } from '../../lib/ragApi'
import RagSearchPanel from './RagSearchPanel.vue'
import RagDocumentPanel from './RagDocumentPanel.vue'
import KnowledgeBaseList from './KnowledgeBaseList.vue'
import { capabilityReason, type RagCapabilities } from '../../lib/ragCapabilities'

const capabilities = ref<RagCapabilities>()
const loading = ref(false)
const error = ref('')
let pending: AbortController | undefined

async function refresh() {
  pending?.abort()
  const controller = new AbortController()
  pending = controller
  loading.value = true
  error.value = ''
  try {
    const result = await ragApi.capabilities(undefined, controller.signal)
    if (pending === controller) capabilities.value = result
  } catch (cause) {
    if (pending === controller && !isAborted(cause)) {
      capabilities.value = undefined
      error.value = cause instanceof ApiError && cause.status === 404
        ? '当前后端未提供知识库能力接口。'
        : '无法确认知识库可用性，请稍后重试。'
    }
  } finally {
    if (pending === controller) { pending = undefined; loading.value = false }
  }
}
onMounted(refresh)
onBeforeUnmount(() => { pending?.abort(); pending = undefined })
</script>

<template>
  <main class="content-page axis-knowledge">
    <div class="page-heading">
      <div><h1>知识库</h1></div>
      <button type="button" class="secondary-button" :disabled="loading" @click="refresh"><RefreshCw :size="16"/>刷新</button>
    </div>
    <section class="list-panel" aria-label="知识库可用性">
      <div v-if="loading && !capabilities" class="empty-state" role="status"><LoaderCircle class="spinning" :size="25"/><strong>正在查询知识库能力…</strong></div>
      <div v-else-if="error" class="empty-state" role="alert"><strong>{{ error }}</strong></div>
      <div v-else-if="capabilities && !capabilities.knowledge_base_management.available" class="empty-state" role="status">
        <Database :size="25"/><strong>{{ capabilityReason(capabilities.knowledge_base_management.reason_code) }}</strong>
      </div>
      <KnowledgeBaseList v-else-if="capabilities">
        <template #detail="{ library }">
          <RagDocumentPanel v-if="library.status === 'active' || library.status === 'disabled'" :key="library.id + ':' + library.status" :library="library"/>
          <RagSearchPanel v-if="library.status === 'active'" :key="'search-' + library.id" :kb-id="library.id"/>
        </template>
      </KnowledgeBaseList>
    </section>
  </main>
</template>
