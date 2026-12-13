import assert from 'node:assert/strict'
import { test } from 'node:test'
import { artifactOpenFormat } from '../desktop/shared/artifactFormat.ts'

test('formal artifact dispatch uses matching known formats and ignores unknown or archive associations', () => {
  assert.equal(artifactOpenFormat('delivery.PDF', 'application/pdf'), 'pdf')
  assert.equal(artifactOpenFormat('chart.html', 'text/html'), 'html')
  assert.equal(artifactOpenFormat('sheet.xlsx', 'application/vnd.openxmlformats-officedocument.spreadsheetml.sheet'), 'xlsx')
  assert.equal(artifactOpenFormat('program.py', 'text/x-python'), 'txt')
  assert.equal(artifactOpenFormat('script.sh', 'application/x-sh'), 'txt')
  for (const [name, type] of [
    ['artifact.zip', 'application/zip'], ['program.command', 'text/plain'],
    ['shortcut.url', 'text/plain'], ['program.exe.pdf', 'application/x-msdownload'],
    ['report.pdf.html', 'application/pdf'], ['constructor', 'text/plain'],
    ['payload.constructor', 'text/plain'],
  ]) assert.equal(artifactOpenFormat(name, type), undefined, name)
})
