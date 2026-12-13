<script setup lang="ts">
import { onMounted, onUnmounted, ref } from 'vue'
import ProjectChanges from './ProjectChanges.vue'
import type { DeviceStatus, ProjectGrant, ProjectRun } from '../../desktop/shared/bridge'

const device = window.axis?.device
const platform = window.axis?.platform
const supportsProjects = platform === 'mac' || platform === 'windows'
const status = ref<DeviceStatus>({ id: null, online: false })
const busy = ref(false)
const error = ref('')
const confirming = ref(false)
const projects = ref<ProjectGrant[]>([])
const projectRuns = ref<ProjectRun[]>([])
const selectedRun = ref<string>()
const changesOpen = ref(false)
const blocked = ref<string>()
let timer: ReturnType<typeof setInterval> | undefined

async function act(action: 'connect' | 'disconnect' | 'revoke') {
  if (!device || busy.value) return
  busy.value = true
  error.value = ''
  try {
    status.value = await device[action]()
    confirming.value = false
    projects.value = status.value.online ? await device.projects() : []
  } catch {
    error.value = action === 'revoke' ? '撤销失败，请刷新登录状态后重试。' : '设备连接失败，请检查服务状态和设备授权。'
  } finally {
    busy.value = false
  }
}
async function manageProject(project: ProjectGrant) {
  if (!device || busy.value) return
  busy.value = true
  error.value = ''
  try {
    projects.value = await device.revokeProject(project.id)
    blocked.value = undefined
  } catch {
    error.value = '无法更新目录授权。请选择个人目录中的独立项目，检查设备连接后重试。'
  } finally {
    busy.value = false
  }
}
async function showChanges() {
  if (!device) return
  changesOpen.value = !changesOpen.value
  selectedRun.value = undefined
  if (!changesOpen.value) return
  error.value = ''
  try { projectRuns.value = await device.projectRuns() }
  catch { error.value = '无法读取本机修改记录。请确认设备在线后重试。' }
}
async function refresh() {
  if (!device || busy.value) return
  const current = await device.status().catch(() => null)
  if (current && !busy.value) {
    status.value = current
    projects.value = current.online ? await device.projects().catch(() => []) : []
  }
}
onMounted(() => {
  if (!device) return
  void refresh()
  timer = setInterval(refresh, 2000)
})
onUnmounted(() => clearInterval(timer))
</script>

<template>
  <section v-if="device" class="list-panel profile-card" aria-label="桌面设备">
    <div class="profile-identity"><h2>桌面设备</h2></div>
    <dl class="account-details">
      <div><dt>连接状态</dt><dd role="status">{{ status.online ? '设备已验证并在线' : '设备未连接' }}</dd></div>
    </dl>
    <section v-if="status.online && supportsProjects" aria-label="本机目录授权">
      <h3>本机目录授权</h3>
      <ul v-if="projects.length" class="project-grants">
        <li v-for="project in projects" :key="project.id">
          <span>{{ project.name }}</span>
          <template v-if="blocked === project.id">
            <button type="button" class="text-button" :disabled="busy" @click="manageProject(project)">确认撤销</button>
            <button type="button" class="text-button" :disabled="busy" @click="blocked = undefined">取消</button>
          </template>
          <button v-else type="button" class="text-button" :disabled="busy" @click="blocked = project.id">撤销目录授权</button>
        </li>
      </ul>
      <p v-if="!projects.length">当前没有本机目录授权。</p>
    </section>
    <section v-if="status.online && supportsProjects" aria-label="本地修改记录">
      <button type="button" class="secondary-button" :aria-expanded="changesOpen" @click="showChanges">本地修改记录</button>
      <template v-if="changesOpen">
        <p v-if="!projectRuns.length && !error">当前没有可查看的本地修改记录。</p>
        <ul v-else class="project-grants">
          <li v-for="run in projectRuns" :key="run.id">
            <button type="button" class="text-button" :aria-pressed="selectedRun === run.id" @click="selectedRun = run.id">{{ run.project }} · 任务 {{ run.id }}</button>
          </li>
        </ul>
        <ProjectChanges v-if="selectedRun" :key="selectedRun" :run-id="selectedRun"/>
      </template>
    </section>
    <p v-else-if="status.online">当前平台尚不支持授权本地项目。</p>
    <p v-if="error" class="error-box" role="alert">{{ error }}</p>
    <footer class="profile-footer">
      <button v-if="!status.online" type="button" class="secondary-button" :disabled="busy" @click="act('connect')">连接此设备</button>
      <button v-else type="button" class="secondary-button" :disabled="busy" @click="act('disconnect')">断开连接</button>
      <button v-if="status.id && !confirming" type="button" class="secondary-button" :disabled="busy" @click="confirming = true">撤销设备授权</button>
      <template v-if="confirming">
        <button type="button" class="secondary-button" :disabled="busy" @click="confirming = false">取消</button>
        <button type="button" class="secondary-button" :disabled="busy" @click="act('revoke')">确认撤销设备授权</button>
      </template>
    </footer>
  </section>
</template>

<style scoped>
.project-grants { display: grid; gap: 8px; list-style: none; padding: 0; }
.project-grants li { display: flex; align-items: center; gap: 8px; flex-wrap: wrap; }
</style>
