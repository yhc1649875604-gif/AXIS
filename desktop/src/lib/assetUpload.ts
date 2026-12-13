import { ApiError, request } from './api'
import { isRagOriginalKey } from './ragUploadPath'

const limitsMiB = new Map<string, number>([
  ['image/jpeg', 20], ['image/png', 20], ['image/webp', 20], ['image/heic', 20],
  ['audio/mpeg', 50], ['audio/wav', 50], ['audio/mp4', 50],
  ['video/mp4', 100], ['video/quicktime', 100], ['application/pdf', 50],
])
export const ASSET_ACCEPT = [...limitsMiB.keys()].join(',')
const uploadTimeout = 120_000
const uuid = /^[a-f\d]{8}-(?:[a-f\d]{4}-){3}[a-f\d]{12}$/i

interface AssetUploadInitRequest { mime_type: string; size_bytes: number }
interface StsCredentials {
  access_key_id: string
  access_key_secret: string
  security_token: string
  expiration: string
}
interface AssetUploadInitResponse {
  asset_id: string
  bucket: string
  region: string
  object_key: string
  upload_expires_at: string
  credentials: StsCredentials
}
type VerificationStatus = 'verifying' | 'ready' | 'rejected'
export interface AssetUploadCompleteResponse { asset_id: string; status: VerificationStatus }
export interface AssetStatusResponse extends AssetUploadCompleteResponse {
  verification_pending: boolean
  reason: 'invalid_content' | 'object_changed' | 'unsupported_object' | 'verification_failed' | 'verification_interrupted' | null
}
export type AssetUploadPhase = 'uploading' | 'confirming'
export type UploadRetry = 'upload' | 'confirm' | null

export class AssetUploadError extends Error {
  constructor(message: string, readonly retry: UploadRetry = null, readonly assetId?: string) {
    super(message)
    this.name = 'AssetUploadError'
  }
}

// 对齐 AssetService 的初始业务限制，仅用于提早提示，校验仍由后端负责。
export function validateAssetFile(file: File): AssetUploadInitRequest {
  const mime = file.type.trim().toLowerCase()
  const limit = limitsMiB.get(mime)
  if (!limit) throw new AssetUploadError('不支持该文件类型。请选择 JPEG、PNG、WebP、HEIC、MP3、WAV、M4A、MP4、MOV 或 PDF。')
  if (!file.size) throw new AssetUploadError('请选择非空文件。')
  if (file.size > limit * 1024 * 1024) throw new AssetUploadError(`此文件类型最多允许 ${limit} MiB。`)
  return { mime_type: mime, size_bytes: file.size }
}

function initError(cause: unknown) {
  const status = cause instanceof ApiError ? cause.status : 0
  if (status === 401) return new AssetUploadError('登录已失效，请重新登录。')
  if (status === 403) return new AssetUploadError('当前账号没有上传权限。')
  if (status === 413) return new AssetUploadError('文件超过服务端的大小限制，请选择更小的文件。')
  if (status === 415) return new AssetUploadError('服务端不支持该文件类型，请重新选择。')
  if (status === 422) return new AssetUploadError('上传申请参数无效，请重新选择文件。')
  if (status === 429) return new AssetUploadError('上传申请过于频繁，请稍后重试。', 'upload')
  if (status >= 500) return new AssetUploadError('上传授权服务暂时不可用，请稍后重试。', 'upload')
  return new AssetUploadError('无法取得上传授权，请检查网络后重试。', 'upload')
}

function assertUploadGrant(grant: AssetUploadInitResponse) {
  const credentials = grant?.credentials
  if (!grant || typeof grant.asset_id !== 'string' || !uuid.test(grant.asset_id) ||
      typeof grant.bucket !== 'string' || !/^[a-z\d][a-z\d-]{1,61}[a-z\d]$/.test(grant.bucket) ||
      typeof grant.region !== 'string' || !/^(?:oss-)?[a-z\d]+(?:-[a-z\d]+)+$/.test(grant.region) ||
      typeof grant.object_key !== 'string' || !grant.object_key ||
      !credentials || ![credentials.access_key_id, credentials.access_key_secret, credentials.security_token]
        .every(value => typeof value === 'string' && value.trim())) {
    throw new AssetUploadError('服务端返回的上传授权格式有误，请稍后重试。', 'upload')
  }
  const expiresAt = Math.min(Date.parse(grant.upload_expires_at), Date.parse(credentials.expiration))
  if (!Number.isFinite(expiresAt) || expiresAt <= Date.now()) {
    throw new AssetUploadError('上传授权已过期，请重新申请后上传。', 'upload')
  }
}

function putError(cause: unknown, assetId: string) {
  // OSS 错误可能带有签名、请求头或凭证，只读取状态和错误类别。
  const { status, code, name } = (cause ?? {}) as { status?: number; code?: string; name?: string }
  if (['SecurityTokenExpired', 'ExpiredToken', 'InvalidSecurityToken'].includes(code ?? '')) {
    return new AssetUploadError('OSS 临时授权已失效，请重新申请后上传。', 'upload', assetId)
  }
  if (status === 401 || status === 403) {
    return new AssetUploadError('OSS 拒绝上传。请重新申请授权，若仍失败请检查权限和签名配置。', 'upload', assetId)
  }
  if (status === 409 || status === 412 || code === 'FileAlreadyExists') {
    return new AssetUploadError('OSS 已有同名对象。可检查本次上传结果。', 'confirm', assetId)
  }
  if (status === 429) return new AssetUploadError('本机上传繁忙，请稍后重试。', 'upload', assetId)
  if (status === 413) return new AssetUploadError('OSS 拒绝了超限文件，请选择更小的文件。')
  if (status === 415 || status === 422 || status === 400) {
    return new AssetUploadError('OSS 拒绝了文件或上传参数，请检查文件后重新选择。')
  }
  const timeout = name?.includes('Timeout') || code === 'RequestTimeout' || status === -2 || status === 408 || status === 504
  return new AssetUploadError(
    timeout ? 'OSS 上传超时，可检查对象是否已上传。' : '无法确认 OSS 上传结果，请检查网络或 CORS 后重试确认。',
    'confirm', assetId,
  )
}

