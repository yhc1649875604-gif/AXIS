<script setup lang="ts">
import { onBeforeUnmount, onMounted, ref } from 'vue'
import { errorMessage, isAborted, request } from '../lib/api'
import AppDialog from './AppDialog.vue'

type Memory = { key_points: string; content: string; generation: number; updated_at: string | null }
const memory = ref<Memory>()
const keyPoints = ref('')
const content = ref('')
const busy = ref(false)
const error = ref('')
const confirming = ref(false)
let pending: AbortController | undefined
function apply(value: Memory) {
  memory.value = value
  keyPoints.value = value.key_points
  content.value = value.content
}
async function load() {
  if (busy.value) return
  busy.value = true
  error.value = ''
  const controller = new AbortController()
  pending = controller
  try { apply(await request<Memory>('/api/users/me/memory', { signal: controller.signal })) }
  catch (cause) { if (!isAborted(cause)) error.value = errorMessage(cause) }
  finally { if (pending === controller) { pending = undefined; busy.value = false } }
}
async function save(clear = false) {
  if (busy.value || !memory.value) return
  busy.value = true
  error.value = ''
  const controller = new AbortController()
  pending = controller
  try {
    apply(await request<Memory>('/api/users/me/memory', {
      method: 'PUT', signal: controller.signal, body: JSON.stringify({
        key_points: clear ? '' : keyPoints.value, content: clear ? '' : content.value,
        expected_generation: memory.value.generation, expected_updated_at: memory.value.updated_at,
      }),
    }))
    confirming.value = false
  } catch (cause) { if (!isAborted(cause)) error.value = errorMessage(cause) }
  finally { if (pending === controller) { pending = undefined; busy.value = false } }
}
onMounted(load)
onBeforeUnmount(() => { pending?.abort(); pending = undefined })
</script>

<template>
  <section class="list-panel profile-card" aria-label="长期记忆" :aria-busy="busy">
    <div class="list-top"><h2>长期记忆</h2><button class="secondary-button" type="button" :disabled="busy" @click="load">刷新</button></div>
    <p>修改或清除会使旧任务的记忆使用资格失效。已发出的模型请求和已发生的操作无法撤回。</p>
    <p v-if="error" class="error-box" role="alert">{{ error }}</p>
    <template v-if="memory">
      <label for="memory-key-points">关键点</label>
      <textarea id="memory-key-points" v-model="keyPoints" rows="4" maxlength="16384" :disabled="busy"/>
      <label for="memory-content">记忆正文（Markdown）</label>
      <textarea id="memory-content" v-model="content" rows="10" maxlength="131072" :disabled="busy"/>
      <div class="page-actions">
        <button type="button" class="primary-button" :disabled="busy || (keyPoints === memory.key_points && content === memory.content)" @click="save()">保存修改</button>
        <button type="button" class="secondary-button danger-text" :disabled="busy" @click="confirming = true">清除长期记忆</button>
      </div>
    </template>
    <AppDialog v-if="confirming" title="清除长期记忆" :busy="busy" @close="confirming = false">
      <p>清空关键点及正文，旧任务不能继续使用旧记忆。原始聊天历史仍然保留。</p>
      <button type="button" class="primary-button" :disabled="busy" @click="save(true)">确认清除</button>
    </AppDialog>
  </section>
</template>

<style scoped>
label { display: block; margin: 12px 0 6px; }
textarea { display: block; background: var(--axis-bg); }
.page-actions { margin-top: 12px; }
</style>
