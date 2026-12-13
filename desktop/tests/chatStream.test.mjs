import assert from 'node:assert/strict'
import { test } from 'node:test'
import { consumeRunEvents } from '../src/lib/chatStream.ts'
import { publicMessageBlocks } from '../src/lib/agentContent.ts'

function frame(seq, event_type, data) {
  const encoded = JSON.stringify({ version: 1, run_id: 7, root_run_id: 7, seq, event_type, data })
  return `id: ${seq}\r\nevent: ${event_type}\r\ndata: ${encoded}\r\n\r\n`
}

function tinyChunks(value) {
  const bytes = new TextEncoder().encode(value)
  let index = 0
  return new ReadableStream({
    pull(controller) {
      if (index >= bytes.length) controller.close()
      else controller.enqueue(bytes.subarray(index, ++index))
    },
  })
}

test('Run SSE accepts split UTF-8 and multiline data, skips duplicates and preserves order', async () => {
  const stream = tinyChunks(': heartbeat\r\n\r\n'
    + frame(1, 'run.accepted', {}) + frame(2, 'future.event', {})
    + 'id: 3\r\ndata: {"version":1,"run_id":7,"root_run_id":7,"seq":3,\r\ndata: "event_type":"tool.completed","data":{"text":"你好"}}\r\n\r\n'
    + frame(3, 'tool.completed', { text: '重复' }) + frame(4, 'run.completed', {}))
  const events = []
  await consumeRunEvents(stream, 7, event => events.push(event))
  assert.deepEqual(events.map(event => event.seq), [1, 2, 3, 4])
  assert.equal(events[2].data.text, '你好')
})

test('Run SSE resumes from cursor and partial frames trigger a state refresh', async () => {
  const events = []
  await consumeRunEvents(tinyChunks(frame(3, 'tool.started', {}) + frame(4, 'tool.completed', {})), 7, event => events.push(event), 3)
  assert.deepEqual(events.map(event => event.seq), [4])
  await assert.rejects(consumeRunEvents(tinyChunks('id: 5\r\ndata: {'), 7, () => {}), /传输未完成/)
  await assert.rejects(consumeRunEvents(tinyChunks(frame(5, 'tool.started', {})), 8, () => {}), /格式无效/)
})

test('history renders only stable asset references and ordered public content', () => {
  const asset_id = '12345678-1234-4321-9234-123456789abc'
  const blocks = publicMessageBlocks([
    { type: 'text', text: '<think>private</think>看图' },
    { type: 'image', asset_id },
    { type: 'video', url: 'https://temporary.invalid' },
    { type: 'text', text: '完成' },
  ])
  assert.deepEqual(blocks, [{ type: 'text', text: '看图' }, { type: 'image', asset_id }, { type: 'text', text: '完成' }])
})

test('model capability and ready state jointly govern attachment sending', async () => {
  const { attachmentBlockReason } = await import('../src/lib/modelAttachments.ts')
  const file = { kind: 'image', mime: 'image/png', status: 'ready', assetId: 'synthetic' }
  const deepseek = { id: 'deepseek', name: 'DeepSeek', available: true, media: [] }
  const omni = { id: 'qwen3.8-omni-flash', name: 'qwen3.8-omni-flash', available: true,
    media: ['image'], mediaMimeTypes: { image: ['image/png'] } }
  assert.match(attachmentBlockReason(deepseek, [file]), /DeepSeek 当前不支持图片输入/)
  assert.equal(attachmentBlockReason(omni, [file]), '')
  assert.match(attachmentBlockReason(omni, [{...file, mime:'image/heic'}]), /不支持此图片格式/)
  assert.match(attachmentBlockReason(omni, [{...file, status:'verifying'}]), /等待附件/)
  const reason = '当前服务未启用媒体输入，请在后端配置 CHAT_MEDIA_ENABLED=true。'
  assert.equal(attachmentBlockReason({...omni, media: [], mediaUnavailableReason: reason}, [file]), reason)
})

test('a disjoint refreshed history page reopens the cursor instead of skipping a gap', async () => {
  const { mergeChatHistory } = await import('../src/lib/chatHistory.ts')
  const old = [{id: 1}, {id: 2}, {id: 11}]
  const result = mergeChatHistory(old, [1, 2], [{id: 10}, {id: 11}], null, 10, false)
  assert.deepEqual(result.messages.map(row => row.id), [10, 11])
  assert.equal(result.cursor, 10)
  const loaded = mergeChatHistory(result.messages, result.latestIds, [{id:8}, {id:9}], 10, 8, true)
  assert.deepEqual(loaded.messages.map(row => row.id), [8, 9, 10, 11])
  assert.equal(loaded.cursor, 8)
})

test('Harness preview batches replace text without consuming reliable sequence', async () => {
  const { consumeRunEvents } = await import('../src/lib/chatStream.ts')
  const batch = (run_id, text) => `event: model.delta\r\ndata: ${JSON.stringify({ run_id, execution_id: 'fixture', attempt: 1, text })}\r\n\r\n`
  const event = (seq, name) => `id: ${seq}\r\nevent: ${name}\r\ndata: ${JSON.stringify({ version: 1, run_id: 7, root_run_id: 7, seq, event_type: name, data: {} })}\r\n\r\n`
  const events = []
  await consumeRunEvents(tinyChunks(event(4, 'model.started') + batch(7, '你') + batch(8, 'other')
    + batch(7, '你好') + event(4, 'model.started') + event(5, 'model.completed')), 7, item => events.push(item), 3)
  assert.deepEqual(events.map(item => item.seq), [4, null, null, 5])
  assert.equal(events[2].data.text, '你好')
})


test('Harness history keeps server round order when queue IDs precede the previous final reply', async () => {
  const { mergeChatHistory } = await import('../src/lib/chatHistory.ts')
  const result = mergeChatHistory([], [], [{id: 1}, {id: 5}, {id: 3}], null, null, false)
  assert.deepEqual(result.messages.map(row => row.id), [1, 5, 3])
  const updated = mergeChatHistory(result.messages, result.latestIds, [{id: 5}, {id: 3}, {id: 8}], null, 5, false)
  assert.deepEqual(updated.messages.map(row => row.id), [1, 5, 3, 8])
})
