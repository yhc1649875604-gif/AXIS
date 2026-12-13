<script setup lang="ts">
import { computed, onBeforeUnmount, ref } from 'vue'
import { Check, Copy, Ellipsis, Pencil, RefreshCw } from 'lucide-vue-next'
import type { ChatMessage } from '../lib/types'
const props = defineProps<{message: ChatMessage; source?: ChatMessage; busy: boolean}>()
const emit = defineEmits<{edit:[text:string]; regenerate:[text:string]; inspect:[id:number]}>()
function plain(m?: ChatMessage) { return m?.blocks.flatMap(b => b.type === 'text' ? [b.text] : []).join('\n') ?? '' }
const text = computed(() => plain(props.message))
const canRegenerate = computed(() => !props.busy && props.message.toolCount === 0 && props.source?.runStatus === 'completed' &&
  props.source.resultCompleteness === 'complete' && props.source.blocks.every(b => b.type === 'text') && !!plain(props.source))
const feedback = ref('')
let timer: ReturnType<typeof setTimeout>
onBeforeUnmount(() => clearTimeout(timer))
async function copy() {
  try { await navigator.clipboard.writeText(text.value); feedback.value = '已复制' }
  catch { feedback.value = '复制失败，请手动复制' }
  clearTimeout(timer); timer = setTimeout(() => feedback.value = '', 1800)
}
</script>
<template>
  <div v-if="!message.provisional && (text || message.replyRunId)" class="message-actions">
    <button v-if="text" type="button" class="axis-icon-button" title="复制全文" aria-label="复制全文" @click="copy"><Check v-if="feedback === '已复制'" :size="14"/><Copy v-else :size="14"/></button>
    <button v-if="message.role === 'user' && text" type="button" class="axis-icon-button" title="将文字放回输入框编辑" aria-label="编辑后重新发送" @click="emit('edit', text)"><Pencil :size="14"/></button>
    <button v-if="canRegenerate" type="button" class="axis-icon-button" title="重新回答（不调用工具）" aria-label="重新回答" @click="emit('regenerate',plain(source))"><RefreshCw :size="14"/></button>
    <button v-if="message.replyRunId" type="button" class="axis-icon-button" title="查看运行详情" aria-label="查看这条回复的运行详情" @click="emit('inspect',message.replyRunId)"><Ellipsis :size="16"/></button>
    <small v-if="feedback" role="status">{{ feedback }}</small>
  </div>
</template>
<style scoped>
.message-actions { display:flex; align-items:center; gap:2px; margin:5px 0 0; color:var(--axis-muted); }
.user .message-actions { justify-content:flex-end; position:absolute; top:100%; right:0; margin:0; z-index:1; }
@media(hover:hover) { .agent-message:not(:hover,:focus-within) .message-actions:not(:has(small)) { opacity:0; pointer-events:none; } }
</style>
