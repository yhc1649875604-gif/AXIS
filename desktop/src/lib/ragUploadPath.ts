// 校验当前工作台签发的原件单对象路径。
const ragOriginalKey = /^assets\/[1-9]\d*\/rag\/daily\/([a-f0-9]{32})\.[a-z]+$/

export function isRagOriginalKey(objectKey: string, assetId: string): boolean {
  const match = ragOriginalKey.exec(objectKey)
  return match !== null && match[0] === objectKey && match[1] === assetId.replaceAll('-', '').toLowerCase()
}
