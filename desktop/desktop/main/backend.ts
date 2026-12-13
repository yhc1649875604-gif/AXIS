import { loadEnvFile } from 'node:process'
import { join, resolve } from 'node:path'
import { readFileSync } from 'node:fs'
import { app } from 'electron'

declare const __AXIS_RELEASE_ORIGIN__: string

const apiPath = /^\/(?:api\/(?:auth\/(?:login|register)|users\/me|subagents(?:\/|$)|models|assets(?:\/|$)|extensions\/(?:skills|mcp|python-tools)(?:\/|$)|rag\/capabilities)|conversations(?:\/|$)|knowledge-bases(?:\/|$))/
const requestHeaders = ['accept', 'authorization', 'content-type', 'if-match', 'last-event-id']
const responseHeaders = ['content-type', 'content-disposition', 'etag', 'retry-after']

export function backendOrigin() {
  if (!app.isPackaged) {
    try { loadEnvFile(resolve('.env')) } catch (error) {
      if ((error as NodeJS.ErrnoException).code !== 'ENOENT') throw error
    }
  }
  let configured: string | undefined
  try {
    const document = JSON.parse(readFileSync(join(app.getPath('userData'), 'connection.json'), 'utf8'))
    if (!document || typeof document.backendUrl !== 'string') throw new Error('connection.json 缺少 backendUrl。')
    configured = document.backendUrl
  } catch (error) {
    if ((error as NodeJS.ErrnoException).code !== 'ENOENT') throw error
  }
  const packagedOrigin = app.isPackaged && __AXIS_RELEASE_ORIGIN__
  const url = new URL(process.env.AXIS_BACKEND_URL || configured || process.env.BACKEND_URL || packagedOrigin || 'http://127.0.0.1:8000')
  const loopback = ['127.0.0.1', 'localhost', '[::1]'].includes(url.hostname)
  if ((url.protocol !== 'https:' && !(loopback && url.protocol === 'http:')) ||
      url.username || url.password || url.pathname !== '/' || url.search || url.hash) {
    throw new Error('AXIS_BACKEND_URL 必须是 HTTPS 源地址，或本地回环 HTTP 源地址。')
  }
  return url.origin
}

export function jsonError(status: number, message: string) {
  return Response.json({ detail: message }, { status, headers: { 'Cache-Control': 'no-store' } })
}

export async function forwardBackend(request: Request, url: URL, origin: string, windowSignal: AbortSignal, deviceProof?: string | null) {
  const path = url.pathname.slice('/backend'.length)
  if (!apiPath.test(path) || /%2f|%5c|\\/i.test(path) || !['GET', 'POST', 'PUT', 'PATCH', 'DELETE'].includes(request.method)) {
    return jsonError(404, '接口路径无效。')
  }
  const headers = new Headers()
  for (const name of requestHeaders) {
    const value = request.headers.get(name)
    if (value !== null) headers.set(name, value)
  }
  if (deviceProof) headers.set('X-AXIS-Device-Proof', deviceProof)
  const signal = AbortSignal.any([request.signal, windowSignal])
  try {
    const body = request.body ? await request.arrayBuffer() : undefined
    const upstream = await fetch(`${origin}${path}${url.search}`, { method: request.method, headers, body, redirect: 'error', signal })
    const outgoing = new Headers({ 'Cache-Control': 'no-store', 'X-Content-Type-Options': 'nosniff' })
    for (const name of responseHeaders) {
      const value = upstream.headers.get(name)
      if (value !== null) outgoing.set(name, value)
    }
    // HTML 等上游响应只能作为数据返回，禁止被浏览器作为活动文档解释。
    const mime = outgoing.get('content-type')?.split(';', 1)[0]?.trim().toLowerCase()
    if (mime === 'text/html' || mime === 'application/xhtml+xml' || mime === 'image/svg+xml') {
      outgoing.set('content-type', 'application/octet-stream')
    }
    // 直接返回上游流。SSE 事件、二进制下载和分页响应头都沿用原协议。
    return new Response(upstream.body, { status: upstream.status, headers: outgoing })
  } catch (cause) {
    const response = jsonError(502, '暂时无法连接后端服务，请确认服务已启动。')
    const code = cause instanceof Error ? (cause.cause as NodeJS.ErrnoException | undefined)?.code : undefined
    if (code && ['ECONNREFUSED','ENOTFOUND','EHOSTUNREACH','ENETUNREACH','UND_ERR_CONNECT_TIMEOUT'].includes(code)) {
      response.headers.set('X-AXIS-Backend', 'offline')
    }
    return response
  }
}
