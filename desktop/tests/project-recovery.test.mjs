import assert from 'node:assert/strict'
import { test } from 'node:test'
import { randomUUID } from 'node:crypto'
import { execFile, execFileSync } from 'node:child_process'
import { mkdirSync, mkdtempSync, readFileSync, realpathSync, renameSync, rmSync, writeFileSync } from 'node:fs'
import { tmpdir } from 'node:os'
import { join } from 'node:path'
import { createRequire } from 'node:module'
import ts from 'typescript'
import { receiptNotice } from '../src/lib/runPresentation.ts'

const require = createRequire(import.meta.url)

test('only a dropped verified device reconnects; manual disconnect, logout and denial stay offline', async t => {
  const sockets = [], id = randomUUID(), mod = {}
  class Socket extends EventTarget {
    static OPEN = 1; static CLOSING = 2
    readyState = 1; sent = []
    constructor() { super(); sockets.push(this) }
    send(body) { this.sent.push(JSON.parse(body)) }
    receive(packet) { this.dispatchEvent(new MessageEvent('message', { data: JSON.stringify(packet) })) }
    close(code = 1000) { this.readyState = 3; this.dispatchEvent(Object.assign(new Event('close'), { code })) }
    ready(device = id, user = '27') {
      this.dispatchEvent(new Event('open'))
      this.receive({ type: 'challenge', device_id: device, nonce: 'fixture' })
      this.receive({ type: 'ready', device_id: device, user_id: user, proof: 'x'.repeat(43) })
    }
  }
  const imports = {
    electron: { app: { getPath: () => '/fixture' } },
    './deviceIdentity': { DeviceIdentity: { load: async () => ({ signChallenge: () => 'fixture' }) } },
    './projectFiles': { ProjectFiles: class { async list() { return [] } async activeRuns() { return [] } } },
  }
  const { outputText } = ts.transpileModule(readFileSync('desktop/main/deviceConnection.ts', 'utf8'), {
    compilerOptions: { module: ts.ModuleKind.CommonJS, target: ts.ScriptTarget.ES2022 },
  })
  new Function('exports', 'require', 'WebSocket', outputText)(mod, name => imports[name] ?? require(name), Socket)
  t.mock.timers.enable({ apis: ['setTimeout', 'setInterval'] })
  const device = new mod.DeviceConnection()
  t.after(() => device.clear())
  const start = async () => {
    const live = device.connect('http://127.0.0.1', 'fixture')
    await Promise.resolve()
    sockets.at(-1).ready()
    await live
  }
  const tick = async () => { t.mock.timers.tick(60_000); await Promise.resolve() }
  await start()
  sockets[0].close(1006)
  assert.equal(device.requestProof('Bearer fixture'), null)
  await tick()
  assert.equal(sockets.length, 2)
  sockets[1].ready()
  await Promise.resolve()
  assert.equal(sockets[1].sent[0].enroll, false)
  assert.deepEqual(sockets[1].sent.map(x => x.type), ['hello', 'signature', 'projects'])
  assert.deepEqual(device.status(), { id, online: true })
  device.disconnect()
  await tick()
  assert.equal(sockets.length, 2)
  await start()
  sockets.at(-1).close(1008)
  await tick()
  assert.equal(sockets.length, 3)
  await start()
  sockets.at(-1).close(1006)
  device.clear()
  await tick()
  assert.equal(sockets.length, 4)
  assert.deepEqual(device.status(), { id: null, online: false })

  for (const [claimedDevice, user] of [[randomUUID(), '27'], [id, '28']]) {
    await start()
    sockets.at(-1).close(1012)
    await tick()
    const retry = sockets.at(-1)
    retry.ready(claimedDevice, user)
    await tick()
    assert.equal(sockets.at(-1), retry)
    assert.deepEqual(device.status(), { id, online: false })
    assert.equal(device.requestProof('Bearer fixture'), null)
    assert.ok(!retry.sent.some(message => message.type === 'projects'))
  }

  await start()
  sockets.at(-1).close(1006)
  const count = sockets.length
  for (let attempt = 1; attempt <= 5; attempt++) {
    await tick()
    assert.equal(sockets.length, count + attempt)
    sockets.at(-1).dispatchEvent(new Event('error'))
    sockets.at(-1).close(1006)
  }
  await tick()
  assert.equal(sockets.length, count + 5)
  assert.equal(device.status().online, false)
})

test('a missing or conflicting receipt does not mean a successful write', () => {
  assert.match(receiptNotice({ checked: 0, resolved: 0, reason: 'unconfirmed' }), /无法确认/)
  assert.match(receiptNotice({ checked: 2, resolved: 1, reason: 'content_conflict' }), /已核对 1 项操作。文件已变化/)
})

