export const ragFeatures = [
  'knowledge_base_management',
  'document_import',
  'retrieval',
  'agent_rag',
] as const

type FeatureKey = typeof ragFeatures[number]
const reasonLabels: Readonly<Record<string, string>> = {
  rag_disabled: '当前服务已关闭知识库',
  rag_not_configured: '知识库尚未配置完成，请检查向量库和文件授权配置。',
  retrieval_worker_unavailable: '检索模型服务未连接，启动后请刷新。',
  owner_required: '仅知识库所有者可操作',
  knowledge_base_disabled: '此知识库已停用',
  import_unavailable: '文档导入受理暂不可用',
  retrieval_unavailable: '知识库检索暂不可用',
  agent_unavailable: '知识库问答暂不可用',
  model_incompatible: '此模型当前不可用于知识库问答',
}

interface Capability { available: boolean; reason_code: string | null }
export interface ModelCapability { model_id: string; rag_compatible: boolean; reason_code: string | null }
export type RagCapabilities = Record<FeatureKey, Capability> & { models: ModelCapability[] }

export function capabilityReason(code: string | null): string {
  return code && Object.hasOwn(reasonLabels, code) ? reasonLabels[code] : '当前不可用'
}

function isRecord(value: unknown): value is Record<string, unknown> {
  return typeof value === 'object' && value !== null && !Array.isArray(value)
}

function assertReason(enabled: boolean, reason: unknown): asserts reason is string | null {
  if (enabled ? reason !== null : typeof reason !== 'string' || !reason) {
    throw new Error('知识库能力响应格式无效。')
  }
}

export function parseRagCapabilities(value: unknown): RagCapabilities {
  if (!isRecord(value) || !Array.isArray(value.models)) throw new Error('知识库能力响应格式无效。')
  const read = (key: FeatureKey): Capability => {
    const feature = value[key]
    if (!isRecord(feature) || typeof feature.available !== 'boolean') throw new Error('知识库能力响应格式无效。')
    assertReason(feature.available, feature.reason_code)
    return { available: feature.available, reason_code: feature.reason_code }
  }
  const models = value.models.map((model: unknown): ModelCapability => {
    if (!isRecord(model) || typeof model.model_id !== 'string' || !model.model_id.trim() || typeof model.rag_compatible !== 'boolean') {
      throw new Error('知识库模型能力响应格式无效。')
    }
    assertReason(model.rag_compatible, model.reason_code)
    return { model_id: model.model_id, rag_compatible: model.rag_compatible, reason_code: model.reason_code }
  })
  if (new Set(models.map(model => model.model_id)).size !== models.length) throw new Error('知识库模型能力存在重复。')
  return {
    knowledge_base_management: read('knowledge_base_management'),
    document_import: read('document_import'),
    retrieval: read('retrieval'),
    agent_rag: read('agent_rag'),
    models,
  }
}
