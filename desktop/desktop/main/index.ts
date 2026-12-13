import { app, BrowserWindow, ipcMain, Menu, nativeTheme, net, protocol, session, shell } from 'electron'
import type { IpcMainInvokeEvent, MenuItemConstructorOptions } from 'electron'
import { resolve, sep } from 'node:path'
import { pathToFileURL } from 'node:url'
import { backendOrigin, forwardBackend, jsonError } from './backend'
import { DeviceConnection } from './deviceConnection'
import { minWindow, settingsStore } from './settings'
import { createUploads } from './uploads'
import { openArtifact, saveArtifact } from './artifactFiles'
import type { ArtifactFile } from '../shared/bridge'
import type { DesktopAction, Theme } from '../shared/bridge'

const host = 'axis://app'
const mac = process.platform === 'darwin'
app.setName('AXIS')
app.setAppUserModelId('com.axis.workbench')
protocol.registerSchemesAsPrivileged([{
  scheme: 'axis', privileges: { standard: true, secure: true, supportFetchAPI: true, stream: true, codeCache: true },
}])
if (!app.isPackaged && process.env.AXIS_USER_DATA) app.setPath('userData', resolve(process.env.AXIS_USER_DATA))

let window: BrowserWindow | null = null
let sessionToken: string | null = null
const uploads = createUploads(() => sessionToken)
const device = new DeviceConnection()
let requests = new AbortController()
let artifactSession = new AbortController()
let savingArtifact = false
let openingArtifact = false
const devServer = !app.isPackaged ? process.env.ELECTRON_RENDERER_URL : undefined
const rendererRoot = resolve(__dirname, '../renderer')
let origin: string
let settings: ReturnType<typeof settingsStore>

