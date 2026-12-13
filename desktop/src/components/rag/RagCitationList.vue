<script setup lang="ts">
import { onBeforeUnmount, ref, watch } from 'vue'
import type { RagCitation } from '../../lib/ragCitations'
import { ApiError, isAborted } from '../../lib/api'
import { downloadRagOriginal, locationLabel } from '../../lib/ragSearch'

const props = defineProps<{ conversationId: number; messageId: number; items: readonly RagCitation[] }>()
const unavailable = ref(new Set<string>())
const message = ref('')
let read: AbortController | undefined
onBeforeUnmount(() => read?.abort())
watch(() => props.items, () => { read?.abort(); unavailable.value.clear(); message.value = '' })

async function download(citation: RagCitation) {
  if (unavailable.value.has(citation.citation_id)) return
  read?.abort()
  const controller = new AbortController()
  read = controller
  message.value = ''
  try {
    await downloadRagOriginal(
      `/conversations/${props.conversationId}/messages/${props.messageId}/citations/${encodeURIComponent(citation.citation_id)}/original`,
      controller.signal,
    )
  } catch (cause) {
    if (read !== controller || isAborted(cause)) return
    if (cause instanceof ApiError && [403, 404].includes(cause.status)) unavailable.value.add(citation.citation_id)
    message.value = '该来源暂不可访问。若权限或文档版本已变更，历史回答仍可查看。'
  }
}
</script>
<template>
  <section v-if="items.some(item => !unavailable.has(item.citation_id)) || message" class="rag-citation-list" aria-label="可核验来源">
    <ol>
      <li v-for="item in items.filter(v => !unavailable.has(v.citation_id))" :key="item.citation_id">
        <span>[{{ item.ordinal }}] {{ item.document_name }}</span>
        <small>{{ item.locators.map(locationLabel).join('；') || '文档级位置' }}</small>
        <button type="button" class="text-button" @click="download(item)">下载该版本</button>
      </li>
    </ol>
    <p v-if="message" role="status">{{ message }}</p>
  </section>
</template>
<style scoped>
.rag-citation-list { margin-top: 10px; padding-top: 8px; border-top: 1px solid var(--axis-line); }
.rag-citation-list ol { padding-left: 0; list-style: none; margin: 0; }
.rag-citation-list li { display: flex; align-items: baseline; flex-wrap: wrap; gap: 4px 8px; overflow-wrap: anywhere; }
.rag-citation-list :is(small, p) { color: var(--axis-muted); }
</style>