export async function putFile(file: File, data: AssetUploadInitRequest, signal: AbortSignal, onUploading: (assetId: string) => void, initPath = '/api/assets/upload-init') {
  if (window.axis) {
    let assetId: string
    try {
      const grant = await request<{ asset_id: string }>(initPath, { method: 'POST', body: JSON.stringify(data), signal })
      assetId = grant.asset_id
      if (typeof assetId !== 'string' || !uuid.test(assetId)) throw new Error('Invalid asset ID')
    } catch (cause) {
      signal.throwIfAborted()
      throw initError(cause)
    }
    onUploading(assetId)
    try {
      // Electron 的自定义协议桥接收字节，避免直接交付本地文件路径。
      const body = await file.arrayBuffer()
      signal.throwIfAborted()
      const response = await fetch(`/__axis_upload/${assetId}`, { method: 'PUT', body, signal, credentials: 'omit' })
      if (!response.ok) {
        const error = await response.json().catch(() => null)
        throw { status: response.status, code: error?.code }
      }
    } catch (cause) {
      signal.throwIfAborted()
      throw putError(cause, assetId)
    }
    return assetId
  }
  let OSS: typeof import('ali-oss').default
  try { ({ default: OSS } = await import('ali-oss')) }
  catch { throw new AssetUploadError('无法加载上传组件，请检查网络后重试。', 'upload') }
  signal.throwIfAborted()
  let grant: AssetUploadInitResponse
  try {
    grant = await request(initPath, { method: 'POST', body: JSON.stringify(data), signal })
  } catch (cause) {
    signal.throwIfAborted()
    throw initError(cause)
  }
  signal.throwIfAborted()
  assertUploadGrant(grant)
  if (initPath !== '/api/assets/upload-init' && !isRagOriginalKey(grant.object_key, grant.asset_id)) {
    throw new AssetUploadError('知识库原件上传路径不符合约定。')
  }
  const region = grant.region.startsWith('oss-') ? grant.region : `oss-${grant.region}`
  onUploading(grant.asset_id)
  try {
    const client = new OSS({
      region,
      bucket: grant.bucket,
      accessKeyId: grant.credentials.access_key_id,
      accessKeySecret: grant.credentials.access_key_secret,
      stsToken: grant.credentials.security_token,
      authorizationV4: true,
      secure: true,
      timeout: uploadTimeout,
      retryMax: 0,
      // 每个客户端只服务于一次对象上传，过期时由用户显式重新申请。
      refreshSTSTokenInterval: uploadTimeout,
    })
    await client.put(grant.object_key, file, {
      mime: data.mime_type,
      headers: { 'Content-Type': data.mime_type, 'x-oss-forbid-overwrite': 'true' },
    })
  } catch (cause) {
    signal.throwIfAborted()
    throw putError(cause, grant.asset_id)
  }
  // 普通 put 没有可靠的取消接口。忽略已移除条目的结果，并阻止后续确认。
  signal.throwIfAborted()
  return grant.asset_id
}

export async function confirmAssetUpload(assetId: string, signal: AbortSignal): Promise<AssetUploadCompleteResponse> {
  if (!uuid.test(assetId)) throw new AssetUploadError('资源标识无效，请重新选择文件。')
  let response: AssetUploadCompleteResponse
  try {
    response = await request(`/api/assets/${assetId}/complete`, { method: 'POST', signal })
  } catch (cause) {
    signal.throwIfAborted()
    const status = cause instanceof ApiError ? cause.status : 0
    if (status === 401) throw new AssetUploadError('登录已失效，请重新登录。')
    if (status === 403 || status === 404) throw new AssetUploadError('资源不存在或无法访问，请重新选择文件。')
    if (status === 422) throw new AssetUploadError('文件未通过元数据确认，请检查后重新选择。')
    if (status === 409) {
      throw new AssetUploadError('后端暂未确认对象。可重试确认，若持续失败，请移除后重新选择文件。', 'confirm', assetId)
    }
    throw new AssetUploadError('暂时无法确认上传，可重试确认，无需重新上传。', 'confirm', assetId)
  }
  signal.throwIfAborted()
  if (response?.asset_id !== assetId || !['verifying', 'ready', 'rejected'].includes(response.status)) {
    throw new AssetUploadError('后端未返回预期的资源状态，请重试确认。', 'confirm', assetId)
  }
  return response
}

export async function getAssetStatus(assetId: string, signal: AbortSignal): Promise<AssetStatusResponse> {
  if (!uuid.test(assetId)) throw new AssetUploadError('资源标识无效。')
  const result = await request<AssetStatusResponse>(`/api/assets/${assetId}`, { signal })
  if (result?.asset_id !== assetId || !['verifying', 'ready', 'rejected'].includes(result.status)) {
    throw new AssetUploadError('暂时无法读取文件验证状态。')
  }
  return result
}

export async function uploadAsset(file: File, signal: AbortSignal, onPhase: (phase: AssetUploadPhase, assetId: string) => void) {
  const data = validateAssetFile(file)
  const assetId = await putFile(file, data, signal, id => onPhase('uploading', id))
  onPhase('confirming', assetId)
  return confirmAssetUpload(assetId, signal)
}
