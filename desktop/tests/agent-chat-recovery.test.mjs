import assert from 'node:assert/strict'
import { readFileSync } from 'node:fs'
import { createRequire } from 'node:module'
import { test } from 'node:test'
import ts from 'typescript'
import { effectScope } from 'vue'

// Use the real composable and Vue state. Only replace network and native I/O.
const source = new URL('../src/composables/useAgentChat.ts', import.meta.url)
const require = createRequire(source)
const { outputText } = ts.transpileModule(readFileSync(source, 'utf8'), {
  compilerOptions: { module: ts.ModuleKind.CommonJS, target: ts.ScriptTarget.ES2022 },
})
class ApiError extends Error {
  constructor(status) { super(`HTTP ${status}`); this.status = status }
}
function setup(t, api) {
  const storage = new Map(), mod = {}, scope = effectScope()
  t.after(() => scope.stop())
  const imports = {
    '../lib/api': { api, ApiError, errorMessage: e => e.message, isAborted: e => e.name === 'AbortError' },
    '../lib/projectFolder': {},
  }
  new Function('exports', 'require', 'sessionStorage', outputText)(mod,
    name => imports[name] ?? require(name.startsWith('.') ? name + '.ts' : name),
    { getItem: k => storage.get(k), setItem: (k, v) => storage.set(k, v), removeItem: k => storage.delete(k) })
  return scope.run(() => mod.useAgentChat('fixture', () => {}))
}
const run = { conversation_id: 1, run_id: 10, user_message_id: 1, assistant_message_id: null, status: 'running' }
const pending = { id: 1, role: 'user', content_blocks: 'A', harness_run_id: 10, run_status: 'running' }
const done = { ...run, assistant_message_id: 5, content_blocks: '答复', status: 'completed', result_completeness: 'complete' }
const offline = async () => { throw new ApiError(503) }

for (const route of ['inspectRun', 'queueRequests']) {
  test(`${route} failure and stale history do not hide a confirmed answer`, async t => {
    let reads = 0
    const chat = setup(t, {
      admitChat: async (_, data) => ({ ...run, client_request_id: data.client_request_id }),
      run: async () => ++reads === 1 ? run : done,
      history: async () => ({ messages: [pending, ...(reads > 1 ? [{ id: 3, role: 'user', content_blocks: 'B' }] : [])] }),
      inspectRun: async () => ({ run_id: 10, history_available: false, cursor: 0 }),
      queueRequests: async () => [], watchRun: async () => {}, [route]: offline,
    })
    chat.setDraft(1, 'A')
    await chat.send(1, 'model', [], () => {})
    const thread = chat.getThread(1)
    assert.equal(reads, 2)
    assert.equal(thread.sending, false)
    assert.equal(thread.runStatus, 'completed')
    assert.equal(thread.messages[0].runStatus, 'completed')
    assert.deepEqual(thread.messages.map(m => m.blocks[0].text), ['A', '答复', 'B'])
  })
}

for (const kind of ['queue', 'steer']) {
  test(`lost ${kind} receipt is acknowledged once on reconnect without resending`, async t => {
    let first, sent, posts = 0, accepted = 0
    const ready = Promise.withResolvers(), attachments = new Set(['old'])
    const submit = async (...args) => { sent = args.at(-1); posts++; return offline() }
    const api = {
      admitChat: async (_, data) => { first = data.client_request_id; posts++; return { ...run, client_request_id: first } },
      history: async () => ({ messages: [pending] }), run: async () => run,
      inspectRun: async () => ({ run_id: 10, history_available: false, cursor: 0 }),
      watchRun: async (_id, _run, _cursor, _event, signal) => {
        ready.resolve()
        await new Promise(resolve => signal.addEventListener('abort', resolve, { once: true }))
      },
      queueRequests: async () => [], queuedRequest: offline, queryControl: offline,
      queueChat: submit, steerRun: submit,
    }
    const chat = setup(t, api)
    chat.setDraft(1, 'A')
    const watching = chat.send(1, 'model', [], () => {})
    await ready.promise
    chat.setDraft(1, 'B')
    await chat.followup(1, 'model', [{ type: 'file', asset_id: 'old' }], kind, () => { accepted++; attachments.delete('old') })
    const thread = chat.getThread(1)
    assert.equal(thread.draft, 'B')
    assert.equal(accepted, 0)
    chat.disconnect(1)
    await watching
    if (kind === 'steer') chat.setDraft(1, '编辑后的草稿')
    attachments.add('new')
    const receipt = { kind, client_request_id: sent.client_request_id, conversation_id: 1, status: 'applied', run_id: kind === 'queue' ? 11 : 10 }
    Object.assign(api, {
      runByRequest: async () => ({ ...done, client_request_id: first }), activeRun: async () => null,
      queueRequests: async () => kind === 'queue' ? [receipt] : [],
      queryControl: async (_id, runId, key) => { assert.equal(runId, 10); assert.equal(key, sent.client_request_id); return receipt },
    })
    await chat.recover(1)
    await chat.recover(1)
    assert.equal(accepted, 1)
    assert.deepEqual([...attachments], ['new'])
    assert.equal(thread.error, '')
    assert.equal(thread.draft, kind === 'queue' ? '' : '编辑后的草稿')
    if (kind === 'queue') await chat.send(1, 'model', [], () => {})
    assert.equal(posts, 2)
  })
}

test('cancel wakes the event wait and uses the confirmed run, not the control response', { timeout: 2000 }, async t => {
  const ready = Promise.withResolvers()
  let stopped = false
  const api = {
    admitChat: async (_, data) => ({ ...run, status: 'pending', client_request_id: data.client_request_id }),
    run: async () => ({ ...run, status: stopped ? 'cancelled' : 'pending' }),
    history: async () => ({ messages: [pending] }), queueRequests: async () => [],
    inspectRun: async () => ({ run_id: 10, history_available: false, cursor: 0 }),
    watchRun: async (_id, _run, _cursor, _event, signal) => {
      ready.resolve()
      await new Promise(resolve => signal.addEventListener('abort', resolve, { once: true }))
    },
    controlRun: async () => { stopped = true; return { status: 'applied' } },
  }
  const chat = setup(t, api)
  chat.setDraft(1, 'A')
  const watching = chat.send(1, 'model', [], () => {})
  await ready.promise
  await chat.control(1, 'cancel')
  await watching
  assert.equal(chat.getThread(1).runStatus, 'cancelled')
  assert.equal(chat.getThread(1).sending, false)
})