function isAppPage(value: string) {
  const url = new URL(value)
  return url.protocol === 'axis:' && url.host === 'app' && url.pathname === '/' && !url.username && !url.password
}
function authorized(event: IpcMainInvokeEvent) {
  const frame = event.senderFrame
  if (!window || event.sender !== window.webContents || !frame || frame !== event.sender.mainFrame || !isAppPage(frame.url)) {
    throw new Error('IPC 来源无效。')
  }
}
function themeColors() {
  return nativeTheme.shouldUseDarkColors ? { color: '#191919', symbolColor: '#eeeeed' } : { color: '#ffffff', symbolColor: '#252522' }
}
function applyTheme(theme: Theme) {
  settings.state.theme = theme
  nativeTheme.themeSource = theme
  settings.save()
  sendTheme()
}
function sendTheme() {
  if (!window || window.isDestroyed()) return
  if (!mac) window.setTitleBarOverlay({ ...themeColors(), height: 38 })
  window.setBackgroundColor(themeColors().color)
  window.webContents.send('preferences:theme', nativeTheme.shouldUseDarkColors ? 'dark' : 'light')
}
function action(action: DesktopAction) {
  if (window && !window.isDestroyed()) window.webContents.send('window:action', action)
}
function setupMenu() {
  const menus: MenuItemConstructorOptions[] = [
    ...(mac ? [{ role: 'appMenu' as const }] : []),
    { label: '文件', submenu: [
      { label: '新聊天', accelerator: 'CmdOrCtrl+N', click: () => action('new-conversation') },
      { type: 'separator' }, { role: 'close', label: '关闭窗口' },
    ] },
    { role: 'editMenu', label: '编辑' },
    { label: '显示', submenu: [
      { label: '切换会话侧边栏', accelerator: 'CmdOrCtrl+B', click: () => action('toggle-sidebar') },
      { label: '外观', submenu: [
        { label: '深色', type: 'radio', checked: settings.state.theme === 'dark', click: () => applyTheme('dark') },
        { label: '浅色', type: 'radio', checked: settings.state.theme === 'light', click: () => applyTheme('light') },
        { label: '跟随系统', type: 'radio', checked: settings.state.theme === 'system', click: () => applyTheme('system') },
      ] },
      { role: 'togglefullscreen', label: '切换全屏' },
      ...(!app.isPackaged ? [{ role: 'reload' as const }, { role: 'toggleDevTools' as const }] : []),
    ] },
    { role: 'windowMenu', label: '窗口' },
  ]
  Menu.setApplicationMenu(Menu.buildFromTemplate(menus))
}
function bindIpc() {
  ipcMain.handle('session:restore', event => { authorized(event); return sessionToken })
  ipcMain.handle('session:set', (event, token: unknown) => {
    authorized(event)
    if (token !== null && (typeof token !== 'string' || token.length > 8192 || !/^[\w-]+\.[\w-]+\.[\w-]+$/.test(token))) {
      throw new TypeError('登录凭证格式无效。')
    }
    if (token !== sessionToken) {
      artifactSession.abort()
      artifactSession = new AbortController()
      uploads.clear()
      device.clear()
    }
    sessionToken = token
  })
  ipcMain.handle('artifact:save', async (event, file: ArtifactFile, suggestedName: unknown) => {
    authorized(event)
    if (!sessionToken || typeof suggestedName !== 'string' || suggestedName.length > 255) throw new Error('保存请求无效。')
    if (savingArtifact) throw new Error('已有文件正在保存。')
    savingArtifact = true
    try {
      return await saveArtifact(window!, origin, sessionToken, file, suggestedName,
        AbortSignal.any([requests.signal, artifactSession.signal]))
    } finally { savingArtifact = false }
  })
  ipcMain.handle('artifact:open', async (event, artifactId: unknown) => {
    authorized(event)
    if (!sessionToken) throw new Error('请先登录。')
    if (openingArtifact) throw new Error('已有产物正在打开。')
    openingArtifact = true
    try {
      await openArtifact(origin, sessionToken, artifactId, AbortSignal.any([requests.signal, artifactSession.signal]))
    } finally { openingArtifact = false }
  })
  ipcMain.handle('device:status', event => { authorized(event); return device.status() })
  ipcMain.handle('device:connect', event => {
    authorized(event)
    if (!sessionToken) throw new Error('请先登录。')
    return device.connect(origin, sessionToken)
  })
  ipcMain.handle('device:disconnect', event => {
    authorized(event)
    device.disconnect()
    return device.status()
  })
  ipcMain.handle('device:revoke', event => {
    authorized(event)
    if (!sessionToken) throw new Error('请先登录。')
    return device.revoke(origin, sessionToken)
  })
  ipcMain.handle('device:projects', event => { authorized(event); return device.listProjects() })
  ipcMain.handle('device:project-add', event => { authorized(event); return device.addProject(window!) })
  ipcMain.handle('device:project-pick', event => { authorized(event); return device.pickProject(window!) })
  ipcMain.handle('device:project-revoke', (event, project: unknown) => {
    authorized(event)
    if (typeof project !== 'string' || !/^[0-9a-f-]{36}$/.test(project)) throw new TypeError('目录授权标识无效。')
    return device.revokeProject(project)
  })
  ipcMain.handle('device:project-runs', event => {
    authorized(event)
    return sessionToken ? device.projectRuns() : []
  })
  ipcMain.handle('device:project-change-count', (event, run: unknown) => {
    authorized(event)
    if (!sessionToken || typeof run !== 'string') return 0
    return device.changeCount(run)
  })
  ipcMain.handle('device:project-reconcile', (event, run: unknown) => {
    authorized(event)
    if (!sessionToken || typeof run !== 'string') throw new Error('任务或登录状态无效。')
    return device.reconcile(origin, sessionToken, run)
  })
  ipcMain.handle('device:project-changes', (event, run: unknown) => {
    authorized(event)
    if (!sessionToken || typeof run !== 'string') throw new Error('任务或登录状态无效。')
    return device.inspectRun(origin, sessionToken, run)
  })
  ipcMain.handle('device:project-undo', (event, run: unknown, path: unknown) => {
    authorized(event)
    if (!sessionToken || typeof run !== 'string' || (path !== null && (typeof path !== 'string' || path.length > 1024))) {
      throw new Error('撤销请求无效。')
    }
    return device.inspectRun(origin, sessionToken, run, path as string | null)
  })
  ipcMain.handle('preferences:read', event => {
    authorized(event)
    const { sidebarCollapsed, recentExpanded, theme } = settings.state
    return { sidebarCollapsed, recentExpanded, theme }
  })
  ipcMain.handle('preferences:theme-set', (event, value: unknown) => {
    authorized(event)
    if (value !== 'dark' && value !== 'light' && value !== 'system') throw new TypeError('外观选项无效。')
    applyTheme(value)
    setupMenu()
  })
  ipcMain.handle('preferences:sidebar', (event, value: unknown) => {
    authorized(event)
    if (typeof value !== 'boolean') throw new TypeError('侧边栏状态无效。')
    settings.state.sidebarCollapsed = value
    settings.save()
  })
  ipcMain.handle('preferences:recent', (event, value: unknown) => {
    authorized(event)
    if (typeof value !== 'boolean') throw new TypeError('最近会话状态无效。')
    settings.state.recentExpanded = value
    settings.save()
  })
}

