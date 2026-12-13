import { app, safeStorage } from 'electron'
import { execFile } from 'node:child_process'
import { createHash, randomUUID } from 'node:crypto'
import { lstat, mkdir, open, readFile, realpath, rename, unlink } from 'node:fs/promises'
import { basename, isAbsolute, join, parse, relative, resolve, sep } from 'node:path'
import type { ProjectGrant } from '../shared/bridge'

type DirectoryIdentity = { device: number; inode: string }
type LocalDocument = { content: string; sha256: string; mode: number; fileIdentity?: string }
type Grant = ProjectGrant & { root: string; identity: DirectoryIdentity }
type Change = {
  path: string
  initial: LocalDocument | null
  head: string | null
  headIdentity?: string
  pending?: { id: string; before: string | null; after: string | null; undo: boolean }
  undone?: boolean
}
type RunRecord = {
  project: string; root: string; active: boolean; expired?: boolean; releaseAcknowledged?: boolean
  expiredExecutions?: string[]; changes: Record<string, Change>; receipts: Record<string, string>
  // A binding ties a native receipt to the original attempt and target, not just its bytes.
  bindings?: Record<string, string>; notStarted?: Record<string, string>
}
const systemLocations = ['desktop', 'downloads', 'documents'] as const

type Journal = { grants: Grant[]; runs: Record<string, RunRecord>; latest: Record<string, string> }
const readOperations = ['list', 'read', 'search', 'stage_test']
export const projectOperations = [...readOperations, 'edit', 'create', 'write', 'copy', 'status', 'backup_release'] as const
type NativeResponse = { identity?: DirectoryIdentity; document?: LocalDocument; entries?: { path: string; kind: string; size: number }[]; truncated?: boolean; error?: string }

const windows = process.platform === 'win32'
const supportedPlatform = windows || process.platform === 'darwin'
const maxJournal = 8 * 1024 * 1024
const uuid = /^[a-f0-9]{8}(?:-[a-f0-9]{4}){3}-[a-f0-9]{12}$/
const id = /^[1-9][0-9]{0,18}$/
const sha = (text: string) => createHash('sha256').update(text).digest('hex')

export class ProjectFileError extends Error {
  constructor(readonly code: string) { super(code) }
}

function within(path: string, root: string) {
  const relation = relative(root, path)
  return relation === '' || (!relation.startsWith(`..${sep}`) && relation !== '..' && !isAbsolute(relation))
}

function native(operation: string, grant: Pick<Grant, 'root' | 'identity'>, fields: Record<string, unknown> = {}) {
  if (!supportedPlatform) throw new ProjectFileError('unsupported_platform')
  const filename = windows ? 'axis-project-files.exe' : 'axis-project-files'
  const executable = app.isPackaged ? join(process.resourcesPath, filename) : resolve(__dirname, '../native', filename)
  return new Promise<NativeResponse>((done, failed) => {
    const child = execFile(executable, [], { timeout: 5000, maxBuffer: 2 * 1024 * 1024, windowsHide: true }, (error, stdout) => {
      if (error) return failed(new ProjectFileError('storage_unavailable'))
      try {
        const reply = JSON.parse(stdout) as NativeResponse
        if (reply.error) return failed(new ProjectFileError(reply.error))
        done(reply)
      } catch {
        failed(new ProjectFileError('storage_unavailable'))
      }
    })
    child.stdin?.on('error', () => failed(new ProjectFileError('storage_unavailable')))
    child.stdin?.end(JSON.stringify({ operation, ...grant, ...fields }))
  })
}

// This helper is only used after ruling out a previous receipt or unresolved intent.
// Even if the OS permission prompt outlives this read, it cannot perform a write.
async function readBeforeWrite(grant: Grant, path: string) {
  try {
    return (await native('read', grant, { path })).document ?? null
  } catch (error) {
    if (error instanceof ProjectFileError && error.code !== 'storage_unavailable') throw error
    throw new ProjectFileError('workspace_unavailable_before_write')
  }
}

