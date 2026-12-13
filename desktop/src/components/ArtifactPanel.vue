<script setup lang="ts">
import { computed, onMounted, onScopeDispose, ref } from 'vue'
import { X } from 'lucide-vue-next'
import ArtifactCard from './ArtifactCard.vue'
import { api, ApiError, errorMessage, isAborted } from '../lib/api'
import type { ArtifactSummary, TemporaryFile, TemporaryRun } from '../lib/types'
import type { ArtifactFile } from '../../desktop/shared/bridge'

const props = defineProps<{ initialAssetId?: string }>()
const emit = defineEmits<{ close: [] }>()
const tab = ref<'artifacts' | 'temporary'>('artifacts')
const items = ref<ArtifactSummary[]>([])
const runs = ref<TemporaryRun[]>([])
const files = ref<TemporaryFile[]>([])
const truncatedFiles = ref(false)
const nextArtifact = ref<string | null>(null)
const nextRun = ref<number | null>(null)
const selectedRun = ref<number>()
const item = ref<ArtifactSummary>()
const notice = ref('')
const busy = ref(false)
const op = ref('')
const discard = ref<string>()
const publicationIds = new Map<string, string>()
let controller = new AbortController()
const actions = new AbortController()
const canSave = computed(() => !!window.axis?.artifacts)

function begin() {
  controller.abort()
  controller = new AbortController()
  notice.value = ''
  busy.value = true
  return controller.signal
}
function finish(signal: AbortSignal) { if (!signal.aborted) busy.value = false }
function report(cause: unknown, signal: AbortSignal) {
  if (!signal.aborted && !isAborted(cause)) {
    notice.value = cause instanceof ApiError && cause.status === 404 ? '文件或成果已过期、已删除或不可访问。' : errorMessage(cause)
  }
}

async function loadLibrary(kind: typeof tab.value, more = false) {
  const signal = begin()
  tab.value = kind
  item.value = undefined
  selectedRun.value = undefined
  files.value = []
  try {
    if (kind === 'artifacts') {
      const result = await api.artifacts(signal, more ? nextArtifact.value ?? undefined : undefined)
      if (!signal.aborted) {
        items.value = [...(more ? items.value : []), ...result.items].slice(0, 200)
        nextArtifact.value = result.next_cursor
      }
    } else {
      const result = await api.temporaryRuns(signal, more ? nextRun.value ?? undefined : undefined)
      if (!signal.aborted) {
        runs.value = [...(more ? runs.value : []), ...result.runs].slice(0, 200)
        nextRun.value = result.next_cursor
      }
    }
  } catch (cause) { report(cause, signal) }
  finally { finish(signal) }
}

async function selectRun(id: number) {
  const signal = begin()
  tab.value = 'temporary'
  item.value = undefined
  selectedRun.value = id
  files.value = []
  discard.value = undefined
  try {
    const result = await api.temporaryRunFiles(id, signal)
    if (!signal.aborted) { files.value = result.entries; truncatedFiles.value = result.truncated }
  } catch (cause) { report(cause, signal) }
  finally { finish(signal) }
}

async function selectArtifact(id: string) {
  const signal = begin()
  item.value = undefined
  tab.value = 'artifacts'
  selectedRun.value = undefined
  try {
    const metadata = await api.artifact(id, signal)
    signal.throwIfAborted()
    item.value = metadata
  } catch (cause) { report(cause, signal) }
  finally { finish(signal) }
}

async function save(file: ArtifactFile, filename: string) {
  if (!window.axis?.artifacts || op.value) return
  op.value = 'save'
  notice.value = ''
  try {
    if (await window.axis.artifacts.save(file, filename)) notice.value = '已校验并保存原件。'
  } catch (cause) {
    notice.value = errorMessage(cause).replace(/^Error invoking remote method '[^']+': (?:Error: )?/, '')
  } finally { op.value = '' }
}
function basename(path: string) { return path.split('/').at(-1) ?? 'artifact' }
async function publish(file: TemporaryFile) {
  const runId = selectedRun.value
  if (!runId || op.value) return
  op.value = file.path
  notice.value = ''
  try {
    const key = `${runId}:${file.path}`
    const id = publicationIds.get(key) ?? crypto.randomUUID()
    publicationIds.set(key, id)
    const result = await api.publishTemporary(runId, file.path, basename(file.path), id, actions.signal)
    await selectArtifact(result.artifact_id)
  } catch (cause) { report(cause, actions.signal) }
  finally { op.value = '' }
}
async function discardFile(file: TemporaryFile) {
  const runId = selectedRun.value
  if (!runId || op.value) return
  op.value = file.path
  try {
    await api.discardTemporary(runId, file.path, actions.signal)
    await selectRun(runId)
  } catch (cause) { report(cause, actions.signal) }
  finally { op.value = ''; discard.value = undefined }
}

