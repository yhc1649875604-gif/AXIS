<script setup lang="ts">
import { onScopeDispose, ref } from 'vue'
import { api, errorMessage, isAborted } from '../lib/api'
import type { MediaKind } from '../lib/types'

const props = defineProps<{ kind: MediaKind; assetId: string }>()
const label = { image: '图片', audio: '音频', video: '视频', file: 'PDF' }
const url = ref('')
const loading = ref(false)
const error = ref('')
const scope = new AbortController()

async function open() {
  loading.value = true
  error.value = ''
  try {
    const blob = await api.assetContent(props.assetId, scope.signal)
    if (!scope.signal.aborted) url.value = URL.createObjectURL(blob)
  } catch (cause) {
    if (!isAborted(cause)) error.value = errorMessage(cause)
  } finally {
    loading.value = false
  }
}
onScopeDispose(() => {
  scope.abort()
  if (url.value) URL.revokeObjectURL(url.value)
})
</script>

<template>
  <div class="asset-message">
    <button v-if="!url" type="button" class="secondary-button" :disabled="loading" @click="open">{{ loading ? '正在读取…' : `打开${label[kind]}` }}</button>
    <img v-else-if="kind === 'image'" :src="url" alt="会话图片附件"/>
    <audio v-else-if="kind === 'audio'" :src="url" controls/>
    <video v-else-if="kind === 'video'" :src="url" controls/>
    <a v-else :href="url" download="attachment.pdf">下载 PDF 附件</a>
    <span v-if="error" role="status">{{ error }}</span>
  </div>
</template>

<style scoped>
.asset-message { display: grid; gap: 6px; justify-items: start; }
.asset-message :is(img, audio, video) { max-width: min(360px, 100%); border-radius: 8px; }
.asset-message :is(img, video) { max-height: 260px; }
.asset-message > span { color: var(--axis-error); }
</style>
