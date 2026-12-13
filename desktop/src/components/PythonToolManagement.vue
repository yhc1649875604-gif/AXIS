<script setup lang="ts">
import { nextTick, onBeforeUnmount, onMounted, ref } from 'vue'
import { ApiError, errorMessage, isAborted, request } from '../lib/api'

type Tool = {
  id: string
  name: string
  description: string
  input_schema: Record<string, unknown>
  dependencies?: string[]
  enabled: boolean
  validation_state: 'pending' | 'validating' | 'passed' | 'rejected'
  validation_error: string | null
  revision: number
}

const path = '/api/extensions/python-tools'
const labels = { pending: '待校验', validating: '校验中', passed: '校验通过', rejected: '校验未通过' }
const tools = ref<Tool[]>([])
const available = ref(false)
const busy = ref(false)
const error = ref('')
const editing = ref(false)
const replacement = ref<Tool>()
const deletion = ref<Tool>()
const name = ref('')
const description = ref('')
const schema = ref('')
const testInput = ref('{}')
const dependencies = ref('')
const file = ref<File>()
const nameInput = ref<HTMLInputElement>()
const fileInput = ref<HTMLInputElement>()
const controller = new AbortController()

async function perform(operation: () => Promise<void>) {
  if (busy.value) return
  busy.value = true
  error.value = ''
  try {
    await operation()
  } catch (cause) {
    if (!isAborted(cause)) error.value = errorMessage(cause)
  } finally {
    busy.value = false
  }
}

async function load() {
  try {
    tools.value = await request<Tool[]>(path, { signal: controller.signal })
    available.value = true
  } catch (cause) {
    if (!(cause instanceof ApiError && cause.status === 404)) throw cause
    available.value = false
    error.value = '当前后端暂未开放自定义工具。'
  }
}

async function edit(row?: Tool) {
  replacement.value = row
  name.value = row?.name ?? ''
  description.value = row?.description ?? ''
  schema.value = JSON.stringify(row?.input_schema ?? {
    type: 'object', properties: {}, additionalProperties: false,
  }, null, 2)
  testInput.value = '{}'
  dependencies.value = row?.dependencies?.join('\n') ?? ''
  file.value = undefined
  if (fileInput.value) fileInput.value.value = ''
  editing.value = true
  await nextTick()
  nameInput.value?.focus()
}

function jsonObject(text: string, field: string) {
  try {
    const value: unknown = JSON.parse(text)
    if (value && typeof value === 'object' && !Array.isArray(value)) return value
  } catch {
    // Show the field's validation message instead of a parser diagnostic.
  }
  throw new Error(`${field}须为有效的 JSON 对象。`)
}

async function save() {
  const document = file.value
  if (!document) return
  const target = replacement.value
  await perform(async () => {
    if (!document.name.endsWith('.py') || document.size === 0 || document.size > 65_536) {
      throw new Error('请选择不超过 64 KiB 的非空 .py 文件。')
    }
    const body = {
      name: name.value,
      description: description.value,
      input_schema: jsonObject(schema.value, '输入定义'),
      dependencies: dependencies.value.split(/\r?\n/u).map(pin => pin.trim()).filter(Boolean),
      test_input: jsonObject(testInput.value, '测试参数'),
      source: new TextDecoder('utf-8', { fatal: true }).decode(await document.arrayBuffer()),
      revision: target?.revision,
    }
    await request(target ? `${path}/${target.id}` : path, {
      method: target ? 'PUT' : 'POST', body: JSON.stringify(body), signal: controller.signal,
    }, 90_000)
    editing.value = false
    file.value = undefined
    await load()
  })
}

function toggle(row: Tool) {
  return perform(async () => {
    await request(`${path}/${row.id}`, {
      method: 'PATCH', signal: controller.signal,
      body: JSON.stringify({ revision: row.revision, enabled: !row.enabled }),
    })
    await load()
  })
}

async function remove() {
  const target = deletion.value
  if (!target) return
  await perform(async () => {
    await request(`${path}/${target.id}?revision=${target.revision}`, { method: 'DELETE', signal: controller.signal })
    deletion.value = undefined
    await load()
  })
}

onMounted(() => perform(load))
onBeforeUnmount(() => controller.abort())
</script>

