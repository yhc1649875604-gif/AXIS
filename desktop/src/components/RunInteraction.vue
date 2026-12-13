<script setup lang="ts">
import { computed, ref } from 'vue'
import { CheckCircle2, ListChecks, MessageCircleQuestion, ShieldCheck } from 'lucide-vue-next'
import { approvalLabel, operationPresentation } from '../lib/runPresentation'
import { api, errorMessage } from '../lib/api'
import type { InteractionDecision, InteractionResponse, RunApproval, RunTodo } from '../lib/types'
const props = defineProps<{ conversationId: number; approval: RunApproval; active: boolean }>()
const emit = defineEmits<{ resolved: [approval: RunApproval]; viewPlan: [] }>()
const input = ref('')
const reason = ref('')
const editing = ref(false)
const candidates = computed(() => current.value.decision_payload?.todos ?? (Array.isArray(props.approval.payload.candidate) ? props.approval.payload.candidate as RunTodo[] : []))
const draft = ref<RunTodo[]>([])
const busy = ref(false)
const localError = ref('')
const received = ref<RunApproval>()
let lastRequest: InteractionResponse | undefined
const current = computed(() => received.value && props.approval.status === 'pending' ? received.value : props.approval)
const operation = computed(() => operationPresentation(props.approval.payload))
function edit() { draft.value = candidates.value.map(todo => ({ ...todo })); editing.value = true }
async function respond(decision: InteractionDecision) {
  if (!props.active || current.value.status !== 'pending' || busy.value) return
  const data: InteractionResponse = { response_id: '', request_hash: props.approval.request_hash, decision }
  if (decision === 'provide_input') { if (!input.value.trim()) return; data.text = input.value.trim() }
  if (decision === 'amend_and_approve') { if (!draft.value.length || draft.value.some(todo => !todo.content.trim())) return; data.todos = draft.value.map(todo => ({ ...todo })) }
  if ((decision === 'reject' || decision === 'replan') && reason.value.trim()) data.reason = reason.value.trim()
  if (lastRequest && JSON.stringify({ ...lastRequest, response_id: '' }) === JSON.stringify(data)) data.response_id = lastRequest.response_id
  else data.response_id = crypto.randomUUID()
  lastRequest = data
  busy.value = true
  localError.value = ''
  try {
    received.value = await api.respondToApproval(props.conversationId, props.approval.run_id, props.approval.id, data)
    emit('resolved', received.value)
  }
  catch (cause) { localError.value = errorMessage(cause) }
  finally { busy.value = false }
}
</script>
<template>
  <article class="run-interaction" :class="{ resolved: current.status !== 'pending' }" :aria-label="approval.kind === 'input' ? '补充输入' : '人工审核'">
    <header class="interaction-header">
      <div class="interaction-title">
        <MessageCircleQuestion v-if="approval.kind === 'input'" :size="19"/>
        <ListChecks v-else-if="approval.kind === 'plan'" :size="19"/>
        <ShieldCheck v-else :size="19"/>
        <strong>{{ approval.kind === 'input' ? 'Agent 需要补充信息' : approval.kind === 'plan' ? '确认执行计划' : '确认操作' }}</strong>
      </div>
      <slot v-if="current.status === 'pending'" name="stop"/>
      <span v-else class="interaction-status" :class="{ success: current.status === 'approved' || current.status === 'provided' }"><CheckCircle2 v-if="current.consumed" :size="14"/>{{ approvalLabel(current) }}</span>
    </header>
    <div class="interaction-content">
      <template v-if="approval.kind === 'plan'">
        <p class="interaction-context">{{ candidates.length }} 项任务。<button type="button" class="text-button" @click="emit('viewPlan')">查看完整计划</button></p>
      </template>
      <p v-else-if="approval.kind === 'input'" class="interaction-question">{{ approval.payload.question }}</p>
      <div v-else class="operation-details">
        <strong>{{ operation.title }}</strong>
        <dl v-if="operation.rows.length"><template v-for="row in operation.rows" :key="row.label"><dt>{{ row.label }}</dt><dd>{{ row.value }}</dd></template></dl>
        <details class="interaction-reason"><summary>查看完整参数和校验信息</summary><pre>{{ JSON.stringify(approval.payload, null, 2) }}</pre></details>
      </div>
      <p v-if="approval.kind === 'operation' && operation.impact" class="interaction-context">{{ operation.impact }}</p>
      <p v-if="current.decision_reason" class="interaction-context">你的说明：{{ current.decision_reason }}</p>
      <template v-if="active && current.status === 'pending'">
        <form v-if="approval.kind === 'input'" @submit.prevent="respond('provide_input')" class="interaction-form">
          <div v-if="approval.payload.purpose === 'file_collision'" class="interaction-actions" role="group" aria-label="选择文件处理方式">
            <button v-for="choice in ['保留原件', '另存为', '申请覆盖']" :key="choice" type="button" class="secondary-button" :disabled="busy" @click="input = choice === '另存为' ? '另存为：' : choice">{{ choice }}</button>
          </div>
          <label class="sr-only" :for="`input-${approval.id}`">补充给当前任务的信息</label>
          <textarea :id="`input-${approval.id}`" v-model="input" maxlength="20000" placeholder="输入你的回答…" aria-label="补充输入" :disabled="busy"/>
          <div class="interaction-actions">
            <slot v-if="approval.payload.purpose !== 'file_collision'" name="input-action" :busy="busy"/>
            <button type="submit" class="primary-button"  :disabled="busy || !input.trim() || input.trim() === '另存为：'">{{ busy ? '提交中…' : '提交补充信息' }}</button>
          </div>
        </form>
        <template v-else>
          <div v-if="editing && approval.kind === 'plan'" class="interaction-form">
            <div class="plan-editor"><label v-for="(todo, index) in draft" :key="todo.id" class="interaction-label">任务 {{ index + 1 }}<textarea v-model="todo.content" :disabled="busy"/></label></div>
            <div class="interaction-actions"><button class="primary-button" :disabled="busy || draft.some(todo => !todo.content.trim())" @click="respond('amend_and_approve')">确认修改并执行</button><button class="secondary-button" :disabled="busy" @click="editing = false">返回</button></div>
          </div>
          <div v-else class="interaction-form">
            <div class="interaction-actions">
              <button class="primary-button" :disabled="busy" @click="respond('approve')">{{ busy ? '提交中…' : '批准并执行' }}</button>
              <button v-if="approval.kind === 'plan'" class="secondary-button" :disabled="busy" @click="edit">修改后批准</button>
              <button class="secondary-button" :disabled="busy" @click="respond('reject')">拒绝</button>
              <button v-if="approval.kind === 'plan'" class="text-button" :disabled="busy" @click="respond('replan')">重新规划</button>
            </div>
            <details class="interaction-reason"><summary>补充拒绝或重规划原因（可选）</summary><input v-model="reason" maxlength="512" aria-label="拒绝或重规划原因" placeholder="说明你的要求" :disabled="busy"/></details>
          </div>
        </template>
      </template>
      <p v-if="localError" class="interaction-error" role="alert">{{ localError }}</p>
    </div>
  </article>
