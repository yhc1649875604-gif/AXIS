<script setup lang="ts">
defineProps<{ small?: boolean }>()
</script>

<template>
  <span class="axis-mark" :class="{ 'axis-mark-small': small }" aria-hidden="true">
    <img src="/axis-mark.svg" alt="" width="36" height="32"/>
  </span>
</template>
