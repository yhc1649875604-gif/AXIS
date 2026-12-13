import { jwtDecode } from 'jwt-decode'
import type { JwtPayload } from 'jwt-decode'
import type { TokenResponse } from './types'

const TOKEN_KEY = 'xuyan.access-token'
let accessToken: string | null = null
let expiresAt: number | null = null
let sessionVersion = 0
let expiryTimer: ReturnType<typeof setTimeout> | undefined

export function getAuthSessionVersion() { return sessionVersion }

function removeStoredToken() {
  try { sessionStorage.removeItem(TOKEN_KEY) } catch { /* 存储被禁用时退回内存模式。 */ }
}

function resetToken() {
  sessionVersion++
  accessToken = null
  expiresAt = null
  clearTimeout(expiryTimer)
  expiryTimer = undefined
}

export function clearAuthSession() {
  resetToken()
  if (window.axis) void window.axis.session.set(null).catch(() => {})
  else removeStoredToken()
}

export function expireAuthSession() {
  clearAuthSession()
  document.dispatchEvent(new Event('xuyan:unauthorized'))
}

function scheduleExpiry() {
  clearTimeout(expiryTimer)
  expiryTimer = undefined
  if (expiresAt === null) return
  const expiration = expiresAt
  const remaining = expiration - Date.now()
  if (remaining <= 0) { expireAuthSession(); return }
  expiryTimer = setTimeout(() => {
    if (expiresAt !== null && Date.now() >= expiresAt) expireAuthSession()
    else scheduleExpiry()
  }, Math.min(remaining, 2_147_483_647))
}

// 解码仅用于前端到期处理；身份以 /api/users/me 的服务端校验结果为准。
function readExpiration(token: string): number | null {
  if (!/^[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+$/.test(token)) throw new Error('登录令牌格式不正确。')
  let claims: JwtPayload
  try { claims = jwtDecode<JwtPayload>(token) } catch { throw new Error('无法读取登录令牌。') }
  if (!claims || typeof claims !== 'object') throw new Error('登录令牌内容无效。')
  if (claims.exp === undefined) return null
  if (typeof claims.exp !== 'number') throw new Error('登录令牌过期时间无效。')
  const expiration = claims.exp * 1000
  if (!Number.isFinite(expiration) || expiration <= Date.now()) throw new Error('登录令牌已过期，请重新登录。')
  return expiration
}

function activateToken(token: string, expiration: number | null) {
  resetToken()
  accessToken = token
  expiresAt = expiration
  scheduleExpiry()
}

export async function establishAuthSession(response: TokenResponse) {
  if (!response || response.token_type !== 'bearer' || typeof response.access_token !== 'string') throw new Error('登录接口未返回有效的 Bearer Token。')
  const token = response.access_token
  const expiration = readExpiration(token)
  if (window.axis) await window.axis.session.set(token)
  else {
    try { sessionStorage.setItem(TOKEN_KEY, token) } catch { /* 存储禁用时保留内存会话。 */ }
  }
  activateToken(token, expiration)
}

export async function restoreAuthSession(): Promise<boolean> {
  const version = sessionVersion
  try {
    const stored = window.axis ? await window.axis.session.restore() : sessionStorage.getItem(TOKEN_KEY)
    if (!stored || version !== sessionVersion) return false
    activateToken(stored, readExpiration(stored))
    return true
  } catch {
    if (version === sessionVersion) clearAuthSession()
    return false
  }
}

export function getAccessToken(): string | null {
  if (accessToken && expiresAt !== null && Date.now() >= expiresAt) expireAuthSession()
  return accessToken
}
