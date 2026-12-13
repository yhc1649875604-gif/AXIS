import type { MediaKind, ModelOption } from './types'

const labels: Record<MediaKind, string> = { image: '图片', file: 'PDF', audio: '音频', video: '视频' }

export function attachmentBlockReason(
  model: ModelOption | undefined,
  attachments: readonly { kind: MediaKind; mime: string; status: string; assetId?: string }[],
): string {
  if (!model || !attachments.length) return ''
  for (const file of attachments) {
    if (!model.media.includes(file.kind)) {
      return model.mediaUnavailableReason
        ?? `${model.name} 当前不支持${labels[file.kind]}输入，请选择支持${labels[file.kind]}的模型。`
    }
    const formats = model.mediaMimeTypes?.[file.kind]
    if (formats && !formats.includes(file.mime)) {
      return `${model.name} 当前不支持此${labels[file.kind]}格式（${file.mime}）。`
    }
    if (file.status !== 'ready' || !file.assetId) return '请等待附件通过验证，或移除尚未就绪的附件。'
  }
  return ''
}