test('macOS real file helper: pre-read, cancelled preflight, receipt replay, and unowned replacement',
  { skip: process.platform !== 'darwin', timeout: 60000 }, async t => {
    const home = realpathSync(mkdtempSync(join(tmpdir(), 'axis-check-')))
    t.after(() => rmSync(home, { recursive: true, force: true }))
    const root = join(home, 'example'), data = join(home, 'data')
    for (const dir of [data, root, join(home, 'native')]) mkdirSync(dir, { mode: 0o700 })
    execFileSync('/usr/bin/xcrun', ['swiftc', '-o', join(home, 'native/axis-project-files'), 'desktop/native/ProjectFiles.swift'])
    const { outputText } = ts.transpileModule(readFileSync('desktop/main/projectFiles.ts', 'utf8'), {
      compilerOptions: { module: ts.ModuleKind.CommonJS, target: ts.ScriptTarget.ES2022 },
    })
    const api = {}, calls = []
    let failedRead = ''
    const childProcess = { execFile(program, args, options, callback) {
      return { stdin: { on() {}, end(input) {
        const request = JSON.parse(input)
        calls.push(request.operation)
        if (request.operation === 'read' && failedRead === request.path) return callback(Error('synthetic timeout'))
        execFile(program, args, options, callback).stdin.end(input)
      } } }
    } }
    const electron = { app: { getPath: key => key === 'home' ? home : data } }
    new Function('exports', 'require', '__dirname', outputText)(api, name => name === 'electron' ? electron :
      name === 'node:child_process' ? childProcess : require(name), join(home, 'main'))
    const files = new api.ProjectFiles(), device = randomUUID(), user = '42'
    const { id: project } = await files.authorize(user, device, root)
    const run = '94', execution = randomUUID(), path = 'example.py', content = 'print("test")\n'
    const binding = '1'.repeat(64), active = () => true, allow = async () => true
    const dispatch = (id, operation, args, guard = allow) =>
      files.dispatch(user, device, run, id, project, path, operation, args, active, guard)
    const status = (id, digest = binding) => dispatch(id, 'status', { binding: digest })
    const writes = () => calls.filter(op => op === 'write').length
    await assert.rejects(dispatch(execution, 'create', { content }), { code: 'workspace_unavailable_before_write' })
    assert.equal(writes(), 0)
    failedRead = path
    await assert.rejects(dispatch(execution, 'create', { content, binding }), { code: 'workspace_unavailable_before_write' })
    failedRead = 'source.py'
    await assert.rejects(dispatch(execution, 'copy', { source: failedRead, binding }), { code: 'workspace_unavailable_before_write' })
    assert.equal(writes(), 0)
    assert.equal((await status(execution)).confirmed, false)
    failedRead = ''
    const cancelled = randomUUID()
    await assert.rejects(dispatch(cancelled, 'create', { content, binding }, async () => false), { code: 'workspace_unavailable_before_write' })
    assert.equal((await status(cancelled)).not_started, true)
    assert.equal((await status(cancelled, '2'.repeat(64))).not_started, undefined)
    assert.equal(writes(), 0)
    assert.equal(await files.changeCount(user, device, run), 0)
    await dispatch(execution, 'create', { content, binding })
    const receipt = await status(execution)
    assert.equal(receipt.confirmed, true)
    assert.equal((await dispatch(execution, 'status', {})).confirmed, false)
    assert.equal(readFileSync(join(root, path), 'utf8'), content)
    assert.equal((await status(execution, '2'.repeat(64))).confirmed, false)
    assert.equal((await status(randomUUID())).confirmed, false)
    await dispatch(execution, 'create', { content, binding })
    assert.equal(writes(), 1)
    assert.equal((await files.inspect(user, device, run, true, active))[0].canUndo, true)
    // An independent writer replaces the file with the same bytes and mode.
    const other = join(root, 'other.py')
    writeFileSync(other, content, { mode: 0o644 })
    renameSync(other, join(root, path))
    await assert.rejects(status(execution), { code: 'content_conflict' })
    assert.equal((await files.inspect(user, device, run, true, active))[0].canUndo, false)
    // Now lose the *local* receipt commit for a separate run, not just the network reply.
    const lost = randomUUID()
    const persist = files.persist.bind(files)
    files.persist = (dir, journal) => {
      if (journal.runs['96']?.receipts[lost]) throw Error('lost receipt')
      return persist(dir, journal)
    }
    await assert.rejects(files.dispatch(user, device, '96', lost, project, 'new.py', 'create', { content, binding }, active, allow),
      { code: 'result_unknown' })
    assert.equal((await files.dispatch(user, device, '96', lost, project, 'new.py', 'status', { binding }, active)).confirmed, false)
    assert.equal((await files.inspect(user, device, '96', true, active))[0].canUndo, false)
    await assert.rejects(files.dispatch(user, device, '96', lost, project, 'new.py', 'create', { content, binding }, active, allow),
      { code: 'result_unknown' })
    assert.equal(writes(), 2)
    await files.revoke(user, device, project)
    const before = calls.length
    await assert.rejects(status(execution), { code: 'authorization_changed' })
    assert.equal(calls.length, before)
  })
