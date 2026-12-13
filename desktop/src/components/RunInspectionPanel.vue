<script setup lang="ts">
import ArtifactCard from './ArtifactCard.vue'
import { computed, onMounted, onScopeDispose, ref, watch } from 'vue'
import { X } from 'lucide-vue-next'
import { api, errorMessage, isAborted } from '../lib/api'
import { harnessToolName, runLabel } from '../lib/runPresentation'
import type { RunInspection, RunLog } from '../lib/types'

const props = defineProps<{ conversationId: number; runId: number; live?: RunInspection }>()
const emit = defineEmits<{ close: []; historyExpired: [rootRunId: number]; artifact: [assetId: string] }>()
const selection = ref(props.runId)
const snapshot = ref<RunInspection>()
const root = ref<RunInspection>()
const older = ref<RunLog[]>([])
const olderCursor = ref<number | null>()
const error = ref('')
const busy = ref(false)
const abort = new AbortController()
let revision = 0
let request = 0
const observation = computed(() => snapshot.value?.observation)
const stats = computed(() => observation.value?.statistics)
const checkingExecution = computed(() => observation.value?.execution_reconciliation_required === true)
const formalPlan = computed(() => snapshot.value?.history_available && snapshot.value.planning_completed ? snapshot.value.todos : [])
const completed = computed(() => formalPlan.value.filter(item => item.status === 'completed').length)
const loadCursor = computed(() => olderCursor.value === undefined ? observation.value?.logs?.next_cursor : olderCursor.value)
const logs = computed(() => {
  const latest = observation.value?.logs?.items ?? []
  if (!snapshot.value?.history_available) return []
  const unique = new Map([...latest, ...older.value].map(row => [row.seq, row]))
  return [...unique.values()].sort((a, b) => b.seq - a.seq).slice(0, 200)
})
const now = ref(Date.now())
const timer = setInterval(() => { now.value = Date.now() }, 1000)
onScopeDispose(() => { clearInterval(timer); abort.abort() })
function duration(seconds: number) {
  return `${Math.floor(seconds / 60)} 分 ${Math.floor(seconds % 60)} 秒`
}
const elapsed = computed(() => {
  const info = observation.value
  if (!info || checkingExecution.value) return ''
  const seconds = Math.max(0, Math.floor(((info.finished_at ? Date.parse(info.finished_at) : now.value) - Date.parse(info.created_at)) / 1000))
  return duration(seconds)
})

function logText(row: RunLog) {
  const labels: Record<string, string> = {
    'run.accepted': '任务已受理', 'run.started': '开始执行', 'run.waiting': '等待外部结果',
    'run.paused': '任务已暂停', 'run.completed': '任务已完成', 'run.failed': '任务执行失败',
    'run.cancelled': '任务已取消', 'run.timed_out': '任务已超时', 'todo.updated': '正式待办已更新',
    'approval.required': '等待审批', 'approval.consumed': '审批决定已处理',
    'approval.invalidated': '审批已失效', 'model.started': '开始模型调用', 'model.completed': '模型调用结束',
    'artifact.published': '正式产物已发布', 'model.failed': '模型调用失败',
  }
  const toolStates: Record<string, string> = { started: '开始', completed: '已完成', failed: '失败', denied: '已拒绝', unknown: '待核查', not_started: '未开始' }
  if (row.event_type.startsWith('tool.')) {
    return `${harnessToolName(row.operation ?? undefined, row.action)} · ${toolStates[row.event_type.slice(5)] ?? '状态更新'}`
  }
  return labels[row.event_type] ?? '运行记录已更新'
}

async function inspect(runId: number, before?: number) {
  const id = ++request
  const initialRevision = revision
  busy.value = true
  error.value = ''
  try {
    const result = await api.inspectRun(props.conversationId, runId, abort.signal, before)
    if (selection.value !== runId || request !== id) return
    if (!result.history_available) emit('historyExpired', result.root_run_id)
    if (before === undefined || !result.history_available) {
      if (revision === initialRevision || runId !== props.runId) {
        snapshot.value = result
        if (runId === props.runId) root.value = result
      }
    } else if (result.observation?.logs) {
      older.value = [...older.value, ...result.observation.logs.items].slice(0, 180)
      olderCursor.value = result.observation.logs.next_cursor
    }
  } catch (cause) {
    if (!isAborted(cause) && selection.value === runId && request === id) error.value = errorMessage(cause)
  } finally {
    if (selection.value === runId && request === id) busy.value = false
  }
}

function select(runId: number) {
  selection.value = runId
  older.value = []
  olderCursor.value = undefined
  snapshot.value = runId === props.runId ? root.value : undefined
  void inspect(runId)
}
watch(() => props.live, live => {
  if (live?.run_id !== props.runId) return
  revision++
  root.value = live
  if (selection.value === props.runId) snapshot.value = live
  else if (!busy.value) void inspect(selection.value)
})
onMounted(() => { void inspect(props.runId) })
</script>

