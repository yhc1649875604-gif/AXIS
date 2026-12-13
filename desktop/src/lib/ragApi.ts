import { request } from './api'
import { parseRagCapabilities } from './ragCapabilities'
import { decodeKnowledgeBase, type LibraryStatus } from './ragKnowledgeBases'

const root = '/knowledge-bases'
export const knowledgeBasePageSize = 20
type KnowledgeBaseInput = { name: string; description: string | null }

export const ragApi = {
  async capabilities(knowledgeBaseId?: string, signal?: AbortSignal) {
    const query = knowledgeBaseId ? `?knowledge_base_id=${encodeURIComponent(knowledgeBaseId)}` : ''
    return parseRagCapabilities(await request<unknown>(`/api/rag/capabilities${query}`, { signal }))
  },
  async libraries(status: LibraryStatus | 'all', page: number, signal?: AbortSignal) {
    const body = await request<unknown>(`${root}?page=${page}&page_size=${knowledgeBasePageSize}&status=${status}`, { signal })
    if (!Array.isArray(body)) throw new Error('知识库列表格式无效。')
    return body.map(decodeKnowledgeBase)
  },
  async library(id: string, signal?: AbortSignal) {
    return decodeKnowledgeBase(await request(`${root}/${id}`, { signal }))
  },
  async saveLibrary(id: string | undefined, input: Partial<KnowledgeBaseInput>) {
    return decodeKnowledgeBase(await request(id ? `${root}/${id}` : root, { method: id ? 'PATCH' : 'POST', body: JSON.stringify(input) }))
  },
  async updateLibraryStatus(id: string, status: LibraryStatus) {
    return decodeKnowledgeBase(await request(`${root}/${id}/status`, { method: 'PATCH', body: JSON.stringify({ status }) }))
  },
  deleteLibrary(id: string) { return request<void>(`${root}/${id}`, { method: 'DELETE' }) },
}
