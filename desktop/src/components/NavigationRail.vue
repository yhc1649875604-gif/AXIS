<script setup lang="ts">
import { Files, House, Library, PanelLeftOpen, Settings } from 'lucide-vue-next'

defineProps<{ view: string; avatar: string; username: string; collapsed: boolean; artifacts: boolean }>()
const emit = defineEmits<{ go: [view: 'conversation' | 'knowledge' | 'profile']; artifacts: []; expand: []; settings: [] }>()
</script>

<template>
  <nav class="axis-rail" aria-label="主导航">
    <button v-if="collapsed && view !== 'profile'" type="button" class="axis-icon-button axis-sidebar-toggle" aria-label="展开会话侧边栏" title="展开会话侧边栏" @click="emit('expand')"><PanelLeftOpen :size="17"/></button>
    <button type="button" class="axis-rail-button" :aria-current="view === 'conversation' && !artifacts ? 'page' : undefined" aria-label="聊天工作台" title="聊天工作台" @click="emit('go', 'conversation')"><House :size="19" :fill="view === 'conversation' && !artifacts ? 'currentColor' : 'none'" class="axis-home-icon"/></button>
    <button type="button" class="axis-rail-button" :aria-current="view === 'knowledge' ? 'page' : undefined" aria-label="知识库" title="知识库" @click="emit('go', 'knowledge')"><Library :size="19"/></button>
    <button type="button" class="axis-rail-button" :aria-expanded="artifacts" aria-label="我的产物" title="我的产物" @click="emit('artifacts')"><Files :size="18"/></button>
    <div class="axis-rail-bottom">
      <button type="button" class="axis-rail-button" aria-label="设置" title="设置" :aria-current="view === 'profile' ? 'page' : undefined" @click="emit('settings')"><Settings :size="19"/></button>
      <button type="button" class="axis-rail-button" aria-label="个人信息" :title="username" @click="emit('go', 'profile')"><span class="axis-rail-avatar">{{ avatar }}</span></button>
    </div>
  </nav>
</template>
