import { isUserId } from './userIds'

export type LibraryStatus = 'active' | 'disabled'
export interface KnowledgeBase {
  id: string
  name: string
  description: string | null
  owner_user_id: string
  is_owner: boolean
  status: LibraryStatus
  updated_at: string
}

export function decodeKnowledgeBase(body: unknown): KnowledgeBase {
  if (!body || typeof body !== 'object') throw new Error('知识库数据格式无效。')
  const kb = body as KnowledgeBase
  if (typeof kb.id !== 'string' || !/^[\da-f]{8}(?:-[\da-f]{4}){3}-[\da-f]{12}$/i.test(kb.id) ||
      typeof kb.name !== 'string' || (kb.description !== null && typeof kb.description !== 'string') ||
      !isUserId(kb.owner_user_id) || typeof kb.is_owner !== 'boolean' ||
      !['active', 'disabled'].includes(kb.status) || !Number.isFinite(Date.parse(kb.updated_at))) {
    throw new Error('知识库数据格式无效。')
  }
  return kb
}
