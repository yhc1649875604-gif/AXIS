import { app, dialog, shell, type BrowserWindow } from 'electron'
import { execFile } from 'node:child_process'
import { createHash } from 'node:crypto'
import { createWriteStream, constants } from 'node:fs'
import { link, lstat, mkdir, mkdtemp, open, opendir, rm, statfs, unlink } from 'node:fs/promises'
import { basename, dirname, join, resolve } from 'node:path'
import { Readable, Transform } from 'node:stream'
import { pipeline } from 'node:stream/promises'
import { promisify } from 'node:util'
import type { ArtifactFile } from '../shared/bridge'
import { artifactOpenFormat } from '../shared/artifactFormat'

const MAX_BYTES = 100 * 1024 ** 2
const LOCAL_BYTES = 512 * 1024 ** 2
const LOCAL_FILES = 256
const STAGING_NAME = '.download-in-progress'
const UUID = /^[a-f0-9]{8}(?:-[a-f0-9]{4}){3}-[a-f0-9]{12}$/i
const executeFile = promisify(execFile)

function contentPath(file: ArtifactFile) {
  if (file && typeof file === 'object' && 'artifactId' in file && typeof file.artifactId === 'string' && UUID.test(file.artifactId)) {
    return `/api/assets/artifacts/${file.artifactId}/content`
  }
  if (file && typeof file === 'object' && 'runId' in file && Number.isSafeInteger(file.runId) && file.runId > 0 &&
      typeof file.path === 'string' && file.path.length <= 4096 && file.path.startsWith('outputs/')) {
    return `/api/assets/artifacts/temporary/runs/${file.runId}/content?${new URLSearchParams({ path: file.path })}`
  }
  throw new Error('文件引用无效。')
}

