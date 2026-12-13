import { app, dialog } from 'electron'
import type { BrowserWindow } from 'electron'
import { hostname } from 'node:os'
import { join } from 'node:path'
import type { DeviceStatus, ReceiptCheck } from '../shared/bridge'
import { DeviceIdentity } from './deviceIdentity'
import { ProjectFileError, ProjectFiles, projectOperations } from './projectFiles'

const heartbeatMs = 15_000
const reconnectDelays = [1_000, 5_000, heartbeatMs, heartbeatMs, heartbeatMs]
const deviceId = /^[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}$/

export class DeviceConnection {
  private active: WebSocket | null = null
  private reconnect?: ReturnType<typeof setTimeout>
  private attempt = 0
  private binding: string | null = null
  private online = false
  private proof: string | null = null
  private session: string | null = null
  private user: string | null = null
  private readonly projects = new ProjectFiles()
  private releasing = false

  status(): DeviceStatus {
    return { id: this.binding, online: this.online }
  }

  requestProof(authorization: string | null) {
    return this.online && this.session && authorization === `Bearer ${this.session}` ? this.proof : null
  }

  disconnect() {
    clearTimeout(this.reconnect)
    this.reconnect = undefined
    const socket = this.active
    this.attempt += 1
    this.active = null
    this.online = false
    this.proof = null
    this.session = null
    if (socket && socket.readyState < WebSocket.CLOSING) socket.close()
  }

  clear() {
    this.disconnect()
    this.binding = null
    this.user = null
  }