onMounted(() => {
  if (props.initialAssetId) void selectArtifact(props.initialAssetId)
  else void loadLibrary('artifacts')
})
onScopeDispose(() => { controller.abort(); actions.abort() })
</script>

<template>
  <aside class="axis-detail-panel artifact-panel" aria-label="产物列表">
    <header><h2>{{ item ? '正式产物' : '我的产物' }}</h2><button class="icon-button" aria-label="关闭产物面板" @click="emit('close')"><X :size="18"/></button></header>
    <nav aria-label="产物类别">
      <button class="text-button" :aria-pressed="tab === 'artifacts'" :disabled="!!op" @click="loadLibrary('artifacts')">正式产物</button>
      <button class="text-button" :aria-pressed="tab === 'temporary'" :disabled="!!op" @click="loadLibrary('temporary')">历史未发布成果</button>
    </nav>
    <p v-if="busy" role="status">正在读取…</p>
    <section v-if="item">
      <ArtifactCard detailed :item="item"/>
    </section>
    <section v-else-if="tab === 'artifacts' && !busy">
      <ArtifactCard detailed v-for="entry in items" :key="entry.artifact_id" :item="entry"/>
      <p v-if="!items.length && !notice">暂无可访问的正式产物。</p>
      <button v-if="nextArtifact && items.length < 200" class="text-button" @click="loadLibrary('artifacts', true)">更多产物</button>
    </section>
    <section v-else-if="tab === 'temporary' && selectedRun">
      <h3>任务 {{ selectedRun }} 的保留成果</h3>
      <p>这里保留的是工作区副本，正式交付记录见「正式产物」。</p>
      <p v-if="!files.length && !notice && !busy">没有可访问的保留文件。</p>
      <p v-if="truncatedFiles && files.length">列表已截断。</p>
      <ul>
        <li v-for="file in files" :key="file.path">
          <strong>{{ basename(file.path) }}</strong> <small>{{ file.size.toLocaleString() }} 字节</small>
          <div class="file-actions">
            <button v-if="canSave" class="text-button" :disabled="!!op" @click="save({ runId: selectedRun, path: file.path }, basename(file.path))">保存原件</button>
            <button class="text-button" :disabled="!!op" @click="publish(file)">发布</button>
            <button v-if="discard !== file.path" class="text-button" :disabled="!!op" @click="discard = file.path">放弃</button>
            <template v-else>
              <button class="text-button" :disabled="!!op" @click="discardFile(file)">确认放弃该文件</button>
              <button class="text-button" :disabled="!!op" @click="discard = undefined">取消</button>
            </template>
          </div>
        </li>
      </ul>
    </section>
    <section v-else-if="tab === 'temporary' && !busy">
      <p v-if="!runs.length && !notice">暂无有效保留的未发布成果。</p>
      <ul><li v-for="run in runs" :key="run.run_id"><button class="text-button" @click="selectRun(run.run_id)">任务 {{ run.run_id }}</button> <small>保留至 {{ new Date(run.expires_at).toLocaleString() }}</small></li></ul>
      <button v-if="nextRun && runs.length < 200" class="text-button" @click="loadLibrary('temporary', true)">更多保留任务</button>
    </section>
    <p v-if="op" role="status">正在处理文件…</p>
    <p v-if="notice" role="status">{{ notice }}</p>
  </aside>
</template>

<style scoped>
.artifact-panel { width: clamp(280px, 32vw, 480px); }
.artifact-panel nav { display: flex; gap: 3px; padding: 3px; background: var(--axis-hover); border-radius: 10px; }
.artifact-panel nav button { flex: 1 0 auto; font-size: 12px; }
.artifact-panel nav button[aria-pressed='true'] { background: var(--axis-bg); color: var(--axis-text); box-shadow: 0 1px 3px #0001; }
.file-actions { display: flex; flex-wrap: wrap; gap: 6px; align-items: center; }
</style>
