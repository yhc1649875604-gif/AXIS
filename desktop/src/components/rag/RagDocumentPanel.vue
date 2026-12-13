<script setup lang="ts">
import { onBeforeUnmount, onMounted, ref } from 'vue'
import { AssetUploadError } from '../../lib/assetUpload'
import { ApiError, errorMessage, isAborted } from '../../lib/api'
import { documentApi, docStatusLabel, ragUploadAccept, type ImportInput, type RagDocument } from '../../lib/ragDocuments'
import { ragApi } from '../../lib/ragApi'
import { downloadRagOriginal, originalPath } from '../../lib/ragSearch'
import type { KnowledgeBase } from '../../lib/ragKnowledgeBases'
import AppDialog from '../AppDialog.vue'

const { library } = defineProps<{ library: KnowledgeBase }>()
const rows = ref<RagDocument[]>([])
const selected = ref<RagDocument>()
const error = ref('')
const stale = ref(false)
const page = ref(1)
const more = ref(false)
const loading = ref(false)
const canImport = ref(false)
let poll: ReturnType<typeof setTimeout> | undefined
let statusRequest: AbortController | undefined
const confirming = ref<{ row: RagDocument; cancel: boolean }>()
const mutating = ref(false)
const mutationError = ref('')
let active = true
let downloadRequest: AbortController | undefined
const downloadError = ref('')

async function reload() {
  clearTimeout(poll)
  statusRequest?.abort()
  const controller = new AbortController()
  statusRequest = controller
  if (!active || document.hidden) return
  loading.value = true
  error.value = ''
  try {
    const collection = await documentApi.list(library.id, page.value, controller.signal)
    if (statusRequest !== controller) return
    rows.value = collection
    more.value = collection.length === 20
    if (selected.value) {
      const selectedId = selected.value.document_id
      if (collection.some(row => row.document_id === selectedId)) {
        try { selected.value = await documentApi.detail(library.id, selectedId, controller.signal) }
        catch (cause) {
          if (!(cause instanceof ApiError) || cause.status !== 404) throw cause
          selected.value = undefined
        }
      } else {
        selected.value = undefined
      }
    }
    stale.value = false
  } catch (cause) {
    if (statusRequest !== controller || isAborted(cause)) return
    if (cause instanceof ApiError && cause.status === 404) {
      selected.value = undefined
      rows.value = []
      canImport.value = false
    }
    error.value = errorMessage(cause)
    stale.value = true
  } finally {
    if (active && statusRequest === controller) {
      loading.value = false
      if (!document.hidden && (stale.value || rows.value.some(row => ['pending', 'processing', 'deleting'].includes(row.status)))) {
        poll = setTimeout(reload, stale.value ? 15_000 : 3_000)
      }
    }
  }
}
function select(row: RagDocument) { downloadRequest?.abort(); downloadError.value = ''; selected.value = row; void reload() }
function movePage(value: number) { page.value = value; selected.value = undefined; void reload() }
const capabilityAbort = new AbortController()
onMounted(() => {
  void reload()
  if (library.is_owner && library.status === 'active') void ragApi.capabilities(library.id, capabilityAbort.signal)
    .then(result => { if (active) canImport.value = result.document_import.available })
    .catch(() => { canImport.value = false })
  document.addEventListener('visibilitychange', reload)
})
onBeforeUnmount(() => {
  active = false
  clearTimeout(poll)
  statusRequest?.abort()
  uploadRequest?.abort()
  capabilityAbort.abort()
  downloadRequest?.abort()
  document.removeEventListener('visibilitychange', reload)
})

