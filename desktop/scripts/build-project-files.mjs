import { copyFileSync, mkdirSync, mkdtempSync, rmSync } from 'node:fs'
import { spawnSync } from 'node:child_process'
import { tmpdir } from 'node:os'
import { join } from 'node:path'

if (process.platform === 'darwin') {
  mkdirSync('out/native', { recursive: true })
  const result = spawnSync('/usr/bin/xcrun', [
    'swiftc', '-O', '-o', 'out/native/axis-project-files', 'desktop/native/ProjectFiles.swift',
  ], { stdio: 'inherit' })
  if (result.error) throw result.error
  if (result.status !== 0) process.exit(result.status ?? 1)
}

if (process.platform === 'win32' || process.argv.includes('--win')) {
  const temp = mkdtempSync(join(tmpdir(), 'axis-project-files-'))
  try {
    const result = spawnSync(process.env.AXIS_DOTNET || 'dotnet', [
      'publish', 'desktop/native/ProjectFiles.Windows.csproj', '-c', 'Release',
      '--artifacts-path', join(temp, 'artifacts'), '--output', join(temp, 'output'),
    ], { stdio: 'inherit', windowsHide: true })
    if (result.error) throw result.error
    if (result.status !== 0) throw new Error('Windows 文件助手构建失败')
    mkdirSync('out/native', { recursive: true })
    copyFileSync(join(temp, 'output', 'axis-project-files.exe'), 'out/native/axis-project-files.exe')
  } finally {
    rmSync(temp, { recursive: true, force: true })
  }
}
