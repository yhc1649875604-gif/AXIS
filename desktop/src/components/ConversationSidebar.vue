<script setup lang="ts">
import { computed, nextTick, onBeforeUnmount, onMounted, ref, watch } from 'vue'
import { AlertCircle, ChevronDown, Ellipsis, Folder, FolderOpen, LoaderCircle, PanelLeftClose, Pencil, Search, RefreshCw, WandSparkles, Plus, Settings, SquarePen, Trash2 } from 'lucide-vue-next'
import type { Conversation, ConversationProject } from '../lib/types'
import AppIcon from './AppIcon.vue'

const props = defineProps<{
  items: Conversation[]
  projects: ConversationProject[]
  projectError: string
  selectedId: number | null
  loading: boolean
  error: string
  hasMore: boolean
  busy: boolean
  creating: boolean
  recentExpanded: boolean
  generatingIds: ReadonlySet<number>
}>()
const emit = defineEmits<{
  select: [id: number]; rename: [item: Conversation]; remove: [item: Conversation]; more: []; refresh: []
  search: []; titles: []; create: [projectId?: string]; editProject: [project: ConversationProject | null]; reloadProjects: []; collapse: []; toggleRecent: []
}>()
const collapsed = ref(new Set<string>())
const groups = computed(() => {
  const chats = new Map<string | null, Conversation[]>()
  for (const item of props.items) {
    const project = item.project_id ?? null
    if (!chats.has(project)) chats.set(project, [])
    chats.get(project)!.push(item)
  }
  return [...props.projects.map(project => ({ project, items: chats.get(project.id) ?? [], open: !collapsed.value.has(project.id) })),
    { project: null, items: chats.get(null) ?? [], open: props.recentExpanded }]
})
function toggleProject(id: string) {
  if (collapsed.value.has(id)) collapsed.value.delete(id)
  else collapsed.value.add(id)
  dismissMenu()
}
const more = ref<HTMLDetailsElement>()
function closeActions(event: Event) {
  if (more.value && !more.value.contains(event.target as Node)) more.value.open = false
}
const shortcut = window.axis?.platform === 'mac' ? '⌘ N' : 'Ctrl N'
const list = ref<HTMLElement | null>(null)
const end = ref<HTMLElement | null>(null)
const menu = ref<HTMLElement | null>(null)
const menuId = ref<number | null>(null)
const menuItem = computed(() => props.items.find(item => item.id === menuId.value))
let menuTrigger: HTMLButtonElement | null = null
let observer: IntersectionObserver | undefined

function menuOptions() {
  return Array.from(menu.value?.querySelectorAll<HTMLButtonElement>('button:not(:disabled)') ?? [])
}
function closeMenu(restoreFocus = false) {
  const trigger = menuTrigger
  if (menu.value?.matches(':popover-open')) menu.value.hidePopover()
  menuTrigger = null
  menuId.value = null
  if (restoreFocus) trigger?.focus({ preventScroll: true })
}
async function openMenu(event: Event, id: number, last = false) {
  if (props.busy || props.loading) return
  const trigger = event.currentTarget as HTMLButtonElement
  if (event.type === 'click' && menuId.value === id && menu.value?.matches(':popover-open')) {
    closeMenu(true)
    return
  }
  menuTrigger = trigger
  menuId.value = id
  // Keep the menu in the top layer so the recent-list scroll area cannot clip it.
  trigger.focus({ preventScroll: true })
  await nextTick()
  const popup = menu.value
  if (!popup || menuTrigger !== trigger || !menuItem.value || !trigger.isConnected) return
  if (!popup.matches(':popover-open')) popup.showPopover()
  const bounds = trigger.getBoundingClientRect()
  const gap = 5
  const margin = 8
  const left = Math.max(margin, Math.min(bounds.right - popup.offsetWidth, window.innerWidth - popup.offsetWidth - margin))
  const fitsBelow = bounds.bottom + gap + popup.offsetHeight <= window.innerHeight - margin
  const top = fitsBelow ? bounds.bottom + gap : Math.max(margin, bounds.top - gap - popup.offsetHeight)
  popup.style.left = `${left}px`
  popup.style.top = `${top}px`
  const options = menuOptions()
  ;(last ? options.at(-1) : options[0])?.focus({ preventScroll: true })
}
function navigateMenu(event: KeyboardEvent) {
  if (event.key === 'Tab') { closeMenu(true); return }
  if (event.key === 'Escape') {
    event.preventDefault()
    event.stopPropagation()
    closeMenu(true)
    return
  }
  const options = menuOptions()
  const current = options.findIndex(option => option === document.activeElement)
  let next: HTMLButtonElement | undefined
  if (event.key === 'ArrowDown') next = options[(current + 1) % options.length]
  else if (event.key === 'ArrowUp') next = options.at(current - 1)
  else if (event.key === 'Home') next = options[0]
  else if (event.key === 'End') next = options.at(-1)
  if (next) { event.preventDefault(); next.focus({ preventScroll: true }) }
}
function useMenu(action: 'rename' | 'remove') {
  const item = menuItem.value
  if (!item) return
  closeMenu(true)
  if (action === 'rename') emit('rename', item)
  else emit('remove', item)
}
function dismissMenu() { closeMenu() }
function onOutsidePointer(event: PointerEvent) {
  const target = event.target as Node
  if (menuTrigger && !menuTrigger.contains(target) && !menu.value?.contains(target)) dismissMenu()
}