export class ProjectFiles {
  private queue: Promise<unknown> = Promise.resolve()

  private serial<T>(operation: () => Promise<T>) {
    const next = this.queue.then(operation)
    this.queue = next.catch(() => {})
    return next
  }

  private folder(user: string, device: string) {
    if (!id.test(user) || !uuid.test(device)) throw new ProjectFileError('device_denied')
    return join(app.getPath('userData'), 'project-records', `${user}-${device}`)
  }

  private async load(folder: string): Promise<Journal> {
    try {
      const dir = await lstat(folder)
      if (!dir.isDirectory() || (!windows && (dir.mode & 0o077))) throw new ProjectFileError('journal_unavailable')
      const filename = join(folder, 'records.json')
      const info = await lstat(filename)
      if (!info.isFile() || info.nlink !== 1 || (!windows && (info.mode & 0o077)) || info.size > maxJournal) {
        throw new ProjectFileError('journal_unavailable')
      }
      const bytes = await readFile(filename)
      if (windows && !safeStorage.isEncryptionAvailable()) throw new ProjectFileError('journal_unavailable')
      return JSON.parse(windows ? safeStorage.decryptString(bytes) : bytes.toString('utf8')) as Journal
    } catch (error) {
      if ((error as NodeJS.ErrnoException).code !== 'ENOENT') throw error
      return { grants: [], runs: {}, latest: {} }
    }
  }

  private async persist(folder: string, journal: Journal) {
    if (windows && !safeStorage.isEncryptionAvailable()) throw new ProjectFileError('journal_unavailable')
    const serialized = JSON.stringify(journal)
    const data = windows ? safeStorage.encryptString(serialized) : Buffer.from(serialized)
    if (data.length > maxJournal) throw new ProjectFileError('backup_capacity_exceeded')
    await mkdir(folder, { mode: 0o700, recursive: true })
    const info = await lstat(folder)
    if (!info.isDirectory() || (!windows && (info.mode & 0o077))) throw new ProjectFileError('journal_unavailable')
    const draft = join(folder, `.record-${randomUUID()}`)
    try {
      const file = await open(draft, 'wx', 0o600)
      try {
        await file.writeFile(data)
        await file.sync()
      } finally {
        await file.close()
      }
      await rename(draft, join(folder, 'records.json'))
      if (!windows) {
        const parent = await open(folder, 'r')
        try { await parent.sync() } finally { await parent.close() }
      }
    } finally {
      await unlink(draft).catch(() => {})
    }
  }

  list(user: string, device: string) {
    return this.serial(async () => (await this.load(this.folder(user, device))).grants.map(({ id, name }) => ({ id, name })))
  }

  locate(user: string, device: string, target: Record<string, unknown>, active: () => boolean) {
    return this.serial(async () => {
      if (!active()) throw new ProjectFileError('device_denied')
      const { grants } = await this.load(this.folder(user, device))
      const { grant, location, path } = target
      let absolute: string | undefined
      if (typeof grant !== 'string') {
        if (typeof path !== 'string' || path.length > 1024 || path.includes('\0') ||
            path.split(/[\\/]/).some(part => part === '..')) throw new ProjectFileError('unsafe_path')
        if (location === 'absolute' && isAbsolute(path)) {
          // Device namespace paths and UNC shares are outside the local-directory flow.
          if (windows && !/^[A-Za-z]:[\\/]/.test(path)) throw new ProjectFileError('unsafe_path')
          absolute = resolve(path)
        } else if (systemLocations.some(item => item === location) && !isAbsolute(path) &&
                   !(windows && path.includes(':'))) {
          const base = app.getPath(location as typeof systemLocations[number])
          absolute = resolve(base, path)
          if (!within(absolute, base)) throw new ProjectFileError('unsafe_path')
        } else throw new ProjectFileError('unsafe_path')
      }
      const selected = absolute === undefined ? grants.find(item => item.id === grant) : grants
        .filter(item => within(absolute!, item.root)).sort((a, b) => b.root.length - a.root.length)[0]
      if (!selected) {
        if (typeof grant === 'string') throw new ProjectFileError('authorization_changed')
        return { authorized: false, location }
      }
      const identity = (await native('identify', selected)).identity
      if (!active() || !identity || identity.device !== selected.identity.device || identity.inode !== selected.identity.inode) {
        throw new ProjectFileError('authorization_changed')
      }
      return { authorized: true, project: selected.id,
        path: absolute === undefined ? '' : relative(selected.root, absolute).split(sep).join('/') }
    })
  }