function safeName(value: string) {
  const name = basename(value.replaceAll('\\', '/')).replace(/[<>:"/\\|?*\u0000-\u001f\u007f\u202a-\u202e\u2066-\u2069]/g, '_')
    .slice(0, 180).replace(/^[. ]+|[. ]+$/g, '')
  if (!name || /^(?:con|prn|aux|nul|com[1-9]|lpt[1-9])(?:\.|$)/i.test(name)) return `artifact-${name || 'file'}`
  return name
}

function request(origin: string, token: string, path: string, signal: AbortSignal, timeout: number) {
  return fetch(`${origin}${path}`, {
    headers: { Authorization: `Bearer ${token}`, 'Accept-Encoding': 'identity' }, redirect: 'error',
    credentials: 'omit', cache: 'no-store', signal: AbortSignal.any([signal, AbortSignal.timeout(timeout)]),
  })
}

async function transfer(origin: string, token: string, path: string, destination: string, signal: AbortSignal, expectedSize?: number) {
  const response = await request(origin, token, path, signal, 360_000)
  try {
    const digest = response.headers.get('x-artifact-sha256')
    const length = Number(response.headers.get('content-length'))
    if (!response.ok || !response.body || !digest || !/^[a-f0-9]{64}$/.test(digest) ||
        !Number.isSafeInteger(length) || length < 1 || length > MAX_BYTES ||
        (expectedSize !== undefined && length !== expectedSize)) {
      throw new Error('产物不可访问，或缺少可核验的文件大小和摘要。')
    }
    const hash = createHash('sha256')
    let count = 0
    const verify = new Transform({ transform(chunk: Buffer, _encoding, callback) {
      count += chunk.length
      if (count > length) return callback(new Error('下载超出登记大小。'))
      hash.update(chunk)
      callback(null, chunk)
    } })
    await pipeline(Readable.fromWeb(response.body as Parameters<typeof Readable.fromWeb>[0]), verify,
      createWriteStream(destination, { flags: 'wx', mode: 0o600 }), { signal })
    if (count !== length || hash.digest('hex') !== digest) throw new Error('下载内容校验失败。')
    signal.throwIfAborted()
    return digest
  } finally {
    await response.body?.cancel().catch(() => {})
  }
}

export async function saveArtifact(window: BrowserWindow, origin: string, token: string,
  file: ArtifactFile, suggestedName: string, signal: AbortSignal) {
  const path = contentPath(file)
  const { canceled, filePath } = await dialog.showSaveDialog(window, { defaultPath: safeName(suggestedName), title: '保存产物副本' })
  if (canceled || !filePath) return false
  signal.throwIfAborted()
  const directory = await mkdtemp(join(dirname(filePath), '.axis-artifact-'))
  try {
    const temporary = join(directory, 'download')
    await transfer(origin, token, path, temporary, signal)
    try {
      // Link only a complete verified file. Never replace an existing user file.
      await link(temporary, filePath)
    } catch (cause) {
      if ((cause as NodeJS.ErrnoException).code === 'EEXIST') throw new Error('目标文件已存在，请选择新文件名。')
      throw new Error('目标目录无法安全保存，请选择其他目录。')
    }
    return true
  } finally {
    await rm(directory, { recursive: true, force: true })
  }
}

async function openDirectory(size: number) {
  const path = join(app.getPath('userData'), 'opened-artifacts')
  await mkdir(path, { mode: 0o700 }).catch(cause => {
    if ((cause as NodeJS.ErrnoException).code !== 'EEXIST') throw cause
  })
  const info = await lstat(path)
  if (!info.isDirectory() || (process.getuid && (info.uid !== process.getuid() || (info.mode & 0o077) !== 0))) {
    throw new Error('本地打开目录无法安全使用。')
  }
  // The single main-process open handler never hands this staging file to an application.
  const abandoned = join(path, STAGING_NAME)
  const staged = await lstat(abandoned).catch(cause => {
    if ((cause as NodeJS.ErrnoException).code !== 'ENOENT') throw cause
  })
  if (staged) {
    if (!staged.isFile()) throw new Error('本地打开目录存在异常文件。')
    await unlink(abandoned)
  }
  let bytes = 0
  let count = 0
  const entries = await opendir(path)
  for await (const entry of entries) {
    const info = await lstat(join(path, entry.name))
    if (!info.isFile()) throw new Error('本地打开目录存在异常文件。')
    bytes += info.size
    if (++count >= LOCAL_FILES || bytes + size > LOCAL_BYTES) {
      throw new Error(`本地打开副本已达容量上限（256 份或 512 MiB）。请关闭正在使用副本的浏览器标签页及其他应用文档，再退出 AXIS，然后清理 ${path} 中不用的副本。清理仅影响本机副本，正式产物仍可下载。`)
    }
  }
  const disk = await statfs(path)
  if (disk.bavail * disk.bsize < size + 64 * 1024 ** 2) throw new Error('本地可用磁盘空间不足。')
  return path
}

async function verifyExisting(path: string, digest: string, size: number, signal: AbortSignal) {
  const identity = await lstat(path)
  if (!identity.isFile()) throw new Error('既有本地副本无法安全使用。')
  const file = await open(path, constants.O_RDONLY | (constants.O_NOFOLLOW ?? 0))
  try {
    const info = await file.stat()
    if (!info.isFile() || info.dev !== identity.dev || info.ino !== identity.ino || info.size !== size) {
      throw new Error('既有本地副本已更改，可下载原件。')
    }
    const hash = createHash('sha256')
    const stream = file.createReadStream({ autoClose: false, signal, end: size - 1 })
    for await (const block of stream) hash.update(block)
    if (hash.digest('hex') !== digest) throw new Error('既有本地副本已更改，可下载原件。')
  } finally { await file.close() }
}

export async function openArtifact(origin: string, token: string, assetId: unknown, signal: AbortSignal) {
  if (typeof assetId !== 'string' || !UUID.test(assetId)) throw new Error('正式产物标识无效。')
  const response = await request(origin, token, `/api/assets/artifacts/${assetId}`, signal, 15_000)
  const metadataSize = Number(response.headers.get('content-length'))
  if (!response.ok || !Number.isSafeInteger(metadataSize) || metadataSize < 1 || metadataSize > 8192) {
    await response.body?.cancel().catch(() => {})
    throw new Error('正式产物不存在或不可访问。')
  }
  const { artifact_id, available, mime_type, filename, size_bytes } = await response.json()
  if (artifact_id !== assetId.toLowerCase() || available !== true || typeof filename !== 'string' ||
      typeof mime_type !== 'string' || !Number.isSafeInteger(size_bytes) || size_bytes < 1 || size_bytes > MAX_BYTES) {
    throw new Error('正式产物不可用。')
  }
  const format = artifactOpenFormat(filename, mime_type)
  if (!format) throw new Error('此格式仅支持下载。')
  const browser = format === 'html' || format === 'htm'
  if (browser && process.platform !== 'darwin' && process.platform !== 'win32') {
    throw new Error('当前平台无法安全调用默认浏览器。')
  }
  const directory = await openDirectory(size_bytes)
  const temporary = join(directory, STAGING_NAME)
  try {
    const digest = await transfer(origin, token, contentPath({ artifactId: assetId }), temporary, signal, size_bytes)
    const name = safeName(filename).replace(/\.[a-z0-9]+$/i, '')
    const stem = Array.from(name).slice(0, 32).join('') || 'artifact'
    const file = join(directory, `${assetId.toLowerCase()}-${digest}-${stem}.${format}`)
    try { await link(temporary, file) }
    catch (cause) {
      if ((cause as NodeJS.ErrnoException).code !== 'EEXIST') throw cause
      await verifyExisting(file, digest, size_bytes, signal)
    }
    signal.throwIfAborted()
    if (browser && process.platform === 'darwin') {
      const helper = app.isPackaged ? join(process.resourcesPath, 'axis-project-files') : resolve(__dirname, '../native/axis-project-files')
      try { await executeFile(helper, ['--open-html', file], { timeout: 15_000, signal, maxBuffer: 4096 }) }
      catch { throw new Error('系统默认浏览器无法打开该文件。') }
    } else if (await shell.openPath(file)) {
      throw new Error('没有可用的默认应用，或默认应用无法打开该文件。')
    }
    // The external app may read after launch returns. Keep the verified copy.
  } finally {
    await rm(temporary, { force: true })
  }
}
