import type { MediaKind, PublicMessageBlock } from './types'

const mediaTypes = new Set(['image', 'audio', 'video', 'file'])
const uuid = /^[0-9a-f]{8}-(?:[0-9a-f]{4}-){3}[0-9a-f]{12}$/i

export function publicMessageBlocks(content: unknown): PublicMessageBlock[] {
  const values = typeof content === 'string' ? [content] : content
  if (!Array.isArray(values)) throw new Error('回复内容格式与接口约定不一致。')
  const result: PublicMessageBlock[] = []
  let text = ''
  function flushText() {
    const visible = text.replace(/<(think|reasoning)\b[^>]*(?:>[\s\S]*?(?:<\/\1\s*>|$)|$)/gi, '')
    if (visible.trim()) result.push({ type: 'text', text: visible })
    text = ''
  }
  for (const value of values) {
    if (typeof value === 'string') text += value
    else if (value && value.type === 'text' && typeof value.text === 'string') text += value.text
    else if (value && mediaTypes.has(value.type) && typeof value.asset_id === 'string' && uuid.test(value.asset_id)) {
      flushText()
      result.push({ type: value.type as MediaKind, asset_id: value.asset_id })
    }
  }
  flushText()
  return result
}
