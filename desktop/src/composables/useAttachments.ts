import { onScopeDispose, reactive } from 'vue'
import { ApiError } from '../lib/api'
import { AssetUploadError, confirmAssetUpload, getAssetStatus, uploadAsset, validateAssetFile } from '../lib/assetUpload'
import type { MediaKind } from '../lib/types'
import type { AssetUploadPhase, UploadRetry } from '../lib/assetUpload'

type AttachmentStatus = 'queued' | 'authorizing' | AssetUploadPhase | 'verifying' | 'ready' | 'rejected' | 'failed'
export interface AttachmentItem {
  id: number
  name: string
  kind: MediaKind
  mime: string
  size: number
  previewUrl?: string
  status: AttachmentStatus
  assetId?: string
  error?: string
  retry?: UploadRetry
}
interface AttachmentDraft {
  items: AttachmentItem[]
  notice: string
  active: boolean
}
const maxAttachments = 5

export function useAttachments() {
  const drafts = reactive(new Map<number, AttachmentDraft>())
  const files = new Map<number, File>()
  const signatures = new Map<number, string>()
  const requests = new Map<number, AbortController>()
  const polls = new Map<number, AbortController>()
  let sequence = 0

  async function poll(item: AttachmentItem, assetId: string) {
    const controller = new AbortController()
    polls.set(item.id, controller)
    let delay = 1_000
    let failures = 0
    try {
      while (!controller.signal.aborted) {
        try {
          const result = await getAssetStatus(assetId, controller.signal)
          if (controller.signal.aborted) return
          item.status = result.status
          item.error = undefined
          if (result.status === 'rejected') {
            item.error = result.reason === 'object_changed'
              ? '文件内容已变化，请重新上传。'
              : '文件未通过验证，请重新上传。'
          }
          if (result.status !== 'verifying') return
          if (!result.verification_pending) {
            item.error = '该文件已停止验真，请重新上传。'
            return
          }
          failures = 0
        } catch (cause) {
          if (controller.signal.aborted) return
          if (cause instanceof ApiError && [401, 403, 404].includes(cause.status)) {
            item.error = '无法查看此文件的验证状态。'
            return
          }
          if (++failures >= 5) {
            item.error = '暂时无法获取验证进度，可点「刷新状态」。'
            return
          }
        }
        await new Promise<void>(resolve => {
          const timer = window.setTimeout(done, delay)
          function done() {
            window.clearTimeout(timer)
            controller.signal.removeEventListener('abort', done)
            resolve()
          }
          controller.signal.addEventListener('abort', done, { once: true })
        })
        delay = Math.min(delay * 2, 10_000)
      }
    } finally {
      polls.delete(item.id)
    }
  }

  async function run(draft: AttachmentDraft, item: AttachmentItem, file: File, confirmationId?: string) {
    const controller = new AbortController()
    requests.set(item.id, controller)
    draft.active = true
    item.error = undefined
    item.retry = null
    item.status = confirmationId ? 'confirming' : 'authorizing'
    if (!confirmationId) item.assetId = undefined
    try {
      const response = confirmationId
        ? await confirmAssetUpload(confirmationId, controller.signal)
        : await uploadAsset(file, controller.signal, (phase, assetId) => { item.status = phase; item.assetId = assetId })
      if (controller.signal.aborted) return
      item.assetId = response.asset_id
      item.status = response.status
      files.delete(item.id)
      if (response.status === 'verifying') void poll(item, response.asset_id)
      if (response.status === 'rejected') item.error = '文件未通过验证，请重新上传。'
    } catch (cause) {
      if (controller.signal.aborted) return
      item.status = 'failed'
      if (cause instanceof AssetUploadError) {
        item.error = cause.message
        item.retry = cause.retry
        item.assetId = cause.assetId ?? item.assetId
      } else {
        item.error = '附件上传中断，请重新选择文件。'
      }
    } finally {
      if (!controller.signal.aborted) {
        requests.delete(item.id)
        draft.active = false
        pump(draft)
      }
    }
  }

  function pump(draft: AttachmentDraft) {
    if (draft.active) return
    const next = draft.items.find(item => item.status === 'queued')
    if (next) void run(draft, next, files.get(next.id)!)
  }

  function add(conversationId: number, incoming: File[]) {
    if (!drafts.has(conversationId)) drafts.set(conversationId, { items: [], notice: '', active: false })
    const draft = drafts.get(conversationId)!
    const issues = new Set<string>()
    for (const file of incoming) {
      const problem = stage(draft, file)
      if (problem) issues.add(problem)
      if (draft.items.length >= maxAttachments && problem) break
    }
    draft.notice = [...issues].join(' ')
    pump(draft)
  }

  function stage(draft: AttachmentDraft, file: File) {
    if (draft.items.length >= maxAttachments) {
      return `最多添加 ${maxAttachments} 个附件，其余文件未上传。`
    }
    let mime: string
    try { mime = validateAssetFile(file).mime_type }
    catch (cause) {
      return `${file.name}：${cause instanceof AssetUploadError ? cause.message : '无法读取所选文件。'}`
    }
    const signature = JSON.stringify([file.name, file.size, file.type, file.lastModified])
    if (draft.items.some(item => signatures.get(item.id) === signature)) {
      return `${file.name} 已在附件区。`
    }

    draft.notice = ''
    const item = reactive<AttachmentItem>({
      id: ++sequence, name: file.name, size: file.size,
      mime,
      kind: mime === 'application/pdf' ? 'file' : mime.split('/')[0] as MediaKind, status: 'queued',
      previewUrl: file.type.startsWith('image/') ? URL.createObjectURL(file) : undefined,
    })
    draft.items.push(item)
    files.set(item.id, file)
    signatures.set(item.id, signature)
  }

  function retry(conversationId: number, id: number) {
    const draft = drafts.get(conversationId)
    const item = draft?.items.find(entry => entry.id === id)
    const file = files.get(id)
    if (item?.status === 'verifying' && item.assetId && !polls.has(id)) {
      void poll(item, item.assetId)
      return
    }
    if (!draft || draft.active || item?.status !== 'failed' || !item.retry || !file) return
    draft.notice = ''
    void run(draft, item, file, item.retry === 'confirm' ? item.assetId : undefined)
  }
  function release(item: AttachmentItem) {
    polls.get(item.id)?.abort()
    requests.get(item.id)?.abort()
    requests.delete(item.id)
    files.delete(item.id)
    signatures.delete(item.id)
    if (item.previewUrl) URL.revokeObjectURL(item.previewUrl)
  }
  function remove(conversationId: number, id: number) {
    const draft = drafts.get(conversationId)
    const item = draft?.items.find(entry => entry.id === id)
    if (!draft || !item || requests.has(id)) return
    release(item)
    draft.items = draft.items.filter(entry => entry.id !== id)
    draft.notice = ''
  }
  function forget(conversationId: number) {
    drafts.get(conversationId)?.items.forEach(release)
    drafts.delete(conversationId)
  }
  onScopeDispose(() => { for (const id of drafts.keys()) forget(id) })
  return { get: (id: number) => drafts.get(id), add, retry, remove, forget }
}
