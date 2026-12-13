<script setup lang="ts">
import { nextTick, ref } from 'vue'
import { Eye, EyeOff, LoaderCircle, LockKeyhole, UserRound } from 'lucide-vue-next'
import AppIcon from './AppIcon.vue'
import AppDialog from './AppDialog.vue'
import { api, ApiError, errorMessage } from '../lib/api'
import type { User } from '../lib/types'

const props = defineProps<{ notice?: string }>()
const emit = defineEmits<{ authenticated: [user: User] }>()
const registering = ref(false)
const busy = ref(false)
const loginError = ref(props.notice || '')
const registerError = ref('')
const success = ref('')
const showLoginPassword = ref(false)
const showPassword = ref(false)
const showConfirmation = ref(false)
const login = ref({ username: '', password: '' })
const registration = ref({ username: '', password: '', confirmation: '' })
const passwordInput = ref<HTMLInputElement | null>(null)

function closeRegistration() {
  registering.value = false
  registration.value = { username: '', password: '', confirmation: '' }
  registerError.value = ''
  showPassword.value = false
  showConfirmation.value = false
}

async function submitLogin() {
  if (busy.value) return
  busy.value = true
  loginError.value = ''
  success.value = ''
  try {
    const user = await api.login(login.value)
    login.value.password = ''
    emit('authenticated', user)
  } catch (cause) {
    loginError.value = cause instanceof ApiError && cause.status === 401
      ? '用户名或密码不正确，请重新输入。' : errorMessage(cause)
  } finally { busy.value = false }
}

async function submitRegistration() {
  if (busy.value) return
  const { username, password, confirmation } = registration.value
  if (!/^[a-z][a-z0-9_]{2,31}$/.test(username)) {
    registerError.value = '用户名须为 3–32 位，以小写字母开头，可包含小写字母、数字和下划线。'
    return
  }
  if (password.length < 8 || password.length > 128) {
    registerError.value = '密码须为 8–128 位。'
    return
  }
  if (password !== confirmation) {
    registerError.value = '两次输入的密码不一致。'
    return
  }
  busy.value = true
  registerError.value = ''
  try {
    const user = await api.register({ username, password })
    login.value = { username: user.username, password: '' }
    loginError.value = ''
    success.value = '注册成功，请登录。'
    closeRegistration()
    await nextTick()
    passwordInput.value?.focus()
  } catch (cause) { registerError.value = errorMessage(cause) }
  finally { busy.value = false }
}
</script>

<template>
  <main class="axis-auth" :class="{ 'axis-auth-underlay': registering }" :inert="registering">
    <section class="axis-login" aria-labelledby="axis-login-title">
      <div class="axis-brand axis-auth-brand"><AppIcon/><span>AXIS</span></div>
      <h1 id="axis-login-title">登录</h1>
      <form class="axis-auth-form" @submit.prevent="submitLogin">
        <label class="axis-field">
          <UserRound :size="19" aria-hidden="true"/>
          <input v-model="login.username" aria-label="用户名" placeholder="用户名" autocomplete="username" maxlength="32" required :disabled="busy"/>
        </label>
        <label class="axis-field">
          <LockKeyhole :size="19" aria-hidden="true"/>
          <input ref="passwordInput" v-model="login.password" aria-label="密码" placeholder="密码" :type="showLoginPassword ? 'text' : 'password'" autocomplete="current-password" maxlength="128" required :disabled="busy"/>
          <button type="button" class="axis-reveal" :aria-label="showLoginPassword ? '隐藏密码' : '显示密码'" :aria-pressed="showLoginPassword" @click="showLoginPassword = !showLoginPassword">
            <EyeOff v-if="showLoginPassword" :size="20"/><Eye v-else :size="20"/>
          </button>
        </label>
        <p v-if="loginError" class="axis-form-error" role="alert">{{ loginError }}</p>
        <p v-if="success" class="axis-form-success" role="status">{{ success }}</p>
        <button class="axis-submit" :disabled="busy"><LoaderCircle v-if="busy" class="spinning" :size="16"/>{{ busy ? '正在登录…' : '登录' }}</button>
      </form>
      <p class="axis-auth-switch">没有账号？<button type="button" :disabled="busy" @click="registering = true">注册</button></p>
    </section>
  </main>
  <AppDialog v-if="registering" class="axis-register-dialog" title="注册" :busy="busy" @close="closeRegistration">
    <form class="axis-auth-form" @submit.prevent="submitRegistration">
      <label class="axis-field">
        <UserRound :size="19" aria-hidden="true"/>
        <input v-model="registration.username" aria-label="用户名" placeholder="用户名" autocomplete="username" maxlength="32" required :disabled="busy"/>
      </label>
      <label class="axis-field">
        <LockKeyhole :size="19" aria-hidden="true"/>
        <input v-model="registration.password" aria-label="密码" placeholder="密码" :type="showPassword ? 'text' : 'password'" autocomplete="new-password" maxlength="128" required :disabled="busy"/>
        <button type="button" class="axis-reveal" :aria-label="showPassword ? '隐藏密码' : '显示密码'" :aria-pressed="showPassword" @click="showPassword = !showPassword">
          <EyeOff v-if="showPassword" :size="20"/><Eye v-else :size="20"/>
        </button>
      </label>
      <label class="axis-field">
        <LockKeyhole :size="19" aria-hidden="true"/>
        <input v-model="registration.confirmation" aria-label="确认密码" placeholder="确认密码" :type="showConfirmation ? 'text' : 'password'" autocomplete="new-password" maxlength="128" required :disabled="busy"/>
        <button type="button" class="axis-reveal" :aria-label="showConfirmation ? '隐藏确认密码' : '显示确认密码'" :aria-pressed="showConfirmation" @click="showConfirmation = !showConfirmation">
          <EyeOff v-if="showConfirmation" :size="20"/><Eye v-else :size="20"/>
        </button>
      </label>
      <p v-if="registerError" class="axis-form-error" role="alert">{{ registerError }}</p>
      <button class="axis-submit" :disabled="busy"><LoaderCircle v-if="busy" class="spinning" :size="16"/>{{ busy ? '正在创建…' : '创建账号' }}</button>
    </form>
    <p class="axis-auth-switch">已有账号？<button type="button" :disabled="busy" @click="closeRegistration">立即登录</button></p>
  </AppDialog>
</template>
