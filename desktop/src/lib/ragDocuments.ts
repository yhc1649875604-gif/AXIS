import { request } from './api'
import { confirmAssetUpload, putFile } from './assetUpload'

const mimeRules = new Map<string, [string, number]>([
  ['pdf', ['application/pdf', 50]], ['jpg', ['image/jpeg', 20]], ['jpeg', ['image/jpeg', 20]],
  ['png', ['image/png', 20]], ['webp', ['image/webp', 20]], ['tiff', ['image/tiff', 20]],
  ['tif', ['image/tiff', 20]], ['txt', ['text/plain', 20]], ['md', ['text/markdown', 20]],
  ['csv', ['text/csv', 20]], ['tsv', ['text/tab-separated-values', 20]],
  ['docx', ['application/vnd.openxmlformats-officedocument.wordprocessingml.document', 50]],
  ['pptx', ['application/vnd.openxmlformats-officedocument.presentationml.presentation', 50]],
  ['xlsx', ['application/vnd.openxmlformats-officedocument.spreadsheetml.sheet', 50]],
])
export const ragUploadAccept = [...mimeRules.keys()].map(ext => '.' + ext).join(',')

const statuses = ['pending', 'processing', 'failed', 'ready', 'deleting'] as const
type DocStatus = typeof statuses[number]
export const docStatusLabel: Record<DocStatus, string> = {
  pending: '已受理', processing: '处理中',
  failed: '处理失败', ready: '已发布，可检索', deleting: '删除中，已退出检索',
}
export interface RagDocument {
  document_id: string
  document_version_id: string
  knowledge_base_id: string
  name: string
  status: DocStatus
  progress: number
  diagnostic?: { code: string; next_action: string } | null
}
export interface ImportInput { name: string; source_asset_id: string }

const pathFor = (kb: string) => `/knowledge-bases/${encodeURIComponent(kb)}/documents`
const uuid = /^[a-f\d]{8}(?:-[a-f\d]{4}){3}-[a-f\d]{12}$/i

function document(body: unknown, kb: string): RagDocument {
  if (!body || typeof body !== 'object') throw new Error('文档响应无效。')
  const row = body as RagDocument
  if (row.knowledge_base_id !== kb || !uuid.test(row.document_id) || !uuid.test(row.document_version_id)
      || typeof row.name !== 'string' || !statuses.includes(row.status) || !Number.isInteger(row.progress)
      || row.progress < 0 || row.progress > 100 || (row.progress === 100) !== (row.status === 'ready')) {
    throw new Error('文档响应无效。')
  }
  return row
}

export const documentApi = {
  async list(kb: string, page: number, signal?: AbortSignal) {
    const body = await request<unknown>(`${pathFor(kb)}?page=${page}&page_size=20`, { signal })
    if (!Array.isArray(body)) throw new Error('文档列表响应无效。')
    return body.map(row => document(row, kb))
  },
  async detail(kb: string, id: string, signal?: AbortSignal) {
    const row = document(await request(`${pathFor(kb)}/${id}`, { signal }), kb)
    if (row.document_id !== id) throw new Error('文档响应身份不一致。')
    return row
  },
  async upload(kb: string, file: File, signal: AbortSignal, onAsset: (id: string) => void) {
    const format = mimeRules.get(file.name.split('.').at(-1)?.toLowerCase() ?? '')
    if (!format || !file.size || file.size > format[1] * 1024 ** 2) {
      throw new Error('文件类型、内容大小或扩展名不符合知识库上传要求。')
    }
    return putFile(file, { mime_type: format[0], size_bytes: file.size }, signal, onAsset, `${pathFor(kb)}/upload-init`)
  },
  confirm: confirmAssetUpload,
  async assetStatus(id: string, signal: AbortSignal) {
    const row = await request<{ asset_id: string; status: string; verification_pending: boolean; reason?: string }>(`/api/assets/${id}`, { signal })
    if (row?.asset_id !== id || !['pending', 'verifying', 'ready', 'rejected', 'expired'].includes(row.status)) {
      throw new Error('原件验证状态无效。')
    }
    return row
  },
  async admit(kb: string, input: ImportInput, signal: AbortSignal) {
    return document(await request(pathFor(kb), { method: 'POST', body: JSON.stringify(input), signal }), kb)
  },
  async mutate(kb: string, id: string, cancel: boolean) {
    const row = document(await request(`${pathFor(kb)}/${id}${cancel ? '/cancel' : ''}`, { method: cancel ? 'POST' : 'DELETE' }), kb)
    if (row.document_id !== id) throw new Error('文档响应身份不一致。')
    return row
  },
}
