import { contextBridge, ipcRenderer } from 'electron'
import type { DesktopBridge } from '../shared/bridge'

const desktop: DesktopBridge = {
  platform: process.platform === 'darwin' ? 'mac' : process.platform === 'win32' ? 'windows' : 'other',
  session: {
    restore: () => ipcRenderer.invoke('session:restore'),
    set: token => ipcRenderer.invoke('session:set', token),
  },
  device: {
    status: () => ipcRenderer.invoke('device:status'),
    connect: () => ipcRenderer.invoke('device:connect'),
    disconnect: () => ipcRenderer.invoke('device:disconnect'),
    revoke: () => ipcRenderer.invoke('device:revoke'),
    projects: () => ipcRenderer.invoke('device:projects'),
    addProject: () => ipcRenderer.invoke('device:project-add'),
    pickProject: () => ipcRenderer.invoke('device:project-pick'),
    revokeProject: id => ipcRenderer.invoke('device:project-revoke', id),
    projectRuns: () => ipcRenderer.invoke('device:project-runs'),
    changeCount: run => ipcRenderer.invoke('device:project-change-count', run),
    reconcile: run => ipcRenderer.invoke('device:project-reconcile', run),
    changes: run => ipcRenderer.invoke('device:project-changes', run),
    undo: (run, path) => ipcRenderer.invoke('device:project-undo', run, path),
  },
  artifacts: { open: artifactId => ipcRenderer.invoke('artifact:open', artifactId), save: (file, suggestedName) => ipcRenderer.invoke('artifact:save', file, suggestedName) },
  preferences: {
    read: () => ipcRenderer.invoke('preferences:read'),
    setTheme: theme => ipcRenderer.invoke('preferences:theme-set', theme),
    setSidebar: collapsed => ipcRenderer.invoke('preferences:sidebar', collapsed),
    setRecent: expanded => ipcRenderer.invoke('preferences:recent', expanded),
    onTheme: listener => {
      const handler = (_event: unknown, theme: 'light' | 'dark') => listener(theme)
      ipcRenderer.on('preferences:theme', handler)
      return () => ipcRenderer.removeListener('preferences:theme', handler)
    },
  },
  onAction: listener => {
    const handler = (_event: unknown, action: Parameters<typeof listener>[0]) => listener(action)
    ipcRenderer.on('window:action', handler)
    return () => ipcRenderer.removeListener('window:action', handler)
  },
}
contextBridge.exposeInMainWorld('axis', desktop)