const file = ref<File>()
const name = ref('')
const phase = ref('')
const uploadError = ref('')
const uploading = ref(false)
const uploadOpen = ref(false)
let uploadRequest: AbortController | undefined
let assetId: string | undefined
let shouldConfirm = false
const admission = ref<ImportInput>()
function resetUpload() {
  file.value = undefined
  name.value = ''
  phase.value = ''
  uploadError.value = ''
  assetId = undefined
  shouldConfirm = false
  admission.value = undefined
}
function chosen(event: Event) { selectFile((event.target as HTMLInputElement).files?.[0]) }
function dropOriginal(event: DragEvent) {
  const dropped = event.dataTransfer?.files[0]
  if (dropped && !uploading.value && !admission.value) selectFile(dropped)
}
function selectFile(chosenFile: File | undefined) {
  resetUpload()
  if (chosenFile) { file.value = chosenFile; name.value = chosenFile.name }
}
function wait(signal: AbortSignal) {
  return new Promise<void>((resolve, reject) => {
    const stop = () => { clearTimeout(timer); reject(signal.reason) }
    const timer = setTimeout(() => { signal.removeEventListener('abort', stop); resolve() }, 3000)
    signal.addEventListener('abort', stop, { once: true })
    if (signal.aborted) stop()
  })
}
async function submit() {
  const original = file.value
  const display = name.value.replace(/^ +| +$/g, '')
  if (!original || uploading.value || !canImport.value || library.status !== 'active') return
  if (!display.trim() || [...display].length > 255) { uploadError.value = '文档名称不能为空白且不得超过 255 字符。'; return }
  const controller = new AbortController()
  uploadRequest = controller
  uploading.value = true
  uploadError.value = ''
  try {
    if (!admission.value) {
      if (!assetId) {
        phase.value = '正在申请上传凭证'
        assetId = await documentApi.upload(library.id, original, controller.signal, id => {
          assetId = id
          shouldConfirm = true
          phase.value = '正在上传原件到 OSS'
        })
        shouldConfirm = true
      }
      if (shouldConfirm) {
        phase.value = '正在确认 OSS 原件'
        await documentApi.confirm(assetId, controller.signal)
        shouldConfirm = false
      }
      phase.value = '原件已上传，正在等待验真'
      for (let attempt = 0; ; attempt++) {
        const state = await documentApi.assetStatus(assetId, controller.signal)
        if (state.status === 'ready') break
        if (state.status === 'expired' || state.status === 'rejected' || (state.status === 'verifying' && !state.verification_pending)) {
          const publicReason: Record<string, string> = {
            invalid_content: '原件内容未通过验证。', object_changed: '原件对象已变化。',
            unsupported_object: '原件格式不支持。', verification_failed: '原件验真失败，请重新上传。',
            verification_interrupted: '原件验真已中断，请重新上传。',
          }
          const code = state.reason ?? ''
          assetId = undefined
          shouldConfirm = false
          throw new Error(Object.hasOwn(publicReason, code) ? publicReason[code] : '原件授权已过期或验证被拒，请重新选择文件。')
        }
        if (attempt >= 20) throw new Error('原件验证尚未结束。可继续查询，不会重新上传。')
        await wait(controller.signal)
      }
      admission.value = { name: display, source_asset_id: assetId }
    }
    phase.value = '验真通过，正在等待导入受理'
    const row = await documentApi.admit(library.id, admission.value, controller.signal)
    if (!controller.signal.aborted) {
      selected.value = row
      page.value = 1
      resetUpload()
      uploadOpen.value = false
      void reload()
    }
  } catch (cause) {
    if (isAborted(cause)) {
      if (active) uploadError.value = '已停止等待。你可继续核查；服务端可能已受理。'
      return
    }
    if (cause instanceof AssetUploadError) {
      if (cause.retry === 'confirm' && cause.assetId) {
        assetId = cause.assetId
        shouldConfirm = true
      } else if (cause.retry === 'upload') {
        assetId = undefined
        shouldConfirm = false
      }
    }
    uploadError.value = errorMessage(cause)
    if (admission.value && cause instanceof ApiError && [409, 422].includes(cause.status)) {
      // 服务端已明确拒绝，允许用户明确修正输入。网络不确定和 5xx 继续用原键。
      admission.value = undefined
    }
  } finally {
    uploading.value = false
    phase.value = ''
  }
}
async function downloadOriginal(row: RagDocument) {
  downloadRequest?.abort()
  const controller = new AbortController()
  downloadRequest = controller
  downloadError.value = ''
  try {
    await downloadRagOriginal(originalPath(library.id, row.document_id), controller.signal)
  } catch (cause) {
    if (!isAborted(cause) && downloadRequest === controller) downloadError.value = '原件暂不可访问。'
  }
}
async function applyMutation() {
  const action = confirming.value
  if (!action || mutating.value) return
  mutating.value = true
  mutationError.value = ''
  try {
    const row = await documentApi.mutate(library.id, action.row.document_id, action.cancel)
    selected.value = action.cancel ? row : undefined
    confirming.value = undefined
    void reload()
  } catch (cause) {
    mutationError.value = errorMessage(cause)
  } finally {
    mutating.value = false
  }
}
</script>

