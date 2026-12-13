<script setup lang="ts">
import { onMounted, ref } from 'vue'
import { FolderOpen } from 'lucide-vue-next'
import AppDialog from './AppDialog.vue'
import { api, errorMessage } from '../lib/api'
import { pickProjectFolder, projectDevice as device } from '../lib/projectFolder'
import type { ConversationProject } from '../lib/types'
const props = defineProps<{ project: ConversationProject | null }>()
const emit = defineEmits<{ close: []; saved: [project: ConversationProject]; removed: [id: string] }>()
const name = ref(props.project?.name ?? '')
const grant = ref(props.project?.default_grant_id ?? null)
const folderName = ref('')
const busy = ref(false)
const error = ref('')
const confirmDelete = ref(false)
onMounted(async () => {
  if (!grant.value) return
  const initial = grant.value
  const status = await device?.status().catch(() => null)
  const grants = status?.online && status.id === props.project?.default_device_id
    ? await device?.projects().catch(() => []) : []
  if (grant.value === initial) folderName.value = grants?.find(item => item.id === initial)?.name ?? '原绑定目录当前不可用'
})
async function pick() {
  if (!device || busy.value) return
  busy.value = true
  error.value = ''
  try {
    const selected = await pickProjectFolder()
    if (selected) { grant.value = selected.id; folderName.value = selected.name }
  } catch (cause) { error.value = errorMessage(cause) }
  finally { busy.value = false }
}
async function save() {
  if (!name.value.trim() || busy.value) return
  busy.value = true
  error.value = ''
  try { emit('saved', await api.saveProject(props.project?.id, name.value.trim(), grant.value)) }
  catch (cause) { error.value = errorMessage(cause) }
  finally { busy.value = false }
}
async function remove() {
  if (!props.project || busy.value) return
  busy.value = true
  error.value = ''
  try { await api.deleteProject(props.project.id); emit('removed', props.project.id) }
  catch (cause) { error.value = errorMessage(cause) }
  finally { busy.value = false }
}
</script>

<template>
  <AppDialog class="axis-workspace-dialog" :title="project ? '项目设置' : '创建项目'" :busy="busy" @close="emit('close')">
    <form @submit.prevent="save">
      <label for="axis-project-name">项目名称</label>
      <input id="axis-project-name" v-model="name" required maxlength="100" :disabled="busy"/>
      <label v-if="device || grant" id="axis-source-folder">项目文件夹（可选）</label>
      <div v-if="device || grant" class="project-folder" role="group" aria-labelledby="axis-source-folder">
        <button v-if="device" type="button" class="secondary-button" :disabled="busy" @click="pick"><FolderOpen :size="16"/>{{ grant ? '替换本地文件夹' : '选择本地文件夹' }}</button>
        <span v-if="grant" role="status">{{ folderName }}</span>
        <button v-if="grant" type="button" class="text-button" :disabled="busy" @click="grant = null; folderName = ''">解除绑定</button>
      </div>
      <p v-if="device || grant" class="field-hint">项目下的聊天默认使用此文件夹。解除绑定不会撤销设备授权。</p>
      <p v-if="error" class="error-box" role="alert">{{ error }}</p>
      <div class="dialog-actions">
        <button v-if="project && !confirmDelete" type="button" class="text-button" :disabled="busy" @click="confirmDelete = true">删除项目</button>
        <button v-if="confirmDelete" type="button" class="secondary-button" :disabled="busy" @click="remove">确认删除空项目</button>
        <button class="primary-button" :disabled="busy || !name.trim()">{{ project ? '保存项目' : '创建项目' }}</button>
      </div>
    </form>
  </AppDialog>
</template>

<style scoped>
#axis-source-folder { margin-top: 16px; }
.project-folder { display: flex; align-items: center; gap: 8px; flex-wrap: wrap; overflow-wrap: anywhere; }
.field-hint { text-align: start; font-size: 12px; }
.project-folder button { display: inline-flex; align-items: center; gap: 6px; }
</style>