  async connect(origin: string, token: string, retry = 0): Promise<DeviceStatus> {
    this.disconnect()
    const attempt = this.attempt
    const identity = await DeviceIdentity.load(join(app.getPath('userData'), 'device'))
    if (attempt !== this.attempt) throw new Error('连接已取消。')
    const endpoint = new URL('/api/workspace/devices/connect', origin)
    endpoint.protocol = endpoint.protocol === 'https:' ? 'wss:' : 'ws:'
    const socket = new WebSocket(endpoint)
    this.active = socket
    return new Promise((resolve, reject) => {
      let claimedId: string | null = null
      let writeCheck: { nonce: string; finish: (allowed: boolean) => void } | undefined
      let heartbeat: ReturnType<typeof setInterval> | undefined
      let lastReply = Date.now()
      const failed = (transportLost = false) => {
        writeCheck?.finish(false)
        if (this.active === socket) {
          // Reconnect an established session only. Never re-enroll a device,
          // replay operations or undo an explicit disconnect / session change.
          const next = this.online ? 0 : retry
          const reconnect = transportLost && (this.online || retry > 0) && next < reconnectDelays.length
          this.disconnect()
          if (reconnect) {
            this.reconnect = setTimeout(() => {
              void this.connect(origin, token, next + 1).catch(() => {})
            }, reconnectDelays[next])
          }
        }
        clearTimeout(timeout)
        clearInterval(heartbeat)
        reject(new Error('桌面设备未通过验证或无法连接。请检查服务状态和设备授权。'))
      }
      const timeout = setTimeout(() => failed(true), 12_000)
      socket.addEventListener('error', () => failed(true))
      socket.addEventListener('close', event => failed([1006, 1012, 1013].includes(event.code)))
      socket.addEventListener('open', () => {
        if (this.active !== socket) return failed()
        socket.send(JSON.stringify({
          type: 'hello', access_token: token, public_key: identity.publicKey,
          display_name: hostname().slice(0, 80) || 'AXIS 桌面', enroll: retry === 0,
        }))
      }, { once: true })
      socket.addEventListener('message', event => {
        if (this.active !== socket) return failed()
        if (typeof event.data !== 'string' || event.data.length > 16384) return failed()
        try {
          const reply = JSON.parse(event.data)
          if (reply.type === 'challenge' && !claimedId && typeof reply.device_id === 'string' && deviceId.test(reply.device_id)) {
            if (retry && reply.device_id !== this.binding) return failed()
            claimedId = reply.device_id
            socket.send(JSON.stringify({ type: 'signature', signature: identity.signChallenge(reply.device_id, reply.nonce) }))
            return
          }
          if (reply.type === 'ready' && !this.online && claimedId && reply.device_id === claimedId) {
            clearTimeout(timeout)
            if (typeof reply.user_id !== 'string' || !/^[1-9][0-9]{0,18}$/.test(reply.user_id)) return failed()
            if (retry && reply.user_id !== this.user) return failed()
            this.binding = claimedId
            this.user = reply.user_id
            if (typeof reply.proof === 'string' && /^[A-Za-z0-9_-]{43}$/.test(reply.proof)) this.proof = reply.proof
            this.session = token
            this.online = true
            void this.sendProjects(socket).catch(() => failed())
            void this.releaseTerminalRuns(origin, token).catch(() => {})
            const ping = () => {
              if (this.active !== socket || socket.readyState !== WebSocket.OPEN || Date.now() - lastReply > 2 * heartbeatMs) return failed(true)
              socket.send('{"type":"heartbeat"}')
              void this.releaseTerminalRuns(origin, token).catch(() => {})
            }
            lastReply = Date.now()
            heartbeat = setInterval(ping, heartbeatMs)
            resolve(this.status())
            return
          }
          if (reply.type === 'locate' && this.online && claimedId && this.user) {
            const { nonce, target } = reply
            if (typeof nonce !== 'string' || !deviceId.test(nonce) || !target || typeof target !== 'object') return failed()
            const active = () => this.active === socket && this.online
            void this.projects.locate(this.user, claimedId, target, active)
              .then(data => { if (active()) socket.send(JSON.stringify({ type: 'file_result', nonce, data })) },
                error => { if (active()) socket.send(JSON.stringify({ type: 'file_result', nonce,
                  error: error instanceof ProjectFileError ? error.code : 'storage_unavailable' })) })
            return
          }
          if (reply.type === 'write_checked' && this.online) {
            if (writeCheck && writeCheck.nonce === reply.nonce) writeCheck.finish(reply.allowed === true)
            return
          }
          if (reply.type === 'file' && this.online && claimedId && this.user) {
            const { nonce, project, run, execution, operation, path, args } = reply
            if (typeof nonce !== 'string' || !deviceId.test(nonce) || typeof project !== 'string' ||
                typeof run !== 'string' || typeof execution !== 'string' || typeof path !== 'string' ||
                !projectOperations.includes(operation) || !args || typeof args !== 'object') return failed()
            const active = () => this.active === socket && this.online
            const beforeWrite = () => new Promise<boolean>(done => {
              if (!active() || writeCheck) return done(false)
              const timer = setTimeout(() => finish(false), 2500)
              const finish = (allowed: boolean) => {
                clearTimeout(timer)
                writeCheck = undefined
                done(allowed && active())
              }
              writeCheck = { nonce, finish }
              try { socket.send(JSON.stringify({ type: 'write_ready', nonce })) } catch { finish(false) }
            })
            void this.projects.dispatch(this.user, claimedId, run, execution, project, path, operation, args, active, beforeWrite)
              .then(data => { if (active()) socket.send(JSON.stringify({ type: 'file_result', nonce, data })) },
                error => { if (active()) socket.send(JSON.stringify({ type: 'file_result', nonce,
                  error: error instanceof ProjectFileError ? error.code : 'storage_unavailable' })) })
            return
          }
          if (reply.type === 'alive' && this.online) {
            lastReply = Date.now()
            return
          }
        } catch {
          return failed()
        }
        failed()
      })
    })
  }

  private current() {
    if (!this.online || !this.active || !this.user || !this.binding) throw new Error('请先连接已授权的桌面设备。')
    const socket = this.active
    return { socket, user: this.user, device: this.binding, active: () => this.active === socket && this.online }
  }

  private async sendProjects(socket: WebSocket) {
    if (this.active !== socket) return
    const { user, device, active } = this.current()
    const data = await this.projects.list(user, device)
    if (active()) socket.send(JSON.stringify({ type: 'projects', data, bound_receipts: true }))
  }

  listProjects() {
    const { user, device } = this.current()
    return this.projects.list(user, device)
  }

  async pickProject(window: BrowserWindow) {
    const { socket, user, device, active } = this.current()
    const selection = await dialog.showOpenDialog(window, {
      title: '授权 AXIS 访问本地目录', properties: ['openDirectory'],
      buttonLabel: '授权此目录', message: '当前账号的任务可读取和修改此目录内的受支持文本文件。',
    })
    if (!active()) throw new Error('设备连接已变化。')
    if (selection.canceled) return null
    const result = await this.projects.authorize(user, device, selection.filePaths[0])
    await this.sendProjects(socket)
    return result
  }

