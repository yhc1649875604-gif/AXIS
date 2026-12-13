import { app, screen } from 'electron'
import type { BrowserWindow, Rectangle } from 'electron'
import { readFileSync, writeFileSync, renameSync, mkdirSync } from 'node:fs'
import { join } from 'node:path'
import type { DesktopPreferences } from '../shared/bridge'

const minimum = { width: 760, height: 530 }
export const minWindow = minimum
interface Settings extends DesktopPreferences {
  bounds?: Rectangle
  maximized: boolean
}

export function settingsStore() {
  const directory = app.getPath('userData')
  const path = join(directory, 'window.json')
  let saved: Partial<Settings> = {}
  try { saved = JSON.parse(readFileSync(path, 'utf8')) ?? {} } catch { /* 首次启动或配置损坏。 */ }
  const state: Settings = {
    sidebarCollapsed: saved.sidebarCollapsed === true,
    recentExpanded: saved.recentExpanded !== false,
    theme: saved.theme === 'light' || saved.theme === 'system' ? saved.theme : 'dark',
    maximized: saved.maximized === true,
  }
  const rect = saved.bounds
  if (rect && [rect.x, rect.y, rect.width, rect.height].every(Number.isSafeInteger)) {
    const display = screen.getDisplayMatching(rect).workArea
    const width = Math.min(Math.max(rect.width, minimum.width), Math.max(minimum.width, display.width))
    const height = Math.min(Math.max(rect.height, minimum.height), Math.max(minimum.height, display.height))
    const x = Math.max(display.x, Math.min(rect.x, display.x + display.width - width))
    const y = Math.max(display.y, Math.min(rect.y, display.y + display.height - height))
    state.bounds = { x, y, width, height }
  }
  function save() {
    try {
      mkdirSync(directory, { recursive: true })
      writeFileSync(`${path}.tmp`, JSON.stringify(state), { mode: 0o600 })
      renameSync(`${path}.tmp`, path)
    } catch { console.warn('AXIS 无法保存窗口设置。') }
  }
  function track(window: BrowserWindow) {
    let timer: ReturnType<typeof setTimeout> | undefined
    function write() {
      clearTimeout(timer)
      state.bounds = window.getNormalBounds()
      state.maximized = window.isMaximized()
      save()
    }
    function defer() {
      clearTimeout(timer)
      timer = setTimeout(write, 250)
    }
    window.on('resize', defer)
    window.on('move', defer)
    window.on('maximize', defer)
    window.on('unmaximize', defer)
    window.on('close', write)
  }
  return { state, save, track }
}