function loadIfVisible() {
  const bounds = list.value?.getBoundingClientRect()
  const marker = end.value?.getBoundingClientRect()
  if (bounds && marker && bounds.height > 0 && marker.top <= bounds.bottom + 36 &&
      props.items.length && props.hasMore && !props.loading && !props.busy && !props.error && groups.value.some(group => group.open)) emit('more')
}
watch([list, end], ([root, target]) => {
  observer?.disconnect()
  if (!root || !target) return
  observer = new IntersectionObserver(loadIfVisible, { root, rootMargin: '0px 0px 36px 0px' })
  observer.observe(target)
}, { flush: 'post' })
watch(() => [props.loading, props.busy, props.items.length, props.recentExpanded], loadIfVisible, { flush: 'post' })
watch([menuItem, () => props.busy, () => props.loading], ([item, busy, loading]) => {
  if (!item || busy || loading) dismissMenu()
})
watch(() => props.selectedId, async () => {
  dismissMenu()
  const project = props.items.find(row => row.id === props.selectedId)?.project_id
  if (project) collapsed.value.delete(project)
  await nextTick()
  list.value?.querySelector<HTMLElement>('[aria-current="true"]')?.scrollIntoView({ block: 'nearest', inline: 'nearest' })
})
onMounted(() => {
  document.addEventListener('pointerdown', onOutsidePointer)
  document.addEventListener('pointerdown', closeActions)
  window.addEventListener('resize', dismissMenu)
})
onBeforeUnmount(() => {
  observer?.disconnect()
  document.removeEventListener('pointerdown', onOutsidePointer)
  document.removeEventListener('pointerdown', closeActions)
  window.removeEventListener('resize', dismissMenu)
})
</script>

