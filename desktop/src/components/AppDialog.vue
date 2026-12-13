<script setup lang="ts">
import { nextTick, onBeforeUnmount, onMounted, ref } from 'vue'
import { X } from 'lucide-vue-next'
const props = defineProps<{ title: string; busy?: boolean }>()
const emit = defineEmits<{ close: [] }>()
const element = ref<HTMLElement | null>(null)
let previous: HTMLElement | null = null
function close() { if (!props.busy) emit('close') }
function keys(event: KeyboardEvent) {
  if (event.key === 'Escape') { event.preventDefault(); close() }
  if (event.key !== 'Tab') return
  const fields = Array.from(element.value?.querySelectorAll<HTMLElement>('button, input, textarea, select, a[href], [tabindex="0"]') ?? [])
    .filter(field => !field.matches(':disabled') && field.tabIndex >= 0 && field.getClientRects().length)
  const first = fields[0], last = fields[fields.length - 1]
  if (!first) { event.preventDefault(); element.value?.focus(); return }
  if (event.shiftKey && document.activeElement === first) { event.preventDefault(); last?.focus() }
  if (!event.shiftKey && document.activeElement === last) { event.preventDefault(); first.focus() }
}
onMounted(async () => {
  previous = document.activeElement as HTMLElement
  document.addEventListener('keydown', keys)
  await nextTick()
  ;(element.value?.querySelector<HTMLElement>('input:not(:disabled)') || element.value?.querySelector<HTMLElement>('button:not(:disabled)') || element.value)?.focus()
})
onBeforeUnmount(() => { document.removeEventListener('keydown', keys); previous?.focus() })
</script>
<template>
  <div class="modal-backdrop" @click.self="close"><section ref="element" class="modal" role="dialog" aria-modal="true" aria-labelledby="dialog-title" tabindex="-1"><button class="modal-close icon-button" aria-label="关闭弹窗" :disabled="busy" @click="close"><X :size="20"/></button><h2 id="dialog-title">{{ title }}</h2><slot/></section></div>
</template>
