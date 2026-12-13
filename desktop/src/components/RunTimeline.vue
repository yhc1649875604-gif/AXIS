<script setup lang="ts">
import { computed, onScopeDispose, ref } from 'vue'
import { ChevronRight, CircleCheck, CircleAlert, LoaderCircle, Ellipsis, FileSearch, Pause } from 'lucide-vue-next'
import { api } from '../lib/api'
import { groupActivity, mergeActivity, toolProgressLabel, type ToolProgress } from '../lib/toolProgress'
import { runFailureMessage } from '../lib/runPresentation'
import type { ChatMessage, RunInspection } from '../lib/types'
const props = defineProps<{
  conversationId: number; message: ChatMessage; active: boolean; status: string; notice?: string
  inspection?: RunInspection; activity: readonly ToolProgress[]; checking: boolean
  checkBusy?: boolean; desktopCheck?: boolean
}>()
const emit = defineEmits<{ inspect: [id: number]; reconcile: [] }>()
const expanded = ref<boolean>()
const local = ref<RunInspection>()
const loading = ref(false)
const error = ref(false)
const controller = new AbortController()
onScopeDispose(() => controller.abort())
const snapshot = computed(() => props.inspection ?? local.value)
const rows = computed(() => {
  if (snapshot.value?.history_available === false) return []
  return groupActivity(mergeActivity(props.activity, snapshot.value?.observation?.logs?.items ?? []))
})
const count = computed(() => props.message.toolCount ?? snapshot.value?.observation?.statistics?.tool_attempts)
const hasSteps = computed(() => !!(count.value || rows.value.length))
const open = computed(() => expanded.value ?? props.active)
const problem = computed(() => {
  const m = props.message
  if (props.active || !m.runStatus || (!m.failed && m.resultCompleteness !== 'partial' && !['timed_out','interrupted','failed','cancelled'].includes(m.runStatus))) return ''
  if ((m.errorCode === 'tool_result_incomplete' || m.errorCode === 'folder_not_authorized') && rows.value.some(row => row.createdLocalFile)) {
    return '这次任务已在本机创建文件，但部分操作未能确认。请先核对文件变更，不要重复提交。'
  }
  if (m.errorCode === 'tool_result_incomplete') {
    const issue = [...rows.value].reverse().find(row => row.status !== 'completed' && row.status !== 'note' && row.status !== 'running')
    if (issue) return `${m.resultCompleteness === 'partial' ? '部分完成 · ' : ''}${issue.name}：${toolProgressLabel(issue)}。请先核对实际结果。`
  }
  return runFailureMessage(m.runStatus, m.errorCode, m.resultCompleteness === 'partial')
})
const summary = computed(() => {
  if (props.active && props.status === '等待执行' && snapshot.value?.observation?.worker_missing) return '未检测到执行服务，任务仍在等待。'
  if (props.active) return props.status
  const value = props.message.elapsed
  const time = value == null ? '' : value < 1 ? '不到 1 秒' : value < 60 ? `${value} 秒` : `${Math.floor(value/60)} 分 ${value%60} 秒`
  return [time && `用时 ${time}`, count.value ? `${count.value} 次操作` : '工作过程'].filter(Boolean).join(' · ')
})
async function toggle() {
  expanded.value = !open.value
  if (!expanded.value || snapshot.value || loading.value || !props.message.runId) return
  loading.value = true; error.value = false
  try { local.value = await api.inspectRun(props.conversationId, props.message.runId, controller.signal) }
  catch { error.value = true }
  finally { loading.value = false }
}
</script>
<template>
  <section v-if="message.runId && (active || hasSteps || problem)" class="run-timeline">
    <div v-if="active || hasSteps" class="timeline-heading">
      <button type="button" :aria-expanded="hasSteps ? open : undefined" @click="hasSteps ? toggle() : emit('inspect',message.runId)">
        <LoaderCircle v-if="active && !checking && ['正在执行','等待执行'].includes(status)" class="spinning" :size="14"/>
        <Pause v-else-if="active && message.runStatus === 'paused'" :size="14"/>
        {{ summary }} <ChevronRight v-if="hasSteps" :class="{opened: open}" :size="14"/>
      </button>
      <button v-if="!problem && !checking" type="button" class="icon-button" title="查看运行详情" aria-label="查看运行详情" @click="emit('inspect', message.runId)"><Ellipsis :size="16"/></button>
    </div>
    <div v-if="open" class="timeline-rows">
      <p v-if="loading || error || snapshot?.history_available === false">{{ loading ? '正在读取记录…' : error ? '暂时无法读取记录' : '过程记录已过期，聊天内容仍保留。' }}</p>
      <template v-for="row in rows" :key="row.id">
        <p v-if="row.status === 'note'" class="work-note">{{ row.name }}</p>
        <div v-else class="activity-row">
          <CircleCheck v-if="row.status === 'completed' && row.code !== 'command_nonzero' && row.code !== 'folder_not_authorized'" :size="14"/>
          <LoaderCircle v-else-if="row.status === 'running' && active && !checking" :size="14" class="spinning"/>
          <CircleAlert v-else :size="14"/>
          <span>{{ row.name }}{{ row.count > 1 ? ` × ${row.count}` : '' }}</span>
          <small>{{ row.status === 'running' && (!active || checking) ? '结果未确认' : toolProgressLabel(row) }}</small>
        </div>
      </template>
      <button v-if="snapshot?.observation?.logs?.next_cursor" type="button" class="text-button" @click="emit('inspect',message.runId)">查看完整记录</button>
      <p v-if="snapshot?.subagents?.length">子任务：{{ snapshot.subagents.map(item => item.name).join('、') }}</p>
    </div>
    <p v-if="active && notice && !checking" role="status">{{ notice }}</p>
    <div v-if="active && checking" class="result-note" role="status">
      <span>{{ notice }}</span>
      <button type="button" class="text-button" :disabled="checkBusy" @click="emit('reconcile')">
        <LoaderCircle v-if="checkBusy" class="spinning" :size="14"/>{{ checkBusy ? '正在核实…' : desktopCheck ? '核实本机记录' : '检查任务状态' }}
      </button>
      <button type="button" class="text-button" @click="emit('inspect',message.runId)">查看详情</button>
    </div>
    <div v-else-if="problem" class="result-note" role="status">
      <CircleAlert :size="15"/><span>{{ problem }}</span>
      <button type="button" class="text-button" @click="emit('inspect', message.runId)"><FileSearch :size="14"/>查看详情</button>
    </div>
  </section>
</template>
<style scoped>
.run-timeline { margin: 8px 0 15px; color: var(--axis-muted); font-size: 13px; overflow-wrap: anywhere; }
.timeline-heading, .timeline-heading button, .activity-row, .result-note { display:flex; align-items:center; gap:7px; }
.timeline-heading button:first-child { padding: 4px 0; }
.timeline-heading button:hover { color: var(--axis-text); }
.opened { transform:rotate(90deg); }
.timeline-rows { display:grid; gap:7px; }
.work-note { color:var(--axis-text); font-size:15px; line-height:1.65; margin-block:8px; }
.activity-row small { font-size:12px; }
.result-note { margin-top:6px; color:var(--axis-secondary); flex-wrap:wrap; }
.result-note span { min-width:0; }
.result-note button { font-size:12px; }
</style>