</template>
<style scoped>
.run-interaction { display: flex; flex-direction: column; min-width: 0; min-height: 0; margin: 0; border: 1px solid var(--axis-line); border-radius: 18px; background: var(--axis-composer); color: var(--axis-text); overflow-wrap: anywhere; }
.run-interaction.resolved { background: transparent; border-color: var(--axis-line); }
.interaction-header { display: flex; flex-wrap: wrap; align-items: center; justify-content: space-between; gap: 10px; padding: 10px 14px; }
.interaction-title { display: flex; align-items: center; gap: 9px; font-size: 14px; }
.interaction-title svg { color: var(--axis-secondary); flex: none; }
.interaction-status { display: inline-flex; align-items: center; gap: 5px; font-size: 12px; color: var(--axis-muted); }
.interaction-status.success { color: var(--axis-success); }
.interaction-content { min-height: 0; padding: 0 14px 12px; display: flex; flex-direction: column; gap: 10px; overflow: auto; }
.interaction-context { color: var(--axis-secondary); white-space: pre-wrap; }
.interaction-question { max-height: 20dvh; overflow: auto; font-size: 15px; white-space: pre-wrap; }
.plan-editor { max-height: 23dvh; overflow-y: auto; display: grid; gap: 10px; }
.interaction-form { display: grid; flex: none; gap: 8px; }
.interaction-label { color: var(--axis-muted); font-size: 12px; }
.interaction-form textarea { display: block; width: 100%; min-height: 54px; max-height: 15dvh; resize: vertical; background: var(--axis-bg); }
.interaction-actions { display: flex; flex-wrap: wrap; gap: 8px; align-items: center; }
.interaction-actions > button[type='submit'] { margin-inline-start: auto; }
.interaction-reason { color: var(--axis-muted); }
.interaction-reason summary { cursor: pointer; font-size: 12px; }
.interaction-reason input { margin-top: 8px; }
.interaction-error { color: var(--axis-error); }
.operation-details { display: grid; gap: 6px; max-height: 30dvh; overflow: auto; }
.operation-details dl { display: grid; grid-template-columns: minmax(5rem, max-content) minmax(0, 1fr); gap: 4px 10px; margin: 3px 0; }
.operation-details dt { color: var(--axis-muted); font-size: 12px; line-height: 1.6; }
.operation-details dd, .operation-details pre { white-space: pre-wrap; overflow-wrap: anywhere; margin: 0; }
</style>