<template>
  <section class="rag-documents" aria-label="知识库文档">
    <div class="list-top"><strong>文档</strong><div class="rag-doc-actions">
      <button class="text-button" :disabled="loading" @click="reload">刷新</button>
      <button v-if="library.is_owner" class="secondary-button" :disabled="!canImport || library.status !== 'active'" @click="uploadOpen = true">导入文档</button>
    </div></div>
    <p v-if="error" class="error-box" role="alert">{{ error }}</p>
    <p v-if="stale && rows.length" role="status">状态暂未更新，显示上次读取结果。</p>
    <p v-if="!rows.length && !loading && !error">暂无文档。</p>
    <div v-if="rows.length" class="table-wrap">
      <table><thead><tr><th>文档</th><th>状态</th><th>处理进度</th></tr></thead><tbody>
        <tr v-for="row in rows" :key="row.document_version_id"><td><button class="conversation-title" @click="select(row)">{{ row.name }}</button></td><td>{{ docStatusLabel[row.status] }}</td><td><progress :value="row.progress" max="100" :aria-label="`${row.name}处理进度`"/> {{ row.progress }}%</td></tr>
      </tbody></table>
    </div>
    <div v-if="page > 1 || more" class="rag-doc-actions"><button class="text-button" :disabled="page <= 1 || loading" @click="movePage(page - 1)">上一页</button><span>{{ page }}</span><button class="text-button" :disabled="!more || loading" @click="movePage(page + 1)">下一页</button></div>
    <div v-if="selected" class="info-box">
      <div><strong>{{ selected.name }}</strong><p>{{ docStatusLabel[selected.status] }} · {{ selected.progress }}%</p>
        <p v-if="selected.status === 'failed'">可检查原件，删除后重新导入。</p>
        <small>文档编号 {{ selected.document_id }}</small>
        <p v-if="downloadError" role="alert">{{ downloadError }}</p>
      </div>
      <div v-if="selected.status !== 'deleting'" class="rag-doc-actions">
        <button class="text-button" @click="downloadOriginal(selected)">下载原件</button>
        <template v-if="library.is_owner">
        <button v-if="['pending', 'processing'].includes(selected.status)" class="text-button" @click="confirming = { row: selected, cancel: true }; mutationError = ''">取消导入</button>
        <button class="text-button danger-text" @click="confirming = { row: selected, cancel: false }; mutationError = ''">删除</button>
        </template>
      </div>
    </div>
  </section>
  <AppDialog v-if="uploadOpen" class="axis-workspace-dialog" title="导入文档" :busy="uploading" @close="uploadOpen = false">
    <form class="rag-doc-form" @submit.prevent="submit">
      <label for="rag-file">原件</label><input id="rag-file" type="file" @dragover.prevent @drop.prevent="dropOriginal" :accept="ragUploadAccept" :disabled="uploading || !!admission" @change="chosen"/>
      <label for="rag-doc-name">文档名称</label><input id="rag-doc-name" v-model="name" :disabled="uploading || !!admission"/>
      <p v-if="phase" role="status">{{ phase }}。任务受理后将在文档列表显示处理进度。</p>
      <p v-if="uploadError" class="error-box" role="alert">{{ uploadError }}</p>
      <div class="rag-doc-actions"><button class="primary-button" :disabled="!file || uploading" type="submit">{{ admission ? '继续受理' : '开始导入' }}</button>
      <button v-if="uploading" type="button" class="secondary-button" @click="uploadRequest?.abort()">停止等待</button></div>
    </form>
  </AppDialog>
  <AppDialog v-if="confirming" class="axis-workspace-dialog" :title="confirming.cancel ? '取消文档导入' : '删除文档'" :busy="mutating" @close="confirming = undefined">
    <p>{{ confirming.row.name }}</p><p v-if="!confirming.cancel">删除后文档退出检索，实际清理由后端完成。</p>
    <p v-if="mutationError" class="error-box" role="alert">{{ mutationError }}</p>
    <button type="button" class="primary-button" :disabled="mutating" @click="applyMutation">确认</button>
  </AppDialog>
</template>

<style scoped>
.rag-documents { margin-top: 18px; }
.rag-documents .list-top { padding-left: 0; }
.rag-doc-actions { display: flex; align-items: center; flex-wrap: wrap; gap: 8px; }
.rag-doc-form { display: grid; gap: 10px; }
progress { width: min(90px, 20vw); }
</style>
