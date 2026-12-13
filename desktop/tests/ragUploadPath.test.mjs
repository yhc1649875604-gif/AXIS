import assert from 'node:assert/strict'
import { test } from 'node:test'
import { isRagOriginalKey } from '../src/lib/ragUploadPath.ts'

const assetId = 'f4f4df7c-89c4-47b2-996c-5fa69222053f'
const leaf = 'f4f4df7c89c447b2996c5fa69222053f.md'
const prefix = 'assets/9007199254740993/rag/'

test('RAG upload grants accept the configured source object path', () => {
  assert.equal(isRagOriginalKey(prefix + 'daily/' + leaf, assetId), true)
  assert.equal(isRagOriginalKey(prefix + leaf, assetId), false)
})

test('RAG upload rejects foreign paths, extra segments and mismatched asset IDs', () => {
  for (const key of [
    'rag/daily/' + leaf,
    'assets/27/' + leaf,
    prefix + 'test/' + leaf,
    prefix + 'daily/../' + leaf,
    prefix + 'daily/nested/' + leaf,
    prefix + 'daily/f4f4df7c89c447b2996c5fa692220530.md',
    prefix + 'daily/' + leaf + '\n',
  ]) {
    assert.equal(isRagOriginalKey(key, assetId), false, JSON.stringify(key))
  }
})
