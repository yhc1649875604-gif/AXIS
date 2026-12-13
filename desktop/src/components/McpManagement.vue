<script setup lang="ts">
import { onBeforeUnmount, onMounted, ref } from 'vue'
import { ApiError, errorMessage, isAborted, request } from '../lib/api'

type Auth = 'none' | 'api_key' | 'bearer' | 'oauth'
type Server = {
  id: string
  name: string
  endpoint: string
  auth: Auth
  credential_present: boolean
  enabled: boolean
  validation_state: 'pending' | 'validating' | 'passed' | 'rejected'
  validation_error: string | null
  tool_count: number
  revision: number
}
const labels = { pending: '待校验', validating: '校验中', passed: '校验通过', rejected: '校验未通过' }
const path = '/api/extensions/mcp'
const controller = new AbortController()
const servers = ref<Server[]>([])
const busy = ref(false)
const ready = ref(false)
const error = ref('')
const name = ref('')
const endpoint = ref('')
const auth = ref<Auth>('none')
const credential = ref<HTMLInputElement>()
const editing = ref<Server>()
const authorization = ref<Server>()
const issuer = ref('')
const scopes = ref('')
const authUrl = ref('')
const authStatus = ref('')
let authTimer: ReturnType<typeof setTimeout> | undefined
const confirmation = ref<{ row: Server; action: 'enable' | 'revoke' | 'delete' }>()

async function handle(action: () => Promise<void>) {
  if (busy.value) return
  busy.value = true
  error.value = ''
  try { await action() } catch (cause) {
    if (!isAborted(cause)) error.value = errorMessage(cause)
  } finally { busy.value = false }
}
async function load() {
  try {
    servers.value = await request<Server[]>(path, { signal: controller.signal })
    ready.value = true
  } catch (cause) {
    if (!(cause instanceof ApiError && cause.status === 404)) throw cause
    ready.value = false
    error.value = '当前后端暂未开放远程 MCP 管理。'
  }
}
function clear() {
  editing.value = undefined
  name.value = ''
  endpoint.value = ''
  auth.value = 'none'
  if (credential.value) credential.value.value = ''
}
function edit(row: Server) {
  clear()
  editing.value = row
  name.value = row.name
  endpoint.value = row.endpoint
  auth.value = row.auth
}
function submit() {
  const row = editing.value
  const body = JSON.stringify({
    name: name.value, endpoint: endpoint.value, auth: auth.value,
    credential: auth.value === 'api_key' || auth.value === 'bearer' ? credential.value?.value : undefined,
    revision: row?.revision,
  })
  if (credential.value) credential.value.value = ''
  return handle(async () => {
    await request(row ? `${path}/${row.id}` : path, {
      method: row ? 'PUT' : 'POST', body, signal: controller.signal,
    }, 35_000)
    clear()
    await load()
  })
}
function chooseAuthorization(row: Server) {
  clearTimeout(authTimer)
  authorization.value = row
  issuer.value = ''
  scopes.value = ''
  authUrl.value = ''
  authStatus.value = ''
}
function startAuthorization() {
  const row = authorization.value
  if (!row) return
  return handle(async () => {
    await request(`${path}/${row.id}/oauth`, {
      method: 'POST', signal: controller.signal,
      body: JSON.stringify({ revision: row.revision, issuer: issuer.value, scopes: scopes.value.trim().split(/\s+/).filter(Boolean) }),
    })
    authStatus.value = 'discovering'
    void pollAuthorization(row)
  })
}
async function pollAuthorization(row: Server) {
  try {
    if (authorization.value !== row) return
    const result = await request<{ state: string; auth_url: string | null }>(`${path}/${row.id}/oauth`, { signal: controller.signal })
    if (authorization.value !== row) return
    authStatus.value = result.state
    authUrl.value = result.auth_url || ''
    if (['complete', 'failed'].includes(result.state)) await load()
    else authTimer = setTimeout(() => { void pollAuthorization(row) }, 1500)
  } catch (cause) {
    if (!isAborted(cause)) error.value = errorMessage(cause)
  }
}
function switchServer(row: Server, enabled: boolean) {
  return request(`${path}/${row.id}`, {
    method: 'PATCH', signal: controller.signal,
    body: JSON.stringify({ revision: row.revision, enabled }),
  })
}
function disable(row: Server) {
  return handle(async () => { await switchServer(row, false); await load() })
}
function confirm() {
  const change = confirmation.value
  if (!change) return
  const { row, action } = change
  return handle(async () => {
    if (action === 'enable') await switchServer(row, true)
    else await request(`${path}/${row.id}${action === 'revoke' ? '/authorization' : ''}?revision=${row.revision}`, {
      method: 'DELETE', signal: controller.signal,
    })
    confirmation.value = undefined
    if (editing.value?.id === row.id) clear()
    await load()
  })
}
onMounted(() => handle(load))
onBeforeUnmount(() => { controller.abort(); clearTimeout(authTimer) })
</script>