  authorize(user: string, device: string, selection: string) {
    return this.serial(async () => {
      if (!supportedPlatform) throw new ProjectFileError('unsupported_platform')
      const root = windows ? resolve(selection) : await realpath(selection)
      const home = await realpath(app.getPath('home'))
      const appData = await realpath(app.getPath('userData'))
      const forbidden = [appData, join(home, windows ? 'AppData' : 'Library'), join(home, '.codex'), join(home, 'Python-ai/FastAPIProject'), join(home, 'Python-ai/fastapi-workbench')]
      const base = windows ? parse(root).root : home
      const hidden = relative(base, root).split(sep).some(part => part.startsWith('.'))
      if (root === base || root === home || (!windows && !within(root, home)) || hidden ||
          forbidden.some(path => within(root, path) || within(path, root))) {
        throw new ProjectFileError('directory_not_allowed')
      }
      const identity = (await native('identify', { root, identity: { device: 0, inode: '' } })).identity
      if (!identity) throw new ProjectFileError('storage_unavailable')
      const folder = this.folder(user, device)
      const journal = await this.load(folder)
      const previous = journal.grants.find(grant => grant.identity.device === identity.device && grant.identity.inode === identity.inode)
      if (previous) return { id: previous.id, name: previous.name }
      if (journal.grants.length >= 16) throw new ProjectFileError('directory_limit')
      const grant = { id: randomUUID(), name: basename(root).slice(0, 100) }
      journal.grants.push({ ...grant, root, identity })
      await this.persist(folder, journal)
      return grant
    })
  }

  revoke(user: string, device: string, project: string) {
    return this.serial(async () => {
      const folder = this.folder(user, device)
      const journal = await this.load(folder)
      journal.grants = journal.grants.filter(grant => grant.id !== project)
      await this.persist(folder, journal)
      return journal.grants.map(({ id, name }) => ({ id, name }))
    })
  }