  async addProject(window: BrowserWindow) {
    await this.pickProject(window)
    return this.listProjects()
  }

  async revokeProject(project: string) {
    const { socket, user, device } = this.current()
    const result = await this.projects.revoke(user, device, project)
    await this.sendProjects(socket)
    return result
  }

  private async terminal(origin: string, token: string, device: string, run: string) {
    const response = await fetch(new URL(`/api/workspace/devices/${device}/runs/${run}/terminal`, origin), {
      headers: { Authorization: `Bearer ${token}` }, redirect: 'error', signal: AbortSignal.timeout(6000),
    })
    if (!response.ok) throw new Error('无法核实当前任务或设备授权。')
    const result = await response.json() as { terminal: boolean; backups_expired?: boolean }
    return { terminal: result.terminal === true, expired: result.terminal === true && result.backups_expired === true }
  }

  private async releaseTerminalRuns(origin: string, token: string) {
    if (this.releasing) return
    this.releasing = true
    try {
      const { user, device, active } = this.current()
      for (const run of await this.projects.activeRuns(user, device)) {
        if (!active()) break
        const status = await this.terminal(origin, token, device, run).catch(() => null)
        if (status?.expired) await this.expire(origin, token, user, device, run, active)
        else if (status?.terminal) await this.projects.release(user, device, run, active)
      }
    } finally {
      this.releasing = false
    }
  }

  private async expire(origin: string, token: string, user: string, device: string, run: string, active: () => boolean) {
    await this.projects.expire(user, device, run, active)
    if (!active()) return
    const response = await fetch(new URL(`/api/workspace/devices/${device}/runs/${run}/backup-release`, origin), {
      method: 'POST', headers: { Authorization: `Bearer ${token}` },
      redirect: 'error', signal: AbortSignal.timeout(19000),
    }).catch(() => null)
    if (response?.ok) await this.projects.acknowledgeExpiry(user, device, run, active)
  }

  projectRuns() {
    const { user, device } = this.current()
    return this.projects.changedRuns(user, device)
  }

  changeCount(run: string) {
    if (!this.user || !this.binding) return 0
    return this.projects.changeCount(this.user, this.binding, run)
  }

  async reconcile(origin: string, token: string, run: string): Promise<ReceiptCheck> {
    const { device, active } = this.current()
    if (!/^[1-9][0-9]{0,18}$/.test(run)) throw new Error('任务编号无效。')
    const response = await fetch(new URL(`/api/workspace/devices/${device}/runs/${run}/reconcile`, origin), {
      method: 'POST', headers: { Authorization: `Bearer ${token}` },
      redirect: 'error', signal: AbortSignal.timeout(19000),
    })
    if (!active() || !response.ok) throw new Error('暂时无法核实原设备记录。')
    if (response.status === 204) return { checked: 0, resolved: 0, reason: 'unconfirmed' }
    const report = await response.json() as ReceiptCheck
    if (!active() || !Number.isSafeInteger(report.checked) || !Number.isSafeInteger(report.resolved) ||
        report.resolved < 0 || report.resolved > report.checked) throw new Error('核实结果不可用。')
    return report
  }

  async inspectRun(origin: string, token: string, run: string, path?: string | null) {
    const { user, device, active } = this.current()
    if (!/^[1-9][0-9]{0,18}$/.test(run)) throw new Error('任务编号无效。')
    const status = await this.terminal(origin, token, device, run)
    if (!active()) throw new Error('设备连接已变化。')
    if (status.expired) await this.expire(origin, token, user, device, run, active)
    if (path !== undefined) {
      if (status.expired) throw new Error('本地撤销备份已过期。')
      if (!status.terminal) throw new Error('任务仍有在途或待核查操作。')
      return this.projects.undo(user, device, run, path, active)
    }
    return this.projects.inspect(user, device, run, status.terminal, active)
  }

  async revoke(origin: string, token: string) {
    if (!this.binding) throw new Error('请先验证此设备。')
    const binding = this.binding
    const response = await fetch(new URL(`/api/workspace/devices/${binding}`, origin), {
      method: 'DELETE', headers: { Authorization: `Bearer ${token}` },
      redirect: 'error', signal: AbortSignal.timeout(6000),
    })
    if (!response.ok) throw new Error('设备撤销失败，请检查登录状态并重试。')
    if (this.binding === binding) this.clear()
    return this.status()
  }
}
