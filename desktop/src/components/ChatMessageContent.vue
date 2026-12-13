<script setup lang="ts">
import AssetMessage from './AssetMessage.vue'
import MarkdownText from './MarkdownText.vue'
import type { PublicMessageBlock } from '../lib/types'
defineProps<{ blocks: readonly PublicMessageBlock[]; markdown: boolean }>()
</script>

<template>
  <div v-if="blocks.length" class="chat-blocks">
    <template v-for="(block, index) in blocks" :key="index">
      <MarkdownText v-if="block.type === 'text' && markdown" :content="block.text"/>
      <p v-else-if="block.type === 'text'" class="chat-plain-text">{{ block.text }}</p>
      <AssetMessage v-else :key="block.asset_id" :kind="block.type" :asset-id="block.asset_id"/>
    </template>
  </div>
  <p v-else class="chat-no-text">本轮已完成，模型没有返回可展示的文本。</p>
</template>
