import { createHash, timingSafeEqual } from 'node:crypto'

export class Fault extends Error {
  constructor(code, status = 400, retryable = false, retryAfter = 0) {
    super(code)
    this.status = status
    this.error = { code, retryable, retryAfter }
  }
}

const encode = new TextEncoder()
const digest = (text) => createHash('sha256').update(text).digest()
export function authenticate(request, env) {
  if (
    typeof env.API_TOKEN !== 'string' ||
    env.API_TOKEN.length < 32 ||
    !env.MEDIA ||
    !env.BUCKET_NAME ||
    env.BUCKET_NAME === 'replace-with-private-bucket'
  ) {
    throw new Fault('NOT_CONFIGURED', 503)
  }
  if (
    !timingSafeEqual(digest(request.headers.get('authorization') || ''), digest('Bearer ' + env.API_TOKEN))
  ) {
    throw new Fault('UNAUTHORIZED', 401)
  }
}

export async function readJson(request) {
  if (
    !request.body ||
    request.headers.get('content-type')?.split(';')[0].trim().toLowerCase() !== 'application/json'
  )
    throw new Fault('JSON_REQUIRED', 415)
  let size = 0,
    text = ''
  const decoder = new TextDecoder('utf-8', { fatal: true })
  try {
    for await (const chunk of request.body) {
      size += chunk.length
      if (size > 16384) throw new Fault('BODY_TOO_LARGE', 413)
      text += decoder.decode(chunk, { stream: true })
    }
    const body = JSON.parse(text + decoder.decode())
    if (body && typeof body === 'object' && !Array.isArray(body)) return body
  } catch (e) {
    if (e instanceof Fault) throw e
  }
  throw new Fault('INVALID_JSON')
}

export function source(input, kind) {
  if (
    typeof input !== 'string' ||
    encode.encode(input).length > 4096 ||
    /[\\#\u0000-\u0020\u007f]/.test(input) ||
    !/^https:\/\/(?:video|pbs|abs)\.twimg\.com\//i.test(input)
  )
    throw new Fault('INVALID_SOURCE')
  const url = new URL(input)
  if (
    url.pathname === '/' ||
    !['image', 'video', 'animated_gif'].includes(kind) ||
    (kind === 'image'
      ? url.hostname === 'video.twimg.com'
      : url.hostname !== 'video.twimg.com' || !/\.mp4$/i.test(url.pathname))
  )
    throw new Fault('INVALID_FORMAT')
  return url
}

export async function download(url) {
  const r = await fetch(url.href, {
    redirect: 'manual',
    signal: AbortSignal.timeout(480000),
    headers: {
      'Accept-Encoding': 'identity',
      Accept: url.hostname === 'video.twimg.com' ? 'video/mp4' : 'image/*',
    },
  })
  if (r.status === 200 && r.body && !r.headers.has('content-range')) return r
  await r.body?.cancel().catch(() => {})
  const wait = r.headers.get('retry-after') || '0'
  const seconds = /^\d+$/.test(wait) ? Number(wait) : Math.ceil((Date.parse(wait) - Date.now()) / 1000)
  const delay = Number.isFinite(seconds) ? Math.min(86400, Math.max(0, seconds)) : 0
  throw new Fault(
    'UPSTREAM_' + r.status,
    422,
    [200, 206, 408, 425, 429].includes(r.status) || r.status >= 500,
    delay,
  )
}
