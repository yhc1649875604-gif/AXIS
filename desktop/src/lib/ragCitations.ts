export interface RagCitation {
  citation_id: string
  ordinal: number
  knowledge_base_id: string
  document_id: string
  document_version_id: string
  document_name: string
  source_kind: 'chunk' | 'context' | 'parent'
  locators: CitationLocation[]
}
interface CitationLocation {
  page?: number
  slide?: number
  frame?: number
  sheet?: string
  cell_range?: string
  line_start?: number
  line_end?: number
}

const uuid = /^[a-f\d]{8}(?:-[a-f\d]{4}){3}-[a-f\d]{12}$/i
export function publicRagCitations(value: unknown): RagCitation[] {
  if (!Array.isArray(value) || value.length > 8) return []
  const ids = new Set<string>()
  const ordinals = new Set<number>()
  const result: RagCitation[] = []
  for (const row of value) {
    if (!row || typeof row !== 'object' || typeof row.citation_id !== 'string'
        || ![row.citation_id, row.knowledge_base_id, row.document_id, row.document_version_id].every(id => typeof id === 'string' && uuid.test(id))
        || !Number.isInteger(row.ordinal) || row.ordinal < 1 || row.ordinal > 8
        || typeof row.document_name !== 'string' || !['chunk','context','parent'].includes(row.source_kind)
        || !Array.isArray(row.locators) || row.locators.length > 4 || ids.has(row.citation_id) || ordinals.has(row.ordinal)) return []
    const locators: CitationLocation[] = []
    for (const source of row.locators) {
      if (!source || typeof source !== 'object') return []
      const locator: CitationLocation = {}
      for (const field of ['page', 'slide', 'frame', 'line_start', 'line_end'] as const) {
        if (Number.isSafeInteger(source[field]) && source[field] > 0) locator[field] = source[field]
      }
      if (typeof source.sheet === 'string' && source.sheet.length <= 128) locator.sheet = source.sheet
      if (locator.sheet && typeof source.cell_range === 'string' && source.cell_range.length <= 40) locator.cell_range = source.cell_range
      locators.push(locator)
    }
    const { citation_id, ordinal, knowledge_base_id, document_id, document_version_id, document_name, source_kind } = row
    ids.add(citation_id)
    ordinals.add(ordinal)
    result.push({ citation_id, ordinal, knowledge_base_id, document_id, document_version_id, document_name, source_kind, locators })
  }
  return result
}
