<script setup lang="ts">
import { computed, ref } from 'vue'
import { FileText, FileCode2, FileImage, FileSpreadsheet, FileAudio, FileVideo, Download, ExternalLink } from 'lucide-vue-next'
import { artifactOpenFormat } from '../../desktop/shared/artifactFormat'
import { errorMessage } from '../lib/api'
import type { ArtifactSummary } from '../lib/types'

const props = defineProps<{ item: ArtifactSummary; detailed?: boolean }>()
const icon = computed(() => {
  const {mime_type: mime, filename} = props.item
  if (mime.startsWith('image/')) return FileImage
  if (mime.startsWith('audio/')) return FileAudio
  if (mime.startsWith('video/')) return FileVideo
  if (/\.(xlsx?|csv|tsv)$/i.test(filename)) return FileSpreadsheet
  if (/\.(py|js|ts|html?|css|sh|sql|java|json)$/i.test(filename)) return FileCode2
  return FileText
})
const bridge = window.axis?.artifacts
const openable = computed(() => artifactOpenFormat(props.item.filename, props.item.mime_type))
const operation = ref<'open' | 'save'>()
const notice = ref('')

async function deliver(action: 'open' | 'save') {
  if (!bridge || operation.value || !props.item.available) return
  const { artifact_id, filename } = props.item
  operation.value = action
  notice.value = ''
  try {
    if (action === 'open') await bridge.open(artifact_id)
    else if (await bridge.save({ artifactId: artifact_id }, filename)) notice.value = '已校验并保存原件。'
  } catch (cause) {
    const message = errorMessage(cause).replace(/^Error invoking remote method '[^']+': (?:Error: )?/, '')
    notice.value = action === 'open' ? `${message} 可选择「保存副本」取回原件。` : message
  } finally { operation.value = undefined }
}
</script>

<template>
  <article class="artifact-card">
    <component :is="icon" :size="21" aria-hidden="true"/>
    <div>
      <strong>{{ item.filename }}</strong>
      <small>{{ item.filename.includes('.') ? item.filename.split('.').at(-1)?.toUpperCase() : item.mime_type }} · {{ item.size_bytes.toLocaleString() }} 字节<template v-if="detailed"> · 来源任务 {{ item.run_id }}</template><template v-if="!item.available"> · 不可用</template></small>
      <div v-if="bridge && item.available" class="artifact-actions">
        <button v-if="openable" type="button" class="text-button" :disabled="!!operation" @click="deliver('open')"><ExternalLink :size="14"/>{{ operation === 'open' ? '正在打开…' : '打开' }}</button>
        <button type="button" class="text-button" :disabled="!!operation" @click="deliver('save')"><Download :size="14"/>{{ operation === 'save' ? '正在保存…' : '保存副本' }}</button>
      </div>
      <p v-if="notice" role="status">{{ notice }}</p>
    </div>
  </article>
</template>

<style scoped>
.artifact-card { display: flex; gap: 10px; align-items: start; text-align: left; padding: 12px; margin: 8px 0; width: 100%; border: 1px solid var(--axis-line); border-radius: 14px; background: var(--axis-hover); color: var(--axis-text); overflow-wrap: anywhere; font-size: 13px; }
.artifact-card svg { flex: none; margin-top: 2px; color: var(--axis-muted); }
.artifact-card small { display: block; color: var(--axis-muted); margin-top: 4px; }
.artifact-actions { display: flex; flex-wrap: wrap; gap: 8px; margin-top: 6px; }
.artifact-card p { margin: 4px 0 0; }
</style>
