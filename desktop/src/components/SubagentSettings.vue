<script setup lang="ts">
import { onMounted, ref } from 'vue'
import { api, errorMessage, request } from '../lib/api'
import type { ModelOption } from '../lib/types'
import AppDialog from './AppDialog.vue'

type Config = {
  name: string; description: string; system_prompt: string; tool_ids: string[];
  skill_ids: string[]; model_id: string | null; enabled: boolean;
}
type SavedConfig = Config & { id: string }
const configs = ref<SavedConfig[]>([])
const draft = ref<Config>()
const selected = ref<string>()
const removing = ref<SavedConfig>()
const busy = ref(false)
const error = ref('')
const models = ref<ModelOption[]>([])
const skills = ref<{ id: string; name: string; enabled: boolean; validation_state: string }[]>([])
const toolChoices = [
  { id: 'list_knowledge_bases', label: '查看已授权知识库' },
  { id: 'search_knowledge_base', label: '检索已授权知识库' },
  { id: 'read_skill_resource', label: '读取分配技能的资源' },
  { id: 'call_remote_mcp', label: '执行明确委派的远程 MCP 操作' },
  { id: 'project_file', label: '操作明确授权的项目文件' },
  { id: 'list_files', label: '列出隔离工作区文件' },
  { id: 'read_file', label: '读取隔离工作区文件' },
  { id: 'write_file', label: '写入隔离工作区文件' },
  { id: 'edit_file', label: '编辑隔离工作区文件' },
  { id: 'search_files', label: '搜索隔离工作区文件' },
  { id: 'copy_file', label: '复制隔离工作区文件' },
  { id: 'execute_command', label: '在隔离 Sandbox 运行命令或已授权技能脚本' },
]

function edit(config?: SavedConfig) {
  error.value = ''
  selected.value = config?.id
  draft.value = config
    ? { name: config.name, description: config.description, system_prompt: config.system_prompt,
      tool_ids: [...config.tool_ids], skill_ids: [...config.skill_ids], model_id: config.model_id, enabled: config.enabled }
    : { name: '', description: '', system_prompt: '', tool_ids: [], skill_ids: [], model_id: null, enabled: true }
}
async function perform(action: () => Promise<void>) {
  if (busy.value) return
  busy.value = true
  error.value = ''
  try { await action() }
  catch (cause) { error.value = errorMessage(cause) }
  finally { busy.value = false }
}
async function load() {
  await perform(async () => {
    const [configsResult, modelsResult, skillsResult] = await Promise.allSettled([
      request<SavedConfig[]>('/api/subagents'), api.models(), request<typeof skills.value>('/api/extensions/skills'),
    ])
    if (configsResult.status === 'rejected') throw configsResult.reason
    configs.value = configsResult.value
    if (modelsResult.status === 'fulfilled') models.value = modelsResult.value.filter(item => item.available)
    if (skillsResult.status === 'fulfilled') skills.value = skillsResult.value.filter(item => item.enabled && item.validation_state === 'passed')
  })
}
async function save() {
  if (!draft.value) return
  const config = draft.value
  const id = selected.value
  await perform(async () => {
    const saved = await request<SavedConfig>(`/api/subagents${id ? `/${id}` : ''}`, {
      method: id ? 'PUT' : 'POST', body: JSON.stringify(config),
    })
    configs.value = [...configs.value.filter(item => item.id !== saved.id), saved]
      .sort((a, b) => a.name.localeCompare(b.name))
    draft.value = undefined
  })
}
async function remove() {
  const item = removing.value
  if (!item) return
  await perform(async () => {
    await request<void>(`/api/subagents/${item.id}`, { method: 'DELETE' })
    configs.value = configs.value.filter(config => config.id !== item.id)
    removing.value = undefined
  })
}
onMounted(load)
</script>

<template>
  <section class="list-panel profile-card" aria-label="静态子 Agent" :aria-busy="busy">
    <div class="list-top"><h2>静态子 Agent</h2><button class="secondary-button" type="button" :disabled="busy" @click="edit()">新建</button></div>
    <p v-if="error && !draft && !removing" class="error-box" role="alert">{{ error }}</p>
    <p v-if="!configs.length && !busy">暂无静态配置。</p>
    <ul v-else class="configs">
      <li v-for="config in configs" :key="config.id">
        <div><strong>{{ config.name }}</strong><p v-if="config.description">{{ config.description }}</p><small v-if="!config.enabled">已停用</small></div>
        <div class="page-actions">
          <button class="secondary-button" type="button" :disabled="busy" @click="edit(config)">编辑</button>
          <button class="secondary-button danger-text" type="button" :disabled="busy" @click="error = ''; removing = config">删除</button>
        </div>
      </li>
    </ul>
    <AppDialog v-if="draft" :title="selected ? '编辑子 Agent' : '新建子 Agent'" :busy="busy" @close="draft = undefined">
      <form @submit.prevent="save">
        <label>名称<input v-model="draft.name" maxlength="100" required :disabled="busy"/></label>
        <label>职责说明<input v-model="draft.description" maxlength="500" :disabled="busy"/></label>
        <label>任务指导<textarea v-model="draft.system_prompt" rows="5" maxlength="8000" required :disabled="busy"/></label>
        <label>模型<select v-model="draft.model_id" :disabled="busy">
          <option :value="null">继承主 Run</option>
          <option v-if="draft.model_id && !models.some(item => item.id === draft?.model_id)" :value="draft.model_id">
            {{ draft.model_id }}（当前不可用）
          </option>
          <option v-for="model in models" :key="model.id" :value="model.id">{{ model.name }}</option>
        </select></label>
        <fieldset v-if="skills.length" :disabled="busy"><legend>允许申请的技能</legend>
          <label v-for="skill in skills" :key="skill.id" class="choice"><input v-model="draft.skill_ids" type="checkbox" :value="skill.id"/>{{ skill.name }}</label>
        </fieldset>
        <fieldset :disabled="busy"><legend>允许申请的工具</legend>
          <label v-for="tool in toolChoices" :key="tool.id" class="choice"><input v-model="draft.tool_ids" type="checkbox" :value="tool.id"/>{{ tool.label }}</label>
        </fieldset>
        <label class="choice"><input v-model="draft.enabled" type="checkbox" :disabled="busy"/>启用</label>
        <p v-if="error" class="error-box" role="alert">{{ error }}</p>
        <button class="primary-button" type="submit" :disabled="busy">保存</button>
      </form>
    </AppDialog>
    <AppDialog v-if="removing" title="删除静态子 Agent" :busy="busy" @close="removing = undefined">
      <p>删除「{{ removing.name }}」后，依赖该配置的委派将无法继续。</p>
      <p v-if="error" class="error-box" role="alert">{{ error }}</p>
      <button class="primary-button" type="button" :disabled="busy" @click="remove">确认删除</button>
    </AppDialog>
  </section>
</template>

<style scoped>
.configs { padding: 0; list-style: none; }
.configs li { display: flex; justify-content: space-between; gap: 12px; padding-block: 8px; }
.configs p { margin: 3px 0; }
form label { display: block; margin: 8px 0; }
form input:not([type="checkbox"]), textarea { display: block; width: 100%; padding: 6px; font: inherit; color: inherit; }
.choice input { margin-right: 8px; }
</style>
