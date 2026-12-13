<script setup lang="ts">
import { computed, onBeforeUnmount, ref } from 'vue'
import { Check, CodeXml, Copy } from 'lucide-vue-next'
import { marked, type Token } from 'marked'
import DOMPurify from 'dompurify'

const props = defineProps<{ content: string }>()
type Block = { html: string } | { code: string; language: string }
const blocks = computed(() => {
  const result: Block[] = []
  const prose: Token[] = []
  const options = { ...marked.defaults, breaks: true }
  function flush() {
    if (!prose.length) return
    const html = DOMPurify.sanitize(marked.parser(prose, options), {
      ALLOWED_TAGS: ['p', 'br', 'strong', 'em', 'del', 'blockquote', 'ul', 'ol', 'li', 'pre', 'code', 'a', 'h1', 'h2', 'h3', 'h4', 'h5', 'h6', 'table', 'thead', 'tbody', 'tr', 'th', 'td', 'hr'],
      ALLOWED_ATTR: ['href', 'title'], ALLOW_DATA_ATTR: false,
    })
    if (html.trim()) result.push({ html })
    prose.length = 0
  }
  // Keep interactive controls outside model HTML. Vue renders fenced source as plain text.
  for (const token of marked.lexer(props.content, options)) {
    if (token.type === 'code') {
      flush()
      result.push({ code: token.text, language: token.lang?.match(/^[\w+#.-]{1,32}(?=\s|$)/)?.[0] || '代码' })
    } else prose.push(token)
  }
  flush()
  return result
})
const feedback = ref<{ index: number; copied: boolean }>()
let timer: ReturnType<typeof setTimeout>
async function copy(code: string, index: number) {
  try {
    await navigator.clipboard.writeText(code)
    feedback.value = { index, copied: true }
  } catch { feedback.value = { index, copied: false } }
  clearTimeout(timer)
  timer = setTimeout(() => feedback.value = undefined, 2000)
}
onBeforeUnmount(() => clearTimeout(timer))
</script>

<template>
  <div class="markdown-body">
    <template v-for="(block, index) in blocks" :key="index">
      <div v-if="'html' in block" class="markdown" v-html="block.html"/>
      <div v-else class="code-block">
        <header>
          <CodeXml :size="16"/><span>{{ block.language }}</span>
          <span v-if="feedback?.index === index" role="status">{{ feedback.copied ? '已复制' : '复制失败，请手动复制' }}</span>
          <button type="button" class="icon-button" aria-label="复制代码" title="复制代码" @click="copy(block.code, index)">
            <Check v-if="feedback?.index === index && feedback.copied" :size="16"/><Copy v-else :size="15"/>
          </button>
        </header>
        <pre><code>{{ block.code }}</code></pre>
      </div>
    </template>
  </div>
</template>

<style scoped>
.markdown-body > * + * { margin-top: 15px; }
.code-block { border: 1px solid var(--axis-line); border-radius: 18px; background: var(--axis-field); overflow: hidden; }
.code-block header { display: flex; align-items: center; gap: 7px; padding: 8px 12px 0 17px; font-size: 13px; color: var(--axis-secondary); }
.code-block header span:first-of-type { margin-right: auto; }
.code-block pre { overflow: auto; margin: 0; padding: 11px 18px 16px; tab-size: 4; }
.code-block code { font: 13px/1.65 ui-monospace, 'SFMono-Regular', Consolas, monospace; }
</style>