<template>
  <section class="modal settings-form" :aria-busy="busy">
    <h2>自定义工具</h2>
    <p v-if="busy" role="status">正在处理…</p>
    <p v-if="error" class="error-box" role="alert">{{ error }}</p>
    <button v-if="error && !busy" class="secondary-button" @click="perform(load)">刷新</button>
    <template v-if="available">
      <ul v-if="tools.length" class="tool-list" aria-label="已安装自定义工具">
        <li v-for="row in tools" :key="row.id">
          <strong>{{ row.name }}</strong>
          <small>{{ row.enabled ? '已启用' : labels[row.validation_state] }}</small>
          <p>{{ row.description }}</p>
          <p v-if="row.validation_error" class="error-box">{{ row.validation_error }}</p>
          <details><summary>输入定义</summary><pre>{{ JSON.stringify(row.input_schema, null, 2) }}</pre></details>
          <div class="tool-actions">
            <button class="secondary-button" :disabled="busy || editing || !!deletion || row.validation_state !== 'passed'" @click="toggle(row)">{{ row.enabled ? '停用' : '启用' }}</button>
            <button class="secondary-button" :disabled="busy || editing || !!deletion" @click="edit(row)">替换</button>
            <button class="secondary-button" :disabled="busy || editing || !!deletion" @click="deletion = row">删除</button>
          </div>
        </li>
      </ul>
      <p v-else>还没有安装自定义工具。</p>
      <div v-if="deletion" class="info-box warning">
        <span>删除「{{ deletion.name }}」会使已有调用批准失效。</span>
        <div class="tool-actions">
          <button class="secondary-button" :disabled="busy" @click="deletion = undefined">取消</button>
          <button class="primary-button danger-button" :disabled="busy" @click="remove">确认删除</button>
        </div>
      </div>
      <button v-if="!editing && !deletion" class="primary-button" :disabled="busy" @click="edit()">添加工具</button>
      <form v-if="editing" class="tool-form" @submit.prevent="save">
        <fieldset :disabled="busy">
          <label for="python-tool-name">工具名称</label>
          <input id="python-tool-name" ref="nameInput" v-model.trim="name" required maxlength="64" pattern="[a-z][a-z0-9_\-]{1,63}">
          <label for="python-tool-description">用途说明</label>
          <input id="python-tool-description" v-model.trim="description" required maxlength="500">
          <label for="python-tool-file">Python 文件</label>
          <input id="python-tool-file" ref="fileInput" type="file" accept=".py" required @change="file = ($event.target as HTMLInputElement).files?.[0]">
          <label for="python-tool-schema">输入定义 JSON</label>
          <textarea id="python-tool-schema" v-model="schema" rows="4" maxlength="65536" required/>
          <label for="python-tool-test">测试参数 JSON</label>
          <textarea id="python-tool-test" v-model="testInput" rows="2" maxlength="4096" required/>
          <label for="python-tool-dependencies">依赖（可选，每行包名==版本）</label>
          <textarea id="python-tool-dependencies" v-model="dependencies" rows="2" maxlength="2000"/>
          <p>校验会在隔离环境执行文件中的 <code>run(arguments)</code>。</p>
          <div class="tool-actions">
            <button type="button" class="secondary-button" @click="editing = false">取消</button>
            <button type="submit" class="primary-button" :disabled="!file">{{ replacement ? '校验并替换' : '校验并安装' }}</button>
          </div>
        </fieldset>
      </form>
    </template>
  </section>
</template>

<style scoped>
.tool-list { list-style: none; margin: 0 0 16px; padding: 0; display: grid; gap: 12px; }
.tool-list li { border: 1px solid var(--axis-line); border-radius: 12px; padding: 12px; }
.tool-list small { margin-inline-start: 8px; }
.tool-list p { margin: 8px 0; }
.tool-actions { display: flex; flex-wrap: wrap; gap: 8px; margin-top: 8px; }
.tool-form fieldset { display: grid; gap: 8px; border: 0; padding: 0; margin: 12px 0 0; min-width: 0; }
.tool-form textarea, pre { font-family: monospace; overflow-wrap: anywhere; white-space: pre-wrap; }
</style>
