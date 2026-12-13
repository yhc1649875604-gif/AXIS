export type Theme = 'light' | 'dark' | 'system'
export type DesktopAction = 'new-conversation' | 'toggle-sidebar'
export interface DesktopPreferences {
  sidebarCollapsed: boolean
  recentExpanded: boolean
  theme: Theme
}
export interface ProjectGrant {
  id: string
  name: string
}
export interface ProjectRun {
  id: string
  project: string
}
export interface ProjectChange {
  issue?: string
  path: string
  created: boolean
  undone: boolean
  expired: boolean
  conflict: boolean
  unknown: boolean
  canUndo: boolean
  original: string | null
  current: string | null
  truncated: boolean
}
export interface ProjectUndoResult { path: string; error?: string }
export interface ReceiptCheck { checked: number; resolved: number; reason: string | null }
export interface DeviceStatus {
  id: string | null
  online: boolean
}
export type ArtifactFile = { artifactId: string } | { runId: number; path: string }

export interface DesktopBridge {
  platform: 'mac' | 'windows' | 'other'
  session: {
    restore(): Promise<string | null>
    set(token: string | null): Promise<void>
  }
  device: {
    status(): Promise<DeviceStatus>
    connect(): Promise<DeviceStatus>
    disconnect(): Promise<DeviceStatus>
    revoke(): Promise<DeviceStatus>
    projects(): Promise<ProjectGrant[]>
    addProject(): Promise<ProjectGrant[]>
    pickProject(): Promise<ProjectGrant | null>
    revokeProject(id: string): Promise<ProjectGrant[]>
    projectRuns(): Promise<ProjectRun[]>
    changeCount(run: string): Promise<number>
    reconcile(run: string): Promise<ReceiptCheck>
    changes(run: string): Promise<ProjectChange[]>
    undo(run: string, path: string | null): Promise<ProjectUndoResult[]>
  }
  artifacts: { open(artifactId: string): Promise<void>; save(file: ArtifactFile, suggestedName: string): Promise<boolean> }
  preferences: {
    read(): Promise<DesktopPreferences>
    setTheme(theme: Theme): Promise<void>
    setSidebar(collapsed: boolean): Promise<void>
    setRecent(expanded: boolean): Promise<void>
    onTheme(listener: (theme: 'light' | 'dark') => void): () => void
  }
  onAction(listener: (action: DesktopAction) => void): () => void
}
