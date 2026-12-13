<script setup lang="ts">
import { computed, onMounted, onScopeDispose, ref } from 'vue'
import { AlertCircle, ArrowLeft, Bot, Boxes, Brain, CircleHelp, CodeXml, HardDrive, LogOut, MessagesSquare, Monitor, Moon, Network, RefreshCw, Sun, UserRound } from 'lucide-vue-next'
import type { ModelOption, User } from '../lib/types'
import type { Theme } from '../../desktop/shared/bridge'
import DeviceSettings from './DeviceSettings.vue'
import UserMemorySettings from './UserMemorySettings.vue'
import SubagentSettings from './SubagentSettings.vue'
import SkillManagement from './SkillManagement.vue'
import McpManagement from './McpManagement.vue'
import PythonToolManagement from './PythonToolManagement.vue'
const props = defineProps<{ user: User; start: 'account'|'appearance'; models: readonly ModelOption[]; loading: boolean; error: string }>()
const emit = defineEmits<{ refresh: []; logout: []; help: []; titles: []; back: [] }>()
const preferences = window.axis?.preferences
const sections = [
  ['account','账户与个人资料',UserRound], ['appearance','外观',Monitor], ['models','模型与聊天',MessagesSquare],
  ['memory','长期记忆',Brain], ['device','设备与文件授权',HardDrive], ['skills','技能',Boxes],
  ['python','自定义工具',CodeXml], ['mcp','MCP',Network], ['agents','子 Agent',Bot],
] as const
const section = ref<typeof sections[number][0]>(props.start)
const visible = computed(() => sections.filter(([id]) => preferences || id !== 'device'))
const themes = [['system','跟随系统',Monitor],['dark','深色',Moon],['light','浅色',Sun]] as const
const theme = ref<Theme>('dark')
const themeError = ref('')
let unlisten: (() => void) | undefined
async function syncTheme() {
  if (preferences) theme.value = (await preferences.read()).theme
  else theme.value = document.documentElement.dataset.axisTheme === 'light' ? 'light' : 'dark'
}
onMounted(() => {
  void syncTheme().catch(() => { themeError.value = '暂时无法读取外观设置。' })
  unlisten = preferences?.onTheme(() => { void syncTheme().catch(() => {}) })
})
onScopeDispose(() => unlisten?.())
async function setTheme(value: Theme) {
  try {
    if (preferences) await preferences.setTheme(value)
    else document.documentElement.dataset.axisTheme = value
    theme.value = value; themeError.value = ''
  } catch { themeError.value = '外观未能保存，请重试。' }
}
function formatDate(value: string) { return new Intl.DateTimeFormat('zh-CN', { dateStyle: 'long', timeStyle: 'short' }).format(new Date(value)) }
</script>
<template>
  <div class="settings-center">
    <nav class="settings-nav" aria-label="设置分类">
      <button class="back" @click="emit('back')"><ArrowLeft :size="16"/>返回聊天</button>
      <button v-for="[id,label,icon] in visible" :key="id" :aria-current="section === id ? 'page' : undefined" @click="section = id">
        <component :is="icon" :size="16"/>{{ label }}
      </button>
    </nav>
    <main :key="section" class="content-page profile-page">
      <header class="page-heading">
        <h1>{{ sections.find(row => row[0] === section)?.[1] }}</h1>
        <div class="page-actions">
          <button class="axis-icon-button" aria-label="使用帮助" title="使用帮助" @click="emit('help')"><CircleHelp :size="17"/></button>
          <button v-if="section === 'account'" class="axis-icon-button" aria-label="刷新个人信息" :disabled="loading" @click="emit('refresh')"><RefreshCw :size="15" :class="{ spinning: loading }"/></button>
        </div>
      </header>
      <template v-if="section === 'account'">
        <div v-if="error" class="error-box" role="alert"><AlertCircle :size="17"/><span>{{ error }} 下方显示上次成功获取的资料。</span></div>
        <section class="list-panel profile-card" :aria-busy="loading" aria-label="当前账号">
          <div class="profile-identity">
            <span class="profile-avatar"><UserRound :size="23" aria-hidden="true"/></span>
            <h2>{{ user.username }}</h2>
          </div>
          <dl class="account-details">
            <div><dt>用户 ID</dt><dd>{{ user.user_id_str }}</dd></div>
            <div><dt>邮箱</dt><dd>{{ user.email || '未填写' }}</dd></div>
            <div><dt>账号状态</dt><dd :class="{ 'profile-active': user.is_active }">{{ user.is_active ? '已启用' : '已停用' }}</dd></div>
            <div><dt>注册时间</dt><dd><time :datetime="user.created_at">{{ formatDate(user.created_at) }}</time></dd></div>
          </dl>
          <footer class="profile-footer"><button type="button" class="secondary-button" @click="emit('logout')"><LogOut :size="15"/>退出登录</button></footer>
        </section>
      </template>
      <section v-else-if="section === 'appearance'" class="list-panel profile-card">
        <div class="themes">
          <template v-for="[value,label,icon] in themes" :key="value">
            <button v-if="preferences || value !== 'system'" class="secondary-button" :aria-pressed="theme === value" @click="setTheme(value)"><component :is="icon" :size="16"/>{{ label }}</button>
          </template>
        </div>
        <p v-if="themeError" role="alert">{{ themeError }}</p>
      </section>
      <section v-else-if="section === 'models'" class="list-panel profile-card">
        <h2>聊天模型</h2>
        <p>每个聊天的模型可以在输入框右下角切换。</p>
        <div v-for="model in models" :key="model.id" class="model-line"><span>{{ model.name }}</span><small>{{ model.provider }} · {{ model.available && model.harnessEnabled ? '已启用' : '不可用' }}</small></div>
        <button class="secondary-button" @click="emit('titles')">整理聊天标题</button>
      </section>
      <UserMemorySettings v-else-if="section === 'memory'"/>
      <DeviceSettings v-else-if="section === 'device'"/>
      <SkillManagement v-else-if="section === 'skills'"/>
      <PythonToolManagement v-else-if="section === 'python'"/>
      <McpManagement v-else-if="section === 'mcp'"/>
      <SubagentSettings v-else/>
    </main>
  </div>
</template>
<style scoped>
.settings-center { display:flex; flex:1; min-height:0; }
.settings-nav { display:flex; flex-direction:column; gap:3px; padding:calc(var(--window-inset, 0px) + 12px) 10px 16px; background:var(--axis-side); width:clamp(185px,20vw,244px); overflow:auto; }
.settings-nav button { display:flex; align-items:center; gap:10px; text-align:left; padding:9px 12px; font-size:13px; color:var(--axis-secondary); border-radius:9px; }
.settings-nav .back { margin-bottom:15px; color:var(--axis-muted); }
.settings-nav button:hover { background:var(--axis-hover); }
.settings-nav button[aria-current], .themes [aria-pressed=true] { background:var(--axis-active); color:var(--axis-text); }
.profile-page :deep(.settings-form) { background:var(--axis-field); max-height:none; width:100%; max-width:var(--axis-page-width); margin-inline:auto; overflow:visible; box-shadow:none; }
.profile-page :deep(.settings-form > h2) { display:none; }
.model-line { display:flex; justify-content:space-between; align-items:center; padding:12px 0; gap:8px; border-top:1px solid var(--axis-line); }
.model-line small { color:var(--axis-muted); }
.profile-card > p { margin:8px 0 16px; }
.themes { display:flex; flex-wrap:wrap; gap:6px; }
</style>
