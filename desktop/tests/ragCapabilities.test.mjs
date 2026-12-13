import assert from 'node:assert/strict'
import { test } from 'node:test'
import { capabilityReason, parseRagCapabilities, ragFeatures } from '../src/lib/ragCapabilities.ts'

test('capability response keeps features independent and never displays upstream text', () => {
  const scope = Object.fromEntries(ragFeatures.map(key => [key, { available: false, reason_code: 'rag_disabled' }]))
  scope.knowledge_base_management = { available: true, reason_code: null }
  const value = parseRagCapabilities({ ...scope, models: [{ model_id: 'qwen', rag_compatible: false, reason_code: 'unknown' }] })
  assert.equal(value.knowledge_base_management.available, true)
  assert.equal(value.retrieval.available, false)
  assert.equal(capabilityReason(value.models[0].reason_code), '当前不可用')
  assert.throws(() => parseRagCapabilities({ ...scope, agent_rag: { available: true, reason_code: 'rag_disabled' }, models: [] }))
})

test('user IDs stay lossless beyond JavaScript safe integers', async () => {
  const { isUserId, readUserId } = await import('../src/lib/userIds.ts')
  const a = '9007199254740992', b = '9007199254740993'
  assert.equal(readUserId(a, Number(a)), a)
  assert.equal(readUserId(b, Number(b)), b)
  assert.equal(readUserId(undefined, Number(b)), undefined)
  assert.equal(isUserId('9223372036854775808'), false)
  assert.equal(isUserId('01'), false)
})

test('citation UI accepts only a structural server reference with safe location fields', async () => {
  const { publicRagCitations } = await import('../src/lib/ragCitations.ts')
  const id = 'f4f4df7c-89c4-47b2-996c-5fa69222053f'
  const value = { citation_id: id, ordinal: 3, knowledge_base_id: id, document_id: id, document_version_id: id,
    document_name: '样例', source_kind: 'context', locators: [{ page: 2, url: 'https://invalid.example/' }] }
  assert.deepEqual(publicRagCitations([value])[0].locators, [{ page: 2 }])
  assert.deepEqual(publicRagCitations([{ ...value, citation_id: '[[ref:fake]]' }]), [])
  assert.deepEqual(publicRagCitations([value, value]), [])
})

test('disabled knowledge bases retain document management and prevent importing and searching', async () => {
  const { readFileSync } = await import('node:fs')
  const { parse } = await import('@vue/compiler-sfc')
  const { createSSRApp, h } = await import('vue')
  const { renderToString } = await import('@vue/server-renderer')
  const template = name => parse(readFileSync(new URL(`../src/components/rag/${name}.vue`, import.meta.url), 'utf8')).descriptor.template.content
  const documentTemplate = template('RagDocumentPanel')
  for (const status of ['disabled', 'active']) {
    const library = { id: 'fixture', status, is_owner: true }
    const documentPanel = {
      props: ['library'],
      data: () => ({ loading: false, canImport: true, error: '', stale: false,
        rows: [{ document_version_id: 'v1', name: '现有文档', status: 'ready', progress: 100 }],
        docStatusLabel: { ready: '就绪' }, page: 1, more: false, selected: undefined,
        uploadOpen: false, confirming: undefined, reload() {}, select() {} }),
      template: documentTemplate,
      components: { AppDialog: { render: () => null } },
    }
    const app = createSSRApp({
      data: () => ({ capabilities: { knowledge_base_management: { available: true } }, loading: false, error: '', refresh() {} }),
      template: template('KnowledgeBaseWorkspace'),
      components: {
        KnowledgeBaseList: { setup: (_, { slots }) => () => slots.detail({ library }) },
        RagDocumentPanel: documentPanel,
        RagSearchPanel: { render: () => h('div', { 'data-test': 'search-panel' }) },
        RefreshCw: { render: () => null }, LoaderCircle: { render: () => null }, Database: { render: () => null },
      },
    })
    const html = await renderToString(app)
    assert.match(html, /现有文档/)
    const button = html.match(/<button[^>]*>导入文档<\/button>/)?.[0]
    assert.ok(button)
    assert.equal(/\bdisabled\b/.test(button), status === 'disabled')
    assert.equal(html.includes('data-test="search-panel"'), status === 'active')
  }
})
