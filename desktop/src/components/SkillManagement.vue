<script setup lang="ts">
import { onBeforeUnmount, onMounted, ref } from 'vue'
import { ApiError, errorMessage, isAborted, request } from '../lib/api'

type Skill = {
  id: string
  name: string
  description: string | null
  validation_state: 'pending' | 'validating' | 'passed' | 'rejected'
  validation_error: string | null
  enabled: boolean
  revision: number
}
const labels = { pending: '待校验', validating: '校验中', passed: '校验通过', rejected: '校验未通过' }
const path = '/api/extensions/skills'
const rows = ref<Skill[]>([])
const busy = ref(false)
const error = ref('')
const available = ref(false)
const directory = ref('')
const file = ref<File>()
const fileInput = ref<HTMLInputElement>()
const folderInput = ref<HTMLInputElement>()
const folder = ref<File[]>([])
const replacement = ref<Skill>()
const removal = ref<Skill>()
const controller = new AbortController()

async function action(operation: () => Promise<void>) {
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
    rows.value = await request<Skill[]>(path, { signal: controller.signal })
    available.value = true
  } catch (cause) {
    if (!(cause instanceof ApiError && cause.status === 404)) throw cause
    available.value = false
    error.value = '当前后端暂未开放技能管理。'
  }
}
function clearDraft() {
  replacement.value = undefined
  directory.value = ''
  file.value = undefined
  folder.value = []
  if (folderInput.value) folderInput.value.value = ''
  if (fileInput.value) fileInput.value.value = ''
}
function chooseReplacement(row: Skill) {
  clearDraft()
  replacement.value = row
  directory.value = row.name
  fileInput.value?.focus()
}
function chooseFile(event: Event) {
  file.value = (event.target as HTMLInputElement).files?.[0]
  if (file.value) {
    folder.value = []
    if (folderInput.value) folderInput.value.value = ''
    if (!directory.value && file.value.name.endsWith('.zip')) directory.value = file.value.name.slice(0, -4)
  }
}
function chooseFolder(event: Event) {
  folder.value = Array.from((event.target as HTMLInputElement).files ?? [])
  if (folder.value.length) {
    directory.value = folder.value[0].webkitRelativePath.split('/')[0]
    file.value = undefined
    if (fileInput.value) fileInput.value.value = ''
  }
}
async function save() {
  const document = file.value
  const documents = [...folder.value]
  if (!document && !documents.length) return
  const zipped = document?.name.toLowerCase().endsWith('.zip')
  const maxBytes = 512 * 1024
  if ((document && (document.size > (zipped ? maxBytes : 128 * 1024) || (!zipped && document.name !== 'SKILL.md')))
    || documents.length > 48 || documents.reduce((sum, item) => sum + item.size, 0) > maxBytes) {
    error.value = '请选择不超过 128 KiB 的 SKILL.md，或不超过 512 KiB 的技能文件夹或 ZIP。'
    return
  }
  const target = replacement.value
  await action(async () => {
    const url = target ? `${path}/${target.id}` : path
    const init = { method: target ? 'PUT' : 'POST', signal: controller.signal }
    const source = { directory: directory.value, revision: target?.revision }
    if (document && !zipped) {
      await request(url, { ...init, body: JSON.stringify({ ...source, document: await document.text() }) })
    } else if (document) {
      const bytes = new Uint8Array(await document.arrayBuffer())
      let binary = ''
      for (const byte of bytes) binary += String.fromCharCode(byte)
      await request(`${url}/bundle`, { ...init, body: JSON.stringify({ ...source, archive: btoa(binary) }) })
    } else {
      if (documents.some(item => !item.webkitRelativePath.startsWith(`${source.directory}/`))) {
        throw new Error('目录名须与所选技能文件夹一致。')
      }
      const files = Object.fromEntries(await Promise.all(documents.map(async item => {
        const path = item.webkitRelativePath.slice(source.directory.length + 1)
        const content = await item.arrayBuffer()
        if (/^assets\/.*\.(png|jpe?g|gif|webp|pdf|ttf|otf|woff2|xlsx|docx|pptx)$/i.test(path)) {
          let binary = ''
          for (const byte of new Uint8Array(content)) binary += String.fromCharCode(byte)
          return [path, { base64: btoa(binary) }]
        }
        return [path, new TextDecoder('utf-8', { fatal: true }).decode(content)]
      })))
      await request(`${url}/bundle`, { ...init, body: JSON.stringify({ ...source, files }) })
    }
    clearDraft()
    await load()
  })
}
function toggle(row: Skill) {
  return action(async () => {
    await request(`${path}/${row.id}`, {
      method: 'PATCH', signal: controller.signal,
      body: JSON.stringify({ revision: row.revision, enabled: !row.enabled }),
    })
    await load()
  })
}
async function remove() {
  const row = removal.value
  if (!row) return
  await action(async () => {
    await request(`${path}/${row.id}?revision=${row.revision}`, { method: 'DELETE', signal: controller.signal })
    removal.value = undefined
    if (replacement.value?.id === row.id) clearDraft()
    await load()
  })
}
onMounted(() => action(load))
onBeforeUnmount(() => controller.abort())
</script>