<template>
  <section class="modal settings-form" :aria-busy="busy">
    <h2>远程 MCP</h2>
    <p v-if="busy" role="status">正在处理…</p>
    <p v-if="error" class="error-box" role="alert">{{ error }}</p>
    <template v-if="ready">
      <ul v-if="servers.length" class="skill-list" aria-label="远程服务">
        <li v-for="row in servers" :key="row.id">
          <strong>{{ row.name }}</strong>
          <small>{{ row.enabled ? '已启用' : labels[row.validation_state] }}</small>
          <p>{{ row.endpoint }}</p>
          <p v-if="row.validation_error">{{ row.validation_error }}</p>
          <p v-else-if="row.validation_state === 'passed'">已发现 {{ row.tool_count }} 个工具</p>
          <div class="skill-actions">
            <button v-if="row.enabled" class="secondary-button" :disabled="busy" @click="disable(row)">停用</button>
            <button v-else class="secondary-button" :disabled="busy || row.validation_state !== 'passed'" @click="confirmation = { row, action: 'enable' }">启用</button>
            <button class="secondary-button" :disabled="busy" @click="edit(row)">更换配置</button>
            <button v-if="row.auth === 'oauth'" class="secondary-button" :disabled="busy" @click="chooseAuthorization(row)">{{ row.credential_present ? '重新授权 OAuth' : '授权 OAuth' }}</button>
            <button v-if="row.credential_present" class="secondary-button" :disabled="busy" @click="confirmation = { row, action: 'revoke' }">清除凭证并停用</button>
            <button class="secondary-button" :disabled="busy" @click="confirmation = { row, action: 'delete' }">删除</button>
          </div>
        </li>
      </ul>
      <p v-else>尚未添加远程服务。</p>
      <div v-if="confirmation" class="info-box">
        <span>{{ confirmation.row.name }} · {{ { enable: '批准启用', revoke: '清除凭证并停用', delete: '删除服务' }[confirmation.action] }}</span>
        <button class="secondary-button" :disabled="busy" @click="confirmation = undefined">取消</button>
        <button class="primary-button" :disabled="busy" @click="confirm">确认</button>
      </div>
      <form v-if="authorization" class="skill-form" @submit.prevent="startAuthorization">
        <strong>{{ authorization.name }} · OAuth</strong>
        <label>授权发行方 <input v-model="issuer" type="url" maxlength="2048" required :disabled="busy || !!authStatus" /></label>
        <label>允许的权限范围，以空格分隔 <input v-model="scopes" maxlength="960" :disabled="busy || !!authStatus" /></label>
        <button v-if="!authStatus" type="submit" class="primary-button" :disabled="busy">检查授权目标</button>
        <span v-if="authStatus === 'discovering'" role="status">正在核验服务与登录目标…</span>
        <a v-if="authUrl" :href="authUrl" rel="noreferrer" class="secondary-button">在浏览器中登录并授权</a>
        <span v-if="authStatus === 'verifying'" role="status">正在验证授权并发现工具…</span>
        <span v-if="authStatus === 'complete'" role="status">OAuth 授权完成，可以单独批准启用服务。</span>
        <span v-if="authStatus === 'failed'" role="alert">OAuth 授权失败，请核对发行方与权限后重新尝试。</span>
      </form>
      <form class="skill-form" @submit.prevent="submit">
        <label>服务名称 <input v-model="name" required maxlength="80" :disabled="busy" /></label>
        <label>HTTPS 地址 <input v-model="endpoint" type="url" required maxlength="2048" :disabled="busy" /></label>
        <label>认证方式
          <select v-model="auth" :disabled="busy">
            <option value="none">无需认证</option>
            <option value="api_key">API Key</option>
            <option value="bearer">Bearer Token</option>
            <option value="oauth">OAuth</option>
          </select>
        </label>
        <label v-if="auth === 'api_key' || auth === 'bearer'">凭证 <input ref="credential" type="password" required autocomplete="off" maxlength="8170" :disabled="busy" /></label>
        <button type="submit" class="primary-button" :disabled="busy">{{ editing ? '替换并校验' : '添加并校验' }}</button>
        <button v-if="editing" type="button" class="secondary-button" :disabled="busy" @click="clear">取消替换</button>
      </form>
    </template>
  </section>
</template>