async function serve(request: Request) {
  const url = new URL(request.url)
  if (url.host !== 'app' || url.username || url.password) return new Response(null, { status: 404 })
  if (url.pathname.startsWith('/backend/') || url.pathname.startsWith('/__axis_upload/')) {
    if (request.headers.get('Sec-Fetch-Dest') && request.headers.get('Sec-Fetch-Dest') !== 'empty') return jsonError(403, '请求来源无效。')
    if (url.pathname.startsWith('/__axis_upload/')) return uploads.upload(request, url.pathname.slice('/__axis_upload/'.length))
    return uploads.capture(request, url.pathname, () => forwardBackend(request, url, origin, requests.signal,
      /^\/backend\/conversations\/(projects(?:\/[^/]+)?|[0-9]+\/(chat|queue))$/.test(url.pathname)
        ? device.requestProof(request.headers.get('Authorization')) : null))
  }
  if (request.method !== 'GET') return new Response(null, { status: 405 })
  let source: string
  if (devServer) {
    const local = new URL(devServer)
    // Vite 只绑定本机，保持自定义协议作为窗口的唯一可信来源。
    if (local.hostname !== '127.0.0.1') return new Response(null, { status: 403 })
    source = `${local.origin}${url.pathname}${url.search}`
  } else {
    const path = resolve(rendererRoot, `.${decodeURIComponent(url.pathname === '/' ? '/index.html' : url.pathname)}`)
    if (!path.startsWith(`${rendererRoot}${sep}`)) return new Response(null, { status: 404 })
    source = pathToFileURL(path).href
  }
  try {
    const resource = await net.fetch(source, { redirect: 'error' })
    const headers = new Headers(resource.headers)
    headers.set('X-Content-Type-Options', 'nosniff')
    if (url.pathname === '/') {
      const hmr = devServer ? ` ws://${new URL(devServer).host}` : ''
      headers.set('Content-Security-Policy', [
        "default-src 'none'", "script-src 'self'", "style-src 'self' 'unsafe-inline'",
        `connect-src 'self'${hmr}`, "img-src 'self' blob: data:", "media-src 'self' blob:", "font-src 'self'",
        "base-uri 'none'", "form-action 'none'", "worker-src 'self'", "frame-src 'none'", "frame-ancestors 'none'", "object-src 'none'",
      ].join('; '))
    }
    return new Response(resource.body, { status: resource.status, headers })
  } catch { return new Response(null, { status: 404 }) }
}

function createWindow() {
  const state = settings.state
  const icon = app.isPackaged ? resolve(process.resourcesPath, 'axis-icon.png') : resolve(__dirname, '../../build/icon.png')
  const created = new BrowserWindow({
    icon,
    width: 1200, height: 720, ...state.bounds, minWidth: minWindow.width, minHeight: minWindow.height,
    show: false, title: 'AXIS', backgroundColor: themeColors().color,
    titleBarStyle: 'hidden', autoHideMenuBar: true,
    ...(mac ? { trafficLightPosition: { x: 14, y: 13 } } : { titleBarOverlay: { ...themeColors(), height: 38 } }),
    webPreferences: {
      preload: resolve(__dirname, '../preload/index.cjs'), contextIsolation: true, sandbox: true,
      nodeIntegration: false, webSecurity: true, spellcheck: false, devTools: !app.isPackaged,
    },
  })
  window = created
  settings.track(created)
  const contents = created.webContents
  contents.on('will-attach-webview', event => event.preventDefault())
  contents.on('will-frame-navigate', event => {
    if (!event.isMainFrame) event.preventDefault()
  })
  contents.setWindowOpenHandler(() => ({ action: 'deny' }))
  contents.on('will-navigate', event => {
    if (isAppPage(event.url)) return
    event.preventDefault()
    // 用户点击 Markdown 链接时交给系统浏览器。应用窗口始终停留在自有内容。
    const url = new URL(event.url)
    if (['http:', 'https:'].includes(url.protocol) && !url.username && !url.password) void shell.openExternal(url.href).catch(() => {})
  })
  contents.on('did-start-navigation', details => {
    if (details.isMainFrame && !details.isSameDocument) {
      requests.abort()
      requests = new AbortController()
      uploads.clear()
    }
  })
  created.once('ready-to-show', () => {
    if (state.maximized) created.maximize()
    created.show()
  })
  created.on('closed', () => {
    sessionToken = null
    device.clear()
    requests.abort()
    requests = new AbortController()
    uploads.clear()
    if (window === created) window = null
  })
  void created.loadURL(`${host}/`)
}

if (!app.requestSingleInstanceLock()) app.quit()
else {
  app.on('second-instance', () => { if (window?.isMinimized()) window.restore(); window?.focus() })
  app.whenReady().then(() => {
    origin = backendOrigin()
    settings = settingsStore()
    nativeTheme.themeSource = settings.state.theme
    nativeTheme.on('updated', sendTheme)
    session.defaultSession.setPermissionRequestHandler((_contents, _permission, respond) => respond(false))
    session.defaultSession.setPermissionCheckHandler(() => false)
    protocol.handle('axis', serve)
    bindIpc()
    setupMenu()
    if (mac) app.dock?.setIcon(app.isPackaged ? resolve(process.resourcesPath, 'axis-icon.png') : resolve(__dirname, '../../build/icon.png'))
    createWindow()
    app.on('activate', () => { if (!window) createWindow() })
  }).catch((error: Error) => { console.error(error.message); app.exit(1) })
  app.on('window-all-closed', () => { if (!mac) app.quit() })
}
