const documentTypes: Record<string, readonly string[]> = {
  pdf: ['application/pdf'],
  html: ['text/html'], htm: ['text/html'],
  docx: ['application/vnd.openxmlformats-officedocument.wordprocessingml.document'],
  xlsx: ['application/vnd.openxmlformats-officedocument.spreadsheetml.sheet'],
  pptx: ['application/vnd.openxmlformats-officedocument.presentationml.presentation'],
  csv: ['text/csv'], txt: ['text/plain'], json: ['application/json'], md: ['text/markdown'],
  png: ['image/png'], jpg: ['image/jpeg'], jpeg: ['image/jpeg'], webp: ['image/webp'],
  mp3: ['audio/mpeg'], wav: ['audio/wav', 'audio/x-wav'], ogg: ['audio/ogg', 'video/ogg'],
  m4a: ['audio/mp4', 'audio/x-m4a'], mp4: ['video/mp4'], webm: ['video/webm', 'audio/webm'],
  mov: ['video/quicktime'], flac: ['audio/flac', 'audio/x-flac'],
}
const sourceExtensions = new Set(['py', 'js', 'mjs', 'cjs', 'ts', 'tsx', 'jsx', 'css', 'scss', 'sql',
  'sh', 'bash', 'go', 'rs', 'c', 'cpp', 'h', 'java', 'xml', 'yaml', 'yml', 'toml', 'ini', 'log'])

export function artifactOpenFormat(filename: string, mime: string): string | undefined {
  const extension = /\.([a-z0-9]+)$/i.exec(filename)?.[1].toLowerCase()
  if (!extension) return
  if (Object.hasOwn(documentTypes, extension) && documentTypes[extension].includes(mime)) return extension
  // Give source bytes a text association, never an executable association.
  if (sourceExtensions.has(extension) && /^(text\/[\w.+-]+|application\/(javascript|xml|yaml|x-sh|x-shellscript|sql|octet-stream))$/.test(mime)) return 'txt'
}