<template>
  <aside class="axis-detail-panel inspection" aria-label="运行详情">
    <header><h2>运行详情</h2><button class="icon-button" aria-label="关闭运行详情" @click="emit('close')"><X :size="18"/></button></header>
    <button v-if="selection !== runId" class="text-button" @click="select(runId)">返回主任务</button>
    <p v-if="error" role="alert">{{ error }}</p>
    <p v-else-if="!snapshot && busy" role="status">正在读取运行详情…</p>
    <template v-if="snapshot">
      <section aria-label="任务状态">
        <strong>{{ checkingExecution ? '执行结果待核查' : runLabel(snapshot.data.status) }}</strong>
        <p v-if="observation?.error_code">原因代码：<code>{{ observation.error_code }}</code></p>
        <p v-if="observation?.result_completeness === 'partial'">已保存部分结果。</p>
        <p v-if="elapsed">总历时（含等待）{{ elapsed }}</p>
        <p v-if="observation">有效执行时长（已结算）{{ stats?.effective_execution_seconds == null ? '不可用' : duration(stats.effective_execution_seconds) }}</p>
        <ul v-if="stats?.active.length" aria-label="当前执行节点">
          <li v-for="item in stats.active" :key="item.execution_id">{{ item.kind === 'model' ? '模型调用' : `工具执行 · ${harnessToolName(item.operation)}` }} <small v-if="item.run_id !== selection">子任务 {{ item.run_id }}</small></li>
        </ul>
        <p v-else-if="!checkingExecution && snapshot.data.status === 'running'">当前执行节点不可用。</p>
        <p v-if="!snapshot.history_available">待办、审批及详细运行日志已过期。</p>
        <p v-else-if="!checkingExecution && snapshot.data.status === 'running' && snapshot.temporary_output === 'unavailable'">实时片段当前不可用。</p>
      </section>
      <section v-if="formalPlan.length">
        <h3>正式待办</h3>
        <p>{{ completed }} / {{ formalPlan.length }} 项 · {{ Math.round(100 * completed / formalPlan.length) }}% 清单完成</p>
        <ul><li v-for="item in formalPlan" :key="item.id">{{ item.content }} <small>{{ item.status === 'completed' ? '完成' : item.status === 'in_progress' ? '执行中' : '待处理' }}</small></li></ul>
      </section>
      <section v-if="stats">
        <h3>运行统计</h3>
        <dl>
          <dt>工具执行次数</dt><dd>{{ stats.tool_attempts }}</dd>
          <template v-if="stats.model_attempts !== undefined"><dt>模型调用次数</dt><dd>{{ stats.model_attempts }}</dd></template>
          <dt>失败执行数</dt><dd>{{ stats.errors }}</dd>
          <dt>重试次数</dt><dd>{{ stats.retries }}</dd>
          <dt>正式产物</dt><dd>{{ stats.published_artifacts ?? '不可用' }}</dd>
          <dt>实际输入 / 输出 Token</dt><dd>{{ stats.input_tokens ?? '—' }} / {{ stats.output_tokens ?? '—' }}</dd>
          <template v-if="stats.estimated_tokens !== null"><dt>无实际用量的保守计入</dt><dd>{{ stats.estimated_tokens }}</dd></template>
          <template v-if="stats.reserved_tokens !== null"><dt>运行中预留 Token</dt><dd>{{ stats.reserved_tokens }}</dd></template>
        </dl>

      </section>
      <section v-if="observation?.checks" aria-label="检查证据">
        <h3>检查证据</h3>
        <ul v-if="observation.checks.length">
          <li v-for="check in observation.checks" :key="`${check.name}:${check.artifact_id ?? ''}`">
            <strong>{{ check.name }}</strong> · {{ check.required ? '必要' : '可选' }} · 已执行 · {{ check.result === 'passed' ? '通过' : check.result === 'failed' ? '失败' : '不完整' }}
            <p>{{ check.source === 'run_checkpoint' ? '运行检查记录' : check.source === 'verified_asset' ? '资产核验记录' : '工具执行记录' }}<template v-if="check.filename"> · {{ check.filename }}</template></p>
            <code v-if="check.sha256">{{ check.sha256 }}</code>
            <p v-if="check.reason">{{ check.reason }}</p>
          </li>
        </ul>
        <p v-else>当前无可查证的检查记录。</p>
        <p>用户要求及可选检查以实际执行证据为准。未登记的检查结果不可用。</p>
      </section>
      <section v-if="observation?.artifacts?.length">
        <h3>正式产物</h3>
        <ArtifactCard detailed v-for="artifact in observation.artifacts" :key="artifact.artifact_id" :item="artifact"/>
      </section>
      <section v-if="snapshot.subagents?.length">
        <h3>子任务</h3>
        <ul><li v-for="child in snapshot.subagents" :key="child.run_id"><button class="text-button" @click="select(Number(child.run_id))">{{ child.name }}</button> <small>{{ runLabel(child.status) }}</small></li></ul>
      </section>
      <section v-if="observation?.logs">
        <h3>运行日志</h3>
        <p v-if="!logs.length">暂无可靠事件。</p>
        <ul><li v-for="row in logs" :key="row.seq"><small>{{ new Date(row.timestamp).toLocaleTimeString() }}</small> {{ logText(row) }}</li></ul>
        <button v-if="loadCursor != null && logs.length < 200" class="text-button" :disabled="busy" @click="inspect(selection, loadCursor)">查看更早日志</button>
      </section>
      <section v-if="observation">
        <h3>运行配置</h3>
        <dl>
          <dt>模型</dt><dd>{{ observation.model_id }}</dd>
          <dt>规划</dt><dd>{{ observation.planning_mode === 'required' ? '必须规划' : observation.planning_mode === 'auto' ? '自动' : '不可用' }}</dd>
          <template v-if="observation.limits"><dt>工具次数上限</dt><dd>{{ observation.limits.tools }}</dd><dt>Token 上限</dt><dd>{{ observation.limits.tokens.toLocaleString() }}</dd></template>
        </dl>
      </section>
    </template>
    <button class="text-button" :disabled="busy" @click="inspect(selection)">刷新详情</button>
  </aside>
</template>

<style scoped>
.inspection dl { display: grid; grid-template-columns: minmax(0, 1fr) minmax(0, auto); gap: 7px 11px; }
.inspection dt { color: var(--axis-muted); }
.inspection dd { text-align: end; font-variant-numeric: tabular-nums; }
.inspection section:first-of-type { padding-top: 5px; }
</style>