  dispatch(user: string, device: string, run: string, execution: string, project: string, path: string,
           operation: typeof projectOperations[number], args: Record<string, unknown>, active: () => boolean,
           beforeWrite?: () => Promise<boolean>) {
    return this.serial(async () => {
      if (!active() || !id.test(run) || !uuid.test(execution)) throw new ProjectFileError('device_denied')
      const folder = this.folder(user, device)
      const journal = await this.load(folder)
      const existing = Object.hasOwn(journal.runs, run) ? journal.runs[run] : undefined
      const binding = typeof args.binding === 'string' && /^[a-f0-9]{64}$/.test(args.binding) ? args.binding : undefined
      if (operation === 'backup_release') {
        const released = existing?.expired === true &&
          !Object.values(existing.changes).some(change => change.pending || (change.initial?.content ?? '') !== '') &&
          Object.keys(existing.receipts).length === 0
        return { released, executions: released ? existing.expiredExecutions ?? [] : [] }
      }
      if (operation === 'status') {
        if (!existing || !binding) return { confirmed: false }
        const grant = journal.grants.find(item => item.id === existing.project)
        if (!grant || grant.id !== project) throw new ProjectFileError('authorization_changed')
        if (existing.notStarted?.[execution] === binding) return { project, binding, not_started: true }
        const receipt = existing.receipts[execution]
        if (!receipt || existing.bindings?.[execution] !== binding) return { confirmed: false }
        const change = Object.hasOwn(existing.changes, path) && existing.changes[path]
        if (!change || change.pending || change.undone || change.head !== receipt || !change.headIdentity ||
            journal.latest[this.changeKey(grant, path)] !== run) return { confirmed: false }
        const current = (await native('read', grant, { path })).document
        if (!active() || !current || current.sha256 !== receipt || current.mode !== this.headMode(change) ||
            current.fileIdentity !== change.headIdentity) throw new ProjectFileError('content_conflict')
        return { project: grant.id, sha256: receipt, confirmed: true, binding }
      }
      if (!uuid.test(project)) throw new ProjectFileError('device_denied')
      const grant = journal.grants.find(item => item.id === project)
      if (!grant) throw new ProjectFileError('authorization_changed')
      if (operation === 'stage_test') {
        const versions = args.versions
        if (!versions || typeof versions !== 'object' || Array.isArray(versions)) throw new ProjectFileError('invalid_operation')
        const requested = Object.entries(versions)
        if (!requested.length || requested.length > 8) throw new ProjectFileError('capacity_exceeded')
        const data = []
        let bytes = 0
        for (const [source, expected] of requested) {
          if (!active()) throw new ProjectFileError('device_denied')
          const observed = (await native('read', grant, { path: source })).document
          if (!observed || observed.sha256 !== expected) throw new ProjectFileError('content_conflict')
          bytes += Buffer.byteLength(observed.content)
          if (bytes > 128 * 1024) throw new ProjectFileError('capacity_exceeded')
          data.push([source, observed.content])
        }
        return { files: Object.fromEntries(data) }
      }
      if (operation === 'list' || operation === 'search') {
        const page = await native(operation, grant, {
          path, recursive: args.recursive, query: args.query, searchMode: args.mode, pattern: args.pattern,
        })
        return { entries: page.entries ?? [], truncated: page.truncated ?? false }
      }
      if (operation === 'read') {
        const current = (await native('read', grant, { path })).document
        if (!current) throw new ProjectFileError('not_found')
        return this.page(current, args)
      }
      // A legacy server cannot confirm that the original attempt is still allowed.
      if (!binding || !beforeWrite) throw new ProjectFileError('workspace_unavailable_before_write')
      if (existing && (existing.project !== project || !existing.active)) throw new ProjectFileError('authorization_changed')
      const record: RunRecord = existing ?? { project, root: grant.root, active: true, changes: Object.create(null), receipts: Object.create(null) }
      if (record.receipts[execution]) {
        if (record.bindings?.[execution] !== binding) throw new ProjectFileError('result_unknown')
        return { sha256: record.receipts[execution] }
      }
      if (record.notStarted?.[execution]) {
        throw new ProjectFileError(record.notStarted[execution] === binding ? 'workspace_unavailable_before_write' : 'result_unknown')
      }
      if (Object.values(record.changes).some(change => change.pending)) throw new ProjectFileError('result_unknown')
      if (Object.entries(journal.runs).some(([key, other]) => {
        if (key === run || !other.active) return false
        const root = grant.root.normalize('NFD').toLowerCase()
        const otherRoot = other.root.normalize('NFD').toLowerCase()
        return within(root, otherRoot) || within(otherRoot, root)
      })) throw new ProjectFileError('project_busy')
      if (Object.keys(record.receipts).length >= 200 || Object.keys(record.changes).length >= 50) throw new ProjectFileError('backup_capacity_exceeded')
      const prior = Object.values(record.changes).find(item => this.changeKey(grant, item.path) === this.changeKey(grant, path))
      if (prior && prior.path !== path) throw new ProjectFileError('unsafe_path')
      const current = await readBeforeWrite(grant, path)
      const change: Change = prior ?? { path, initial: current, head: current?.sha256 ?? null, headIdentity: current?.fileIdentity }
      if (change.head !== (current?.sha256 ?? null) || (prior && current && (current.mode !== this.headMode(change) || current.fileIdentity !== change.headIdentity))) {
        throw new ProjectFileError('content_conflict')
      }
      if (operation === 'create' && current) throw new ProjectFileError('file_exists')
      let content: string
      if (operation === 'edit' && current && typeof args.old_text === 'string' && args.old_text && typeof args.new_text === 'string' && current.sha256 === args.expected) {
        const start = current.content.indexOf(args.old_text)
        if (start < 0 || current.content.indexOf(args.old_text, start + 1) >= 0) throw new ProjectFileError('match_must_be_unique')
        content = current.content.slice(0, start) + args.new_text + current.content.slice(start + args.old_text.length)
      } else if ((operation === 'create' && !current || operation === 'write' && args.expected === current?.sha256) && typeof args.content === 'string') {
        content = args.content
      } else if (operation === 'copy' && !current && typeof args.source === 'string') {
        const source = await readBeforeWrite(grant, args.source)
        if (!source) throw new ProjectFileError('not_found')
        content = source.content
      } else {
        throw new ProjectFileError('content_conflict')
      }
      const digest = sha(content)
      if (digest === current?.sha256) return { sha256: digest, unchanged: true }
      if (!active()) throw new ProjectFileError('device_denied')
      change.pending = { id: execution, before: current?.sha256 ?? null, after: digest, undo: false }
      Object.defineProperty(record.changes, path, { value: change, configurable: true, enumerable: true, writable: true })
      journal.runs[run] = record
      try { await this.persist(folder, journal) } catch { throw new ProjectFileError('workspace_unavailable_before_write') }
      // Never hand the write to a native helper on the strength of a stale request.
      if (!active() || !await beforeWrite().catch(() => false) || !active()) {
        delete change.pending
        if (!prior) delete record.changes[path]
        record.notStarted ??= {}
        record.notStarted[execution] = binding
        await this.persist(folder, journal)
        throw new ProjectFileError('workspace_unavailable_before_write')
      }
      try {
        const updated = (await native('write', grant, { path, expected: current?.sha256, expectedMode: current?.mode, expectedIdentity: current?.fileIdentity, content })).document
        if (updated?.sha256 !== digest) throw new ProjectFileError('result_unknown')
        change.headIdentity = updated.fileIdentity
      } catch (error) {
        if (!(error instanceof ProjectFileError) || ['result_unknown', 'storage_unavailable'].includes(error.code)) throw new ProjectFileError('result_unknown')
        delete change.pending
        if (!prior) delete record.changes[path]
        await this.persist(folder, journal)
        throw error
      }
      this.confirm(journal, record, change, grant, run)
      record.bindings ??= {}
      record.bindings[execution] = binding
      try { await this.persist(folder, journal) } catch { throw new ProjectFileError('result_unknown') }
      return { sha256: digest }
    })
  }