<template>
  <section class="modal settings-form" :aria-busy="busy">
    <h2>技能</h2>
    <p v-if="busy" role="status">正在处理…</p>
    <p v-if="error" class="error-box" role="alert">{{ error }}</p>
    <button v-if="error && !busy && !available" class="secondary-button" @click="action(load)">重试</button>
    <template v-if="available">
      <ul v-if="rows.length" class="skill-list" aria-label="已导入技能">
        <li v-for="row in rows" :key="row.id">
          <strong>{{ row.name }}</strong>
          <small>{{ row.enabled ? '已启用' : labels[row.validation_state] }}</small>
          <p v-if="row.validation_error || row.description">{{ row.validation_error || row.description }}</p>
          <div class="skill-actions">
            <button class="secondary-button" :disabled="busy || row.validation_state !== 'passed'" @click="toggle(row)">{{ row.enabled ? '停用' : '启用' }}</button>
            <button class="secondary-button" :disabled="busy" @click="chooseReplacement(row)">替换</button>
            <button class="secondary-button" :disabled="busy" @click="removal = row">删除</button>
          </div>
        </li>
      </ul>
      <p v-else>还没有导入技能。</p>
      <div v-if="removal" class="info-box warning">
        <span>删除「{{ removal.name }}」后，使用该技能的任务将停止继续使用它。</span>
        <button class="secondary-button" :disabled="busy" @click="removal = undefined">取消</button>
        <button class="primary-button danger-button" :disabled="busy" @click="remove">确认删除</button>
      </div>
      <form class="skill-form" @submit.prevent="save">
        <label for="skill-directory">技能目录名</label>
        <input id="skill-directory" v-model.trim="directory" required maxlength="64" pattern="[a-z0-9]+(-[a-z0-9]+)*" :disabled="busy" placeholder="例如 meeting-notes" />
        <label for="skill-document">SKILL.md 或 ZIP</label>
        <input id="skill-document" ref="fileInput" type="file" accept=".md,.zip,text/markdown,application/zip" :disabled="busy" @change="chooseFile" />
        <label for="skill-folder">技能文件夹</label>
        <input id="skill-folder" ref="folderInput" type="file" webkitdirectory :disabled="busy" @change="chooseFolder" />
        <div class="skill-actions">
          <button class="primary-button" :disabled="busy || (!file && !folder.length) || !directory">{{ replacement ? '校验并替换' : '导入并校验' }}</button>
          <button v-if="replacement" type="button" class="secondary-button" :disabled="busy" @click="clearDraft">取消替换</button>
        </div>
      </form>
    </template>
  </section>
</template>