<template>
  <aside class="axis-sidebar" aria-label="会话侧边栏">
    <div class="axis-sidebar-header">
      <div class="axis-brand"><AppIcon small/><span>AXIS</span></div>
      <div class="sidebar-tools">
        <button type="button" class="axis-icon-button" aria-label="搜索聊天" title="搜索聊天 (⌘K)" @click="emit('search')"><Search :size="16"/></button>
        <details ref="more" @keydown.esc="more!.open = false">
          <summary class="axis-icon-button" aria-label="聊天列表选项" title="聊天列表选项"><Ellipsis :size="17"/></summary>
          <div class="axis-conversation-menu sidebar-menu">
            <button type="button" :disabled="loading || busy" @click="more!.open = false; emit('refresh')"><RefreshCw :size="15"/>刷新会话列表</button>
            <button type="button" @click="more!.open = false; emit('titles')"><WandSparkles :size="15"/>整理聊天标题</button>
          </div>
        </details>
      <button type="button" class="axis-icon-button axis-sidebar-toggle" aria-label="收起会话侧边栏" title="收起会话侧边栏" @click="emit('collapse')"><PanelLeftClose :size="17"/></button>
      </div>
    </div>
    <div class="axis-sidebar-actions">
      <button type="button" class="axis-new-chat" :disabled="busy || loading" @click="emit('create')">
        <LoaderCircle v-if="creating" :size="18" class="spinning"/><SquarePen v-else :size="18"/>
        <span>{{ creating ? '创建中…' : '新聊天' }}</span><kbd>{{ shortcut }}</kbd>
      </button>
    </div>
    <div class="axis-projects">
      <span>项目</span>
      <button type="button" class="axis-icon-button" aria-label="创建项目" title="创建项目" @click="emit('editProject', null)"><Plus :size="18"/></button>
    </div>
    <div ref="list" class="axis-recent-list" aria-label="项目和最近会话" :aria-busy="loading" @scroll="dismissMenu">
      <div v-if="projectError" class="axis-list-status" role="alert"><span>{{ projectError }}</span><button @click="emit('reloadProjects')">重试</button></div>
      <section v-for="group in groups" :key="group.project?.id ?? 'recent'" :aria-label="group.project?.name ?? '最近会话'">
        <div v-if="group.project" class="axis-project-row">
          <button type="button" class="axis-conversation-select" :aria-expanded="group.open" :title="group.project.name" @click="toggleProject(group.project.id)">
            <FolderOpen v-if="group.open" :size="16"/><Folder v-else :size="16"/><span>{{ group.project.name }}</span>
          </button>
          <button type="button" class="axis-icon-button" :aria-label="`在${group.project.name}新建会话`" title="新建会话" :disabled="busy || loading" @click="collapsed.delete(group.project.id); emit('create', group.project.id)"><Plus :size="16"/></button>
          <button type="button" class="axis-icon-button" :aria-label="`${group.project.name}项目设置`" title="项目设置" @click="emit('editProject', group.project)"><Settings :size="15"/></button>
        </div>
        <button v-else type="button" class="axis-recent-heading" :aria-expanded="group.open" @click="dismissMenu(); emit('toggleRecent')">
          <span>最近</span><ChevronDown :size="17" :class="{ 'axis-chevron-closed': !group.open }"/>
        </button>
        <div v-if="group.open" :class="{ 'axis-project-chats': group.project }">
      <div v-for="item in group.items" :key="item.id" class="axis-conversation" :class="{ 'axis-current': selectedId === item.id, 'axis-menu-open': menuId === item.id }">
        <button type="button" class="axis-conversation-select" :aria-current="selectedId === item.id ? 'true' : undefined" :title="item.title" @click="emit('select', item.id)">
          <span>{{ item.title }}</span>
          <LoaderCircle v-if="generatingIds.has(item.id)" :size="13" class="spinning" aria-label="正在生成回复"/>
        </button>
        <button type="button" class="axis-icon-button axis-conversation-more" :aria-label="`会话操作：${item.title}`" title="会话操作"
          aria-haspopup="menu" :aria-expanded="menuId === item.id" :aria-controls="menuId === item.id ? 'axis-conversation-menu' : undefined"
          :disabled="busy || loading" @click="openMenu($event, item.id)" @keydown.down.prevent="openMenu($event, item.id)" @keydown.up.prevent="openMenu($event, item.id, true)">
          <Ellipsis :size="17"/>
        </button>
      </div>
          <p v-if="!group.project && !group.items.length && !loading && !hasMore" class="axis-list-status">暂无会话</p>
          <p v-if="group.project && !group.items.length && !loading && !hasMore" class="axis-list-status">暂无聊天</p>
        </div>
      </section>
      <div v-if="error" class="axis-list-status" role="alert"><AlertCircle :size="15"/><span>{{ error }}</span><button type="button" :disabled="loading || busy" @click="items.length ? emit('more') : emit('refresh')">重试</button></div>
      <div v-else-if="loading" class="axis-list-status" role="status"><LoaderCircle :size="15" class="spinning"/>正在加载…</div>
      <div v-if="hasMore" ref="end" class="axis-list-end" aria-hidden="true"></div>
    </div>
    <div id="axis-conversation-menu" ref="menu" class="axis-conversation-menu" popover="manual" role="menu"
      :aria-label="menuItem ? `会话操作：${menuItem.title}` : '会话操作'" @keydown="navigateMenu">
      <button type="button" role="menuitem" tabindex="-1" @click="useMenu('rename')"><Pencil :size="15"/>重命名</button>
      <button type="button" role="menuitem" tabindex="-1" class="axis-menu-danger" :disabled="!menuItem || generatingIds.has(menuItem.id)" @click="useMenu('remove')"><Trash2 :size="15"/>删除</button>
    </div>
  </aside>
</template>

<style scoped>
.sidebar-tools { display:flex; margin-inline-start:auto; align-items:center; }
.sidebar-tools details { position:relative; }
.sidebar-tools summary { list-style:none; cursor:pointer; }
.sidebar-tools summary::-webkit-details-marker { display:none; }
.sidebar-menu { position:absolute; inset:30px -4px auto auto; z-index:15; }
</style>