  changedRuns(user: string, device: string) {
    return this.serial(async () => {
      const { runs, grants } = await this.load(this.folder(user, device))
      return Object.entries(runs).reverse().flatMap(([id, record]) => {
        if (!Object.values(record.changes).some(change => !change.undone)) return []
        return [{ id, project: grants.find(grant => grant.id === record.project)?.name ?? '目录授权已撤销' }]
      })
    })
  }

  changeCount(user: string, device: string, run: string) {
    return this.serial(async () => {
      if (!id.test(run)) return 0
      const { runs } = await this.load(this.folder(user, device))
      return Object.hasOwn(runs, run) ? Object.keys(runs[run].changes).length : 0
    })
  }

  activeRuns(user: string, device: string) {
    return this.serial(async () => Object.entries((await this.load(this.folder(user, device))).runs)
      .filter(([, record]) => record.active || !record.releaseAcknowledged && Object.keys(record.changes).length > 0).map(([run]) => run))
  }

  release(user: string, device: string, run: string, active: () => boolean) {
    return this.serial(async () => {
      const folder = this.folder(user, device)
      const journal = await this.load(folder)
      const record = journal.runs[run]
      if (active() && record?.active && !Object.values(record.changes).some(change => change.pending)) {
        record.active = false
        await this.persist(folder, journal)
      }
    })
  }

