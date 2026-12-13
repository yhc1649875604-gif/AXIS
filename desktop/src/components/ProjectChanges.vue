<script setup lang="ts">
import { computed, ref, watch } from 'vue'
import { ChevronRight, Files, RefreshCw, Undo2 } from 'lucide-vue-next'
import { diffLines } from 'diff'
import type { ProjectChange } from '../../desktop/shared/bridge'
import type { RunStatus } from '../lib/types'
import { projectDevice as device } from '../lib/projectFolder'

const props = defineProps<{ runId: number | string; status?: RunStatus }>()
const rows = ref<ProjectChange[]>([])
const error = ref('')
const busy = ref(false)
const expanded = ref(false)
const recorded = ref(0)
const confirming = ref<string | null | undefined>()
const feedback = ref<string[]>([])
const run = computed(() => String(props.runId))
const targets = computed(() => rows.value.filter(row => row.canUndo && (confirming.value === null || confirming.value === row.path)))
const differences = computed(() => rows.value.map(row => {
  const parts = row.original === null || row.current === null ? undefined : diffLines(row.original, row.current, { maxEditLength: 2048, timeout: 100 })
  const totals = parts && !row.truncated ? parts.reduce((sum,part) => {
    if (part.added) sum.added += part.count
    if (part.removed) sum.removed += part.count
    return sum
  },{added:0,removed:0}) : null
  return {...row,parts,totals}
}))
function reason(code: string) {
  const causes:Record<string,string> = {
    content_conflict:'文件内容或版本已变化，未覆盖后续修改。', project_busy:'其他任务正在使用这个文件夹，请稍后再试。',
    backup_expired:'原文件的撤销备份已过期。', authorization_changed:'文件夹授权已变更，请先核对设备授权。',
    result_unknown:'操作结果还需核实，请勿重复撤销。', storage_unavailable:'暂时无法确认本机文件状态，请先刷新核对。',
    device_denied:'当前设备未连接或授权已失效。', undo_unavailable:'没有可用的撤销记录。',
    undo_not_attempted:'前一项结果待核查，此文件暂未处理。', unsupported_file_metadata:'原有文件属性无法安全恢复。',
  }
  return causes[code] ?? '无法安全恢复，请核对本机文件和授权。'
}
function describe(row: ProjectChange) {
  return row.undone ? '已撤销' : row.unknown ? '待核查' : row.expired ? '备份已过期' : row.issue ? reason(row.issue) : row.conflict ? '版本冲突' : row.created ? '新建' : '已修改'
}
async function refresh() {
  if (!device || busy.value || !expanded.value) return
  const id = run.value
  busy.value = true; error.value = ''; confirming.value = undefined
  try { const changes = await device.changes(id); if (run.value === id) rows.value = changes }
  catch { error.value = '无法读取变更。请确认本机设备在线后刷新。' }
  finally { busy.value = false }
}
async function undo() {
  if (!device || confirming.value === undefined || busy.value || !targets.value.length) return
  busy.value = true; error.value = ''; feedback.value = []
  try {
    const results = await device.undo(run.value, confirming.value)
    feedback.value = results.map(item => `${item.path}：${item.error ? reason(item.error) : rows.value.find(r => r.path === item.path)?.created ? '已移除本次新建的文件。' : '已恢复原内容。'}`)
    if (!results.length) feedback.value = ['没有需要撤销的文件。']
  } catch (cause) {
    const msg = cause instanceof Error ? cause.message : ''
    feedback.value = [msg.includes('过期') ? reason('backup_expired') : msg.includes('待核查') ? reason('result_unknown') :
      msg.includes('设备') ? reason('device_denied') : reason(msg.match(/\b[a-z_]+$/)?.[0] ?? '')]
  } finally { busy.value = false; confirming.value = undefined }
  await refresh()
}
watch([run, () => props.status], async () => {
  if (!device) return
  const id = run.value
  const count = await device.changeCount(id).catch(() => 0)
  if (run.value !== id) return
  recorded.value = count
  await refresh()
}, { immediate:true })
</script>
<template>
  <section v-if="device && recorded" class="project-changes" aria-label="本地文件变更">
    <header>
      <button type="button" class="text-button" :aria-expanded="expanded" @click="expanded = !expanded; refresh()"><Files :size="15"/>本机文件变更 · {{ recorded }}<ChevronRight :size="14" :class="{open:expanded}"/></button>
      <template v-if="expanded">
        <button type="button" class="axis-icon-button" title="刷新变更" aria-label="刷新变更" :disabled="busy" @click="refresh"><RefreshCw :class="{spinning:busy}" :size="14"/></button>
        <button v-if="rows.some(row => row.canUndo)" class="text-button" :disabled="busy" @click="confirming = null"><Undo2 :size="14"/>撤销</button>
      </template>
    </header>
    <template v-if="expanded">
      <p v-if="error" role="alert">{{ error }}</p>
      <p v-for="line in feedback" :key="line" role="status">{{ line }}</p>
      <details v-for="row in differences" :key="row.path">
        <summary>{{ row.path }} · {{ describe(row) }} <span v-if="row.totals"><b>+{{ row.totals.added }}</b> <i>−{{ row.totals.removed }}</i></span></summary>
        <pre v-if="row.parts" class="file-diff"><span v-for="(change, index) in row.parts" :key="index" :class="{ added: change.added, removed: change.removed }">{{ change.value.replace(/^(?=.)/gm, change.added ? '+ ' : change.removed ? '− ' : '  ') }}</span></pre>
        <p v-else-if="row.original !== null && row.current !== null">差异超出显示范围。</p>
        <p v-if="row.truncated">仅显示部分内容，不统计行数。</p>
        <button v-if="row.canUndo" class="text-button" :disabled="busy" @click="confirming = row.path">撤销此文件</button>
      </details>
      <div v-if="confirming !== undefined" class="undo-confirm" role="group" aria-label="确认文件撤销">
        <p v-for="target in targets" :key="target.path">{{ target.created ? '将移除本次新建的文件' : '将恢复修改前的内容' }}：{{ target.path }}</p>
        <button class="secondary-button" :disabled="busy" @click="confirming = undefined">取消</button>
        <button class="primary-button" :disabled="busy || !targets.length" @click="undo">确认撤销</button>
      </div>
    </template>
  </section>
</template>
<style scoped>
.project-changes { margin:12px 0; padding:6px; border:1px solid var(--axis-line); border-radius:13px; background:var(--axis-field); font-size:13px; overflow-wrap:anywhere; }
header { display:flex; align-items:center; gap:6px; }
header button:first-child { margin-right:auto; }
.open { transform: rotate(90deg); }
details, p { margin:6px 9px; }
summary { cursor:pointer; }
summary span { float:right; font-variant-numeric:tabular-nums; }
b { color:var(--axis-success); font-weight:500; } i,[role=alert] { color:var(--axis-error); font-style:normal; }
.file-diff { padding:8px; overflow:auto; max-height:260px; background:var(--axis-bg); white-space:pre-wrap; border-radius:8px; }
.added { background:#15734630; } .removed { background:#a7313f35; }
.undo-confirm { border-top:1px solid var(--axis-line); margin-top:9px; padding:8px; }
.undo-confirm button { margin-inline-end:6px; }
</style>
