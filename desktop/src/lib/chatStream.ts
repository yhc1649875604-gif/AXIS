export interface ChatEvent {
  version: 1
  run_id: number
  seq: number
  event_type: string
  data: unknown
}
export type RunEvent = ChatEvent | {
  run_id: number
  seq: null
  event_type: 'model.delta'
  data: { execution_id: string; attempt: number; text: string; phase?: 'answer' }
}

export async function consumeRunEvents(
  body: ReadableStream<Uint8Array>, runId: number,
  receive: (event: RunEvent) => void, initialCursor = 0,
) {
  const reader = body.getReader()
  const decoder = new TextDecoder('utf-8', { fatal: true })
  let buffer = '', cursor = initialCursor
  try {
    while (true) {
      const { value, done } = await reader.read()
      buffer += decoder.decode(value, { stream: !done })
      let match: RegExpExecArray | null
      while ((match = /\r?\n\r?\n/.exec(buffer))) {
        const frame = buffer.slice(0, match.index)
        buffer = buffer.slice(match.index + match[0].length)
        if (frame.length > 131_072) throw new Error('运行事件超出长度限制。')
        const lines = frame.split(/\r?\n/)
        const raw = lines.filter(line => line.startsWith('data:')).map(line => line.slice(5).trimStart()).join('\n')
        const id = lines.find(line => line.startsWith('id:'))?.slice(3).trim()
        if (!raw) continue
        if (id === undefined) {
          if (lines.some(line => line.trim() === 'event: model.delta')) {
            const data = JSON.parse(raw) as { run_id?: number; execution_id?: string; attempt?: number; text?: string; phase?: string }
            if (data.run_id === runId && typeof data.execution_id === 'string' &&
                typeof data.attempt === 'number' && Number.isSafeInteger(data.attempt) && data.attempt > 0 &&
                typeof data.text === 'string' && data.text.length <= 8192) {
              receive({ run_id: runId, seq: null, event_type: 'model.delta', data: {
                execution_id: data.execution_id, attempt: data.attempt, text: data.text, ...(data.phase === 'answer' ? {phase: 'answer' as const} : {}),
              } })
            }
          }
          continue
        }
        const event = JSON.parse(raw) as ChatEvent & { root_run_id?: number }
        const seq = Number(id)
        if (!Number.isSafeInteger(seq) || seq < 1 || event.version !== 1 || event.seq !== seq ||
            event.root_run_id !== runId || typeof event.event_type !== 'string') {
          throw new Error('运行事件格式无效，将回查执行结果。')
        }
        if (seq <= cursor) continue
        receive(event)
        cursor = seq
      }
      if (buffer.length > 131_072) throw new Error('运行事件超出长度限制。')
      if (done) {
        if (buffer.trim()) throw new Error('运行事件传输未完成，将回查执行结果。')
        return
      }
    }
  } finally {
    await reader.cancel().catch(() => {})
    reader.releaseLock()
  }
}