  expire(user: string, device: string, run: string, active: () => boolean) {
    return this.serial(async () => {
      const folder = this.folder(user, device)
      const journal = await this.load(folder)
      const record = journal.runs[run]
      if (!active() || !record || record.expired || Object.values(record.changes).some(change => change.pending)) return
      record.active = false
      record.expired = true
      for (const change of Object.values(record.changes)) {
        if (change.initial) change.initial.content = ''
      }
      record.expiredExecutions = Object.keys(record.receipts)
      record.receipts = {}
      delete record.bindings
      delete record.notStarted
      await this.persist(folder, journal)
    })
  }

  acknowledgeExpiry(user: string, device: string, run: string, active: () => boolean) {
    return this.serial(async () => {
      const folder = this.folder(user, device)
      const journal = await this.load(folder)
      const record = journal.runs[run]
      if (active() && record?.expired && !record.releaseAcknowledged) {
        record.releaseAcknowledged = true
        await this.persist(folder, journal)
      }
    })
  }

  inspect(user: string, device: string, run: string, terminal: boolean, active: () => boolean) {
    return this.serial(async () => {
      const folder = this.folder(user, device)
      const journal = await this.load(folder)
      const record = journal.runs[run]
      if (!record) return []
      const grant = journal.grants.find(item => item.id === record.project)
      if (terminal && record.active && !Object.values(record.changes).some(change => change.pending) && active()) {
        record.active = false
        await this.persist(folder, journal)
      }
      const files = []
      for (const change of Object.values(record.changes)) {
        if (!active()) throw new ProjectFileError('device_denied')
        let current: LocalDocument | null = null
        let matches = false
        let issue = !grant ? 'authorization_changed' : undefined
        if (grant && !record.expired) {
          try {
            current = (await native('read', grant, { path: change.path })).document ?? null
            const digest = current?.sha256 ?? null
            // An external edit/deletion can also match a pending undo. Inspection is read-only.
            matches = change.head === digest && (!current || current.mode === this.headMode(change) && current.fileIdentity === change.headIdentity)
          } catch (error) {
            if (!(error instanceof ProjectFileError)) throw error
            issue = error.code
          }
        }
        const latest = grant && journal.latest[this.changeKey(grant, change.path)] === run
        files.push({ path: change.path, issue, created: !change.initial, undone: !!change.undone,
          expired: !!record.expired, conflict: !matches || !latest, unknown: !!change.pending,
          canUndo: terminal && !record.expired && matches && latest && !change.pending && !change.undone,
          original: matches && !change.undone ? change.initial?.content.slice(0, 32000) ?? '' : null,
          current: matches && !change.undone ? current?.content.slice(0, 32000) ?? '' : null,
          truncated: (change.initial?.content.length ?? 0) > 32000 || (current?.content.length ?? 0) > 32000 })
      }
      return files
    })
  }

