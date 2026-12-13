<script setup lang="ts">
import { ref, computed, watch } from 'vue'
import AppDialog from './AppDialog.vue'
import { Check, File, LoaderCircle, X } from 'lucide-vue-next'
import type { AttachmentItem } from '../composables/useAttachments'

const props = defineProps<{ items: readonly AttachmentItem[]; notice: string; busy: boolean }>()
const emit = defineEmits<{ retry: [id: number]; remove: [id: number] }>()
const previewId = ref<number>()
const preview = computed(() => props.items.find(item => item.id === previewId.value))
watch(preview, item => { if (!item) previewId.value = undefined })
const labels: Record<AttachmentItem['status'], string> = {
  queued: '等待上传',
  authorizing: '正在申请上传',
  uploading: '正在上传至 OSS',
  confirming: '正在确认上传',
  verifying: '已上传 · 等待验证',
  ready: '已通过验证',
  rejected: '验证未通过',
  failed: '上传流程未完成',
}
function isPending(item: AttachmentItem) { return ['authorizing', 'uploading', 'confirming'].includes(item.status) }
function sizeLabel(bytes: number) {
  if (bytes < 1024) return `${bytes} B`
  const size = bytes < 1024 ** 2 ? bytes / 1024 : bytes / 1024 ** 2
  return `${size.toLocaleString(undefined, { maximumFractionDigits: 1 })} ${bytes < 1024 ** 2 ? 'KiB' : 'MiB'}`
}
function hideBrokenPreview(event: Event) {
  const image = event.currentTarget as HTMLImageElement
  image.hidden = true
}
</script>

<template>
  <section v-if="items.length || notice" class="composer-attachments" aria-label="本会话的附件">
    <p v-if="notice" class="attachment-error" role="alert">{{ notice }}</p>
    <ul v-if="items.length" class="attachment-list">
      <li v-for="item in items" :key="item.id" class="attachment-card" :class="{ 'image-preview': item.previewUrl && item.status === 'ready' && !item.error }">
        <button v-if="item.previewUrl" type="button" class="attachment-thumb" :aria-label="`查看大图 ${item.name}`" @click="previewId = item.id">
          <img :src="item.previewUrl" alt="" :title="item.name" @error="hideBrokenPreview"/>
          <File :size="17" aria-hidden="true"/>
        </button>
        <span v-else class="attachment-thumb">
          <File :size="17" aria-hidden="true"/>
        </span>
        <div class="attachment-details">
          <span class="attachment-name" :title="item.name">{{ item.name }}</span>
          <p class="attachment-meta"><span>{{ sizeLabel(item.size) }}</span><span role="status"><LoaderCircle v-if="isPending(item)" class="spinning" :size="12" aria-hidden="true"/><Check v-else-if="item.status === 'ready'" :size="13" aria-hidden="true"/>{{ labels[item.status] }}</span></p>
          <p v-if="item.error" class="attachment-error" role="alert">{{ item.error }}</p>
          <button v-if="item.status === 'failed' && item.retry" type="button" class="attachment-retry" :disabled="busy" @click="emit('retry', item.id)">{{ item.retry === 'confirm' ? '重试确认' : '重试上传' }}</button>
          <button v-if="item.status === 'verifying' && item.error" type="button" class="attachment-retry" @click="emit('retry', item.id)">刷新状态</button>
        </div>
        <button v-if="!isPending(item)" type="button" class="icon-button attachment-remove" :aria-label="`移除附件 ${item.name}`" title="从输入区移除，不删除 OSS 对象" @click="emit('remove', item.id)"><X :size="15"/></button>
      </li>
    </ul>
  </section>
  <Teleport to="body">
    <AppDialog v-if="preview?.previewUrl" class="attachment-viewer" :title="preview.name" @close="previewId = undefined">
      <img :src="preview.previewUrl" :alt="preview.name"/>
    </AppDialog>
  </Teleport>
</template>

<style scoped>
.attachment-viewer :deep(.modal) { width:min(980px,94vw); }
.attachment-viewer img { display:block; object-fit:contain; width:100%; max-height:70dvh; margin-top:14px; }
button.attachment-thumb { padding:0; cursor:zoom-in; }
.composer-attachments { margin: 0 4px 10px; font-size: 12px; max-height: min(132px, 19dvh); overflow: auto; }
.attachment-list {
  display: flex;
  gap: 8px;
  align-items: flex-start;
  margin: 0;
  padding: 0;
  list-style: none;
}
.attachment-card { display: flex; flex: 0 0 min(228px, 100%); gap: 8px; align-items: flex-start; min-width: 0; padding: 8px; border: 1px solid var(--axis-line); border-radius: 12px; background: var(--axis-field); }
.attachment-thumb { position: relative; width: 30px; height: 30px; flex: none; display: grid; place-items: center; color: var(--axis-secondary); background: var(--axis-active); border-radius: 6px; overflow: hidden; }
.attachment-thumb img { position: absolute; inset: 0; width: 100%; height: 100%; object-fit: cover; }
.attachment-details { flex: 1; min-width: 0; }
.attachment-name { display: block; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; color: var(--axis-text); font-weight: 600; }
.attachment-meta { display: flex; flex-wrap: wrap; gap: 3px 7px; margin-top: 3px; color: var(--axis-muted); font-size: 10px; }
.attachment-meta [role="status"] { display: inline-flex; align-items: center; gap: 4px; }
.attachment-error { color: var(--axis-error); line-height: 1.5; margin: 3px 0; overflow-wrap: anywhere; }
.attachment-retry { padding: 2px 4px; color: var(--axis-secondary); text-decoration: underline; border-radius: 4px; }
.attachment-remove { width: 22px; height: 22px; flex: none; }
.image-preview:not(:has(img[hidden])) { position: relative; flex-basis: min(108px, 16dvh); padding: 0; overflow: hidden; }
.image-preview:not(:has(img[hidden])) .attachment-thumb { width: 100%; height: auto; aspect-ratio: 1; }
.image-preview:not(:has(img[hidden])) .attachment-details { position: absolute; width: 1px; height: 1px; clip-path: inset(50%); overflow: hidden; }
.image-preview:not(:has(img[hidden])) .attachment-remove { position: absolute; top: 4px; right: 4px; border-radius: 50%; color: white; background: #000a; }
</style>
