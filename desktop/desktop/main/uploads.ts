import OSS from 'ali-oss'

const uploadTimeout = 120_000
const maxSize = 100 * 1024 * 1024
const uuid = /^[a-f\d]{8}-(?:[a-f\d]{4}-){3}[a-f\d]{12}$/i
const uploadInit = /^\/backend\/(?:api\/assets\/upload-init|knowledge-bases\/[a-f\d-]+\/documents\/upload-init)$/i
interface Grant {
  asset_id: string
  bucket: string
  region: string
  object_key: string
  upload_expires_at: string
  credentials: { access_key_id: string; access_key_secret: string; security_token: string; expiration: string }
}
interface PendingUpload { grant: Grant; expires: number; mime: string; size: number; token: string }

export function createUploads(getToken: () => string | null) {
  const pending = new Map<string, PendingUpload>()
  let active = 0

  async function capture(request: Request, pathname: string, forward: () => Promise<Response>) {
    const token = getToken()
    if (!uploadInit.test(pathname) || request.method !== 'POST' || !token || request.headers.get('authorization') !== `Bearer ${token}`) {
      return forward()
    }
    let params: { mime_type?: unknown; size_bytes?: unknown } = {}
    try { params = await request.clone().json() } catch { /* 交由 FastAPI 校验。 */ }
    const response = await forward()
    if (!response.ok || token !== getToken()) return response
    const mime = params?.mime_type
    const size = params?.size_bytes
    try {
      const grant = await response.json() as Grant
      const id = grant.asset_id
      const credentials = grant.credentials
      const expires = Math.min(Date.parse(grant.upload_expires_at), Date.parse(credentials.expiration))
      const key = /^assets\/[1-9]\d*\/(rag\/daily\/)?([a-f\d]{32})\.[a-z\d]+$/.exec(grant.object_key)
      const rag = pathname.startsWith('/backend/knowledge-bases/')
      if (typeof id !== 'string' || !uuid.test(id) || !key || Boolean(key[1]) !== rag || key[2] !== id.replaceAll('-', '').toLowerCase() ||
          !/^[a-z\d][a-z\d-]{1,61}[a-z\d]$/.test(grant.bucket) || !/^(?:oss-)?[a-z\d]+(?:-[a-z\d]+)+$/.test(grant.region) ||
          ![credentials.access_key_id, credentials.access_key_secret, credentials.security_token].every(value => typeof value === 'string' && value.trim()) ||
          !Number.isFinite(expires) || expires <= Date.now() || typeof mime !== 'string' || !/^[a-z\d.+-]+\/[a-z\d.+-]+$/i.test(mime) ||
          typeof size !== 'number' || !Number.isSafeInteger(size) || size <= 0 || size > maxSize) throw new Error('invalid grant')
      if (token !== getToken()) return new Response(null, { status: 401 })
      for (const [key, item] of pending) if (item.expires <= Date.now()) pending.delete(key)
      if (pending.size >= 32) return Response.json({ detail: '上传请求过多。' }, { status: 429 })
      pending.set(id, { grant, expires, mime, size, token })
      // STS 凭证和 OSS 对象地址仅保留在 Main 中。
      return Response.json({ asset_id: id }, { status: response.status })
    } catch { return Response.json({ detail: '上传授权无效。' }, { status: 502 }) }
  }

  async function upload(request: Request, id: string) {
    const item = pending.get(id)
    if (request.method !== 'PUT' || !uuid.test(id) || !item || item.token !== getToken() || item.expires <= Date.now()) {
      return new Response(null, { status: 403 })
    }
    if (active >= 2) return new Response(null, { status: 429 })
    const reader = request.body?.getReader()
    if (!reader) return new Response(null, { status: 400 })
    active++
    pending.delete(id)
    const { grant, mime, size } = item
    const client = new OSS({
      region: grant.region.startsWith('oss-') ? grant.region : `oss-${grant.region}`,
      bucket: grant.bucket,
      accessKeyId: grant.credentials.access_key_id,
      accessKeySecret: grant.credentials.access_key_secret,
      stsToken: grant.credentials.security_token,
      authorizationV4: true,
      secure: true,
      timeout: uploadTimeout,
      retryMax: 0,
      refreshSTSTokenInterval: uploadTimeout,
    })
    try {
      const bytes = Buffer.allocUnsafe(size)
      let received = 0
      for (;;) {
        const chunk = await reader.read()
        if (chunk.done) break
        if (received + chunk.value.byteLength > size) return new Response(null, { status: 413 })
        bytes.set(chunk.value, received)
        received += chunk.value.byteLength
      }
      if (received !== size || item.token !== getToken()) return new Response(null, { status: 400 })
      request.signal.throwIfAborted()
      await client.put(grant.object_key, bytes, {
        mime,
        headers: { 'Content-Type': mime, 'x-oss-forbid-overwrite': 'true' },
      })
      return new Response(null, { status: 204 })
    } catch (cause) {
      const { status, code } = cause as { status?: number; code?: string }
      const knownCodes = ['SecurityTokenExpired', 'ExpiredToken', 'InvalidSecurityToken', 'FileAlreadyExists', 'RequestTimeout']
      const httpStatus = typeof status === 'number' && Number.isInteger(status) && status >= 400 && status <= 599 ? status : 502
      return Response.json({ code: knownCodes.includes(code ?? '') ? code : undefined }, { status: httpStatus })
    } finally {
      active--
      void reader.cancel().catch(() => {})
    }
  }

  return { capture, upload, clear: () => pending.clear() }
}