  undo(user: string, device: string, run: string, selected: string | null, active: () => boolean) {
    return this.serial(async () => {
      if (!active()) throw new ProjectFileError('device_denied')
      const folder = this.folder(user, device)
      const journal = await this.load(folder)
      const record = journal.runs[run]
      const grant = record && journal.grants.find(item => item.id === record.project)
      if (record?.expired) throw new ProjectFileError('backup_expired')
      if (!record) throw new ProjectFileError('undo_unavailable')
      if (!grant) throw new ProjectFileError('authorization_changed')
      if (Object.values(record.changes).some(change => change.pending)) throw new ProjectFileError('result_unknown')
      const root = grant.root.normalize('NFD').toLowerCase()
      if (Object.entries(journal.runs).some(([key, other]) => {
        const otherRoot = other.root.normalize('NFD').toLowerCase()
        return key !== run && other.active && (within(root, otherRoot) || within(otherRoot, root))
      })) throw new ProjectFileError('project_busy')
      const targets = Object.values(record.changes).filter(change => !change.undone && (selected === null || selected === change.path))
      const results: { path: string; error?: string }[] = []
      const eligible = []
      for (const change of targets) {
        if (!active()) throw new ProjectFileError('device_denied')
        const key = this.changeKey(grant, change.path)
        try {
          if (journal.latest[key] !== run || (change.initial && sha(change.initial.content) !== change.initial.sha256)) {
            throw new ProjectFileError('content_conflict')
          }
          const current = (await native('read', grant, { path: change.path })).document
          if (!current || current.sha256 !== change.head || current.mode !== this.headMode(change) || current.fileIdentity !== change.headIdentity) {
            throw new ProjectFileError('content_conflict')
          }
          eligible.push(change)
        } catch (error) {
          results.push({ path: change.path, error: error instanceof ProjectFileError ? error.code : 'storage_unavailable' })
        }
      }
      for (const [index, change] of eligible.entries()) {
        if (!active()) {
          results.push(...eligible.slice(index).map(item => ({ path: item.path, error: 'device_denied' })))
          break
        }
        const pending = { id: randomUUID(), before: change.head, after: change.initial?.sha256 ?? null, undo: true }
        try {
          change.pending = pending
          await this.persist(folder, journal)
          if (!active()) throw new ProjectFileError('result_unknown')
          const updated = await native(change.initial ? 'write' : 'undo_create', grant, { path: change.path,
            expected: pending.before, expectedMode: this.headMode(change), expectedIdentity: change.headIdentity,
            content: change.initial?.content, mode: change.initial?.mode })
          change.headIdentity = updated.document?.fileIdentity
          this.confirm(journal, record, change, grant, run)
          try { await this.persist(folder, journal) } catch { throw new ProjectFileError('result_unknown') }
          results.push({ path: change.path })
        } catch (error) {
          const code = error instanceof ProjectFileError ? error.code : 'result_unknown'
          results.push({ path: change.path, error: code })
          if (['result_unknown', 'storage_unavailable'].includes(code)) {
            results.push(...eligible.slice(index + 1).map(item => ({ path: item.path, error: 'undo_not_attempted' })))
            break
          }
          if (change.pending) {
            delete change.pending
            await this.persist(folder, journal)
          }
        }
      }
      return results
    })
  }

  private page(document: LocalDocument, args: Record<string, unknown>) {
    const lines = document.content.split(/(?<=\n)/u)
    let index = typeof args.offset === 'number' ? args.offset - 1 : 0
    let column = typeof args.column === 'number' ? args.column : 0
    const limit = typeof args.limit === 'number' ? args.limit : 100
    const first = index + 1
    let content = ''
    for (const end = Math.min(index + limit, lines.length); index < end; index += 1) {
      const line = [...lines[index]]
      while (column < line.length) {
        const fragment = line[column]
        if (Buffer.byteLength(JSON.stringify(content + fragment)) > 2000) {
          return { sha256: document.sha256, content, first_line: first, truncated: true,
            next_offset: index + 1, next_column: column }
        }
        content += fragment
        column += 1
      }
      column = 0
    }
    return { sha256: document.sha256, content, first_line: first, truncated: index < lines.length,
      next_offset: index < lines.length ? index + 1 : null, next_column: 0 }
  }

  private headMode(change: Change) {
    return change.initial?.mode ?? 0o644
  }

  private changeKey(grant: Grant, path: string) {
    return sha(join(grant.root, path).normalize('NFD').toLowerCase())
  }

  private confirm(journal: Journal, record: RunRecord, change: Change, grant: Grant, run: string) {
    const pending = change.pending!
    change.head = pending.after
    if (pending.undo) change.undone = true
    else if (pending.after) record.receipts[pending.id] = pending.after
    journal.latest[this.changeKey(grant, change.path)] = run
    delete change.pending
  }
}
