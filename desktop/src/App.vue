<script setup lang="ts">
import { onBeforeUnmount, onMounted, ref } from 'vue'
import { AlertCircle, LoaderCircle } from 'lucide-vue-next'
import AuthPage from './components/AuthPage.vue'
import Workspace from './components/Workspace.vue'
import AppIcon from './components/AppIcon.vue'
import { api, cancelPendingRequests, errorMessage, isAborted } from './lib/api'
import { clearAuthSession, getAccessToken, restoreAuthSession } from './lib/auth'
import type { User } from './lib/types'

const desktop = Boolean(window.axis)
const currentUser = ref<User | null>(null)
const restoring = ref(true)
const restoreError = ref('')
const loginNotice = ref('')
let flowVersion = 0

function resetAuth(notice = '') {
  flowVersion++
  cancelPendingRequests()
  clearAuthSession()
  currentUser.value = null
  restoring.value = false
  restoreError.value = ''
  loginNotice.value = notice
}
function authenticated(user: User) {
  flowVersion++
  currentUser.value = user
  restoring.value = false
  restoreError.value = ''; loginNotice.value = ''
}
function expired() { resetAuth('登录已失效，请重新登录。') }
async function confirmRestoredSession() {
  const version = ++flowVersion
  restoring.value = true; restoreError.value = ''
  try {
    const user = await api.me()
    if (version !== flowVersion) return
    if (!user.is_active) { resetAuth('账号已停用，请重新登录。'); return }
    currentUser.value = user
  } catch (cause) {
    if (version !== flowVersion || isAborted(cause)) return
    if (getAccessToken()) restoreError.value = errorMessage(cause)
    else resetAuth('登录已失效，请重新登录。')
  } finally { if (version === flowVersion) restoring.value = false }
}
onMounted(async () => {
  document.addEventListener('xuyan:unauthorized', expired)
  const version = flowVersion
  const restored = await restoreAuthSession()
  if (version !== flowVersion) return
  if (restored) await confirmRestoredSession()
  else restoring.value = false
})
onBeforeUnmount(() => { flowVersion++; cancelPendingRequests(); document.removeEventListener('xuyan:unauthorized', expired) })
</script>
<template>
  <div v-if="desktop" class="axis-titlebar" aria-hidden="true"></div>
  <main v-if="restoring || restoreError" class="auth-restore-page"><AppIcon/><template v-if="restoring"><LoaderCircle class="spinning" :size="23"/><h1>正在确认登录状态</h1><p>通过后端验证身份后，再恢复你的工作空间。</p></template><template v-else><AlertCircle :size="26"/><h1>暂时无法确认登录状态</h1><p role="alert">{{ restoreError }}</p><div class="dialog-actions"><button class="primary-button" @click="confirmRestoredSession">重试</button><button class="secondary-button" @click="resetAuth()">返回登录</button></div></template></main>
  <Workspace v-else-if="currentUser" :key="currentUser.user_id_str" :user="currentUser" @logout="resetAuth()" @profile="currentUser = $event"/>
  <AuthPage v-else :notice="loginNotice" @authenticated="authenticated"/>
</template>
