import { ApiError, request, requestBlob } from './api'

export interface SourceLocator {
  page?: number | null
  slide?: number | null
  frame?: number | null
  sheet?: string | null
  cell_range?: string | null
  line_start?: number | null
  line_end?: number | null
}
interface EvidenceText { text: string; source_spans: SourceLocator[] }
interface EvidenceIdentity { knowledge_base_id: string; document_id: string; document_version_id: string }
export interface EvidenceHit extends EvidenceIdentity {
  rank: number
  id: string
  document_name: string
  chunk_type: string
  fusion_score: number | null
  rerank_score: number
  chunk: EvidenceText
  context: EvidenceText | null
  parent_ref: string | null
  parent_status: 'not_applicable' | 'included' | 'omitted_budget'
}
interface Parent extends EvidenceText, EvidenceIdentity { ref: string }
export interface SearchResult {
  status: 'ok' | 'no_evidence' | 'budget_insufficient'
  budget_limited: boolean
  retrieval_mode: 'hybrid' | null
  hits: EvidenceHit[]
  parents: Parent[]
}

export function locationLabel(source: SourceLocator): string {
  const parts = []
  if (source.page) parts.push(`物理第 ${source.page} 页`)
  if (source.slide) parts.push(`第 ${source.slide} 张幻灯片`)
  if (source.sheet) parts.push(source.cell_range ? `${source.sheet} · ${source.cell_range}` : source.sheet)
  if (source.line_start) parts.push(source.line_end && source.line_end !== source.line_start
    ? `第 ${source.line_start}–${source.line_end} 行` : `第 ${source.line_start} 行`)
  if (source.frame) parts.push(`图像帧 ${source.frame}`)
  return parts.join(' · ') || '文档级位置'
}

const errorLabels: Record<string, string> = {
  RAG_UNAVAILABLE: '知识库检索服务暂不可用。',
  RAG_BUSY: '检索队列繁忙，请稍后重试。',
  RAG_DEADLINE: '检索处理超时。',
  RAG_SCOPE_TOO_LARGE: '请缩小范围并指定文档。',
  RAG_QUERY_INVALID: '请输入符合限制的检索问题。',
  RERANK_PAIR_TOO_LONG: '问题与证据配对过长，请缩短问题。',
}
export function searchError(cause: unknown): string {
  if (cause instanceof ApiError) {
    if (cause.status === 404) return '此知识库、文档或版本已不可访问。'
    if (cause.code && Object.hasOwn(errorLabels, cause.code)) return errorLabels[cause.code]
  }
  return '无法完成检索，请稍后重试。'
}

function validEvidence(value: EvidenceText | null): value is EvidenceText {
  return !!value && typeof value.text === 'string' && Array.isArray(value.source_spans)
    && value.source_spans.every(source => source && typeof source === 'object')
}
const identityMatches = (a: EvidenceIdentity, b: EvidenceIdentity) =>
  a.knowledge_base_id === b.knowledge_base_id && a.document_id === b.document_id && a.document_version_id === b.document_version_id

export async function searchKnowledgeBase(kbId: string, query: string, documentId: string | undefined, signal: AbortSignal) {
  const result = await request<SearchResult>(`/knowledge-bases/${kbId}/search`, {
    method: 'POST', signal, body: JSON.stringify({ query, ...(documentId ? { document_id: documentId } : {}) }),
  }, 34_000)
  if (!result || !['ok', 'no_evidence', 'budget_insufficient'].includes(result.status)
      || (result.retrieval_mode !== 'hybrid' && result.retrieval_mode !== null)
      || typeof result.budget_limited !== 'boolean' || !Array.isArray(result.hits) || !Array.isArray(result.parents)
      || result.hits.some(hit => !hit || hit.knowledge_base_id !== kbId || (documentId && hit.document_id !== documentId)
        || (hit.fusion_score !== null && !Number.isFinite(hit.fusion_score)) || !Number.isFinite(hit.rerank_score)
        || !validEvidence(hit.chunk) || (hit.context !== null && !validEvidence(hit.context))
        || (hit.parent_status === 'included' && !result.parents.some(parent => parent?.ref === hit.parent_ref
          && identityMatches(hit, parent) && validEvidence(parent))))) {
    throw new Error('检索响应与当前配置或来源契约不符。')
  }
  return result
}

export function parentFor(hit: EvidenceHit, result: SearchResult) {
  return hit.parent_status === 'included'
    ? result.parents.find(parent => parent.ref === hit.parent_ref && identityMatches(hit, parent))
    : undefined
}

export async function downloadRagOriginal(path: string, signal: AbortSignal) {
  let filename: string | undefined
  const file = await requestBlob(path, signal, (headers) => {
    const disposition = headers.get('Content-Disposition') ?? ''
    const encoded = /(?:^|;)\s*filename\*=UTF-8''([^;]+)/i.exec(disposition)?.[1]
    filename = encoded ? decodeURIComponent(encoded) : /(?:^|;)\s*filename="([^"]+)"/i.exec(disposition)?.[1]
  })
  if (file.type !== 'application/octet-stream') throw new Error('原件响应类型不符合下载契约。')
  if (!filename) throw new Error('原件响应缺少文件名。')
  const url = URL.createObjectURL(file)
  const anchor = document.createElement('a')
  anchor.href = url
  anchor.download = filename
  anchor.click()
  setTimeout(() => URL.revokeObjectURL(url), 1000)
}

export function originalPath(kb: string, documentId: string, versionId?: string) {
  return `/knowledge-bases/${encodeURIComponent(kb)}/documents/${encodeURIComponent(documentId)}/original`
    + (versionId ? `?expected_document_version_id=${encodeURIComponent(versionId)}` : '')
}
