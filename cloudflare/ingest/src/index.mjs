import { createHash } from 'node:crypto'
import { pack } from './pack.mjs'
import { authenticate, download, Fault, readJson, source } from './common.mjs'
import { JpegEnd, Movie, PngEnd, checkEnd, picture } from './metadata.mjs'

const MiB = 1024 * 1024
const types = new Set(['image/jpeg', 'image/png', 'image/webp', 'image/gif', 'image/avif', 'video/mp4'])
const tempKey = (stage) => '__xmedia_tmp/' + stage
const json = (body, status = 200) =>
  Response.json(body, {
    status,
    headers: { 'cache-control': 'no-store', 'x-content-type-options': 'nosniff' },
  })
function maxSize(env) {
  const n = Number(env.MAX_MIB)
  if (!Number.isSafeInteger(n) || n < 1 || n > 4096) throw new Fault('BAD_LIMIT', 503)
  return n * MiB
}

async function stage(body, env) {
  const url = source(body.url, body.kind)
  if (!Number.isSafeInteger(body.limit) || body.limit < 1) throw new Fault('INVALID_LIMIT')
  const max = Math.min(maxSize(env), body.limit)
  const result = await download(url)
  const reader = result.body.getReader()
  const stage = crypto.randomUUID().replaceAll('-', '')
  const key = tempKey(stage)
  let upload,
    done = false
  try {
    const mime = (result.headers.get('content-type') || '').split(';')[0].trim().toLowerCase()
    if (!types.has(mime) || (body.kind === 'image') !== (mime !== 'video/mp4'))
      throw new Fault('BAD_MIME', 422)
    const encoding = result.headers.get('content-encoding')
    if (encoding && encoding.toLowerCase() !== 'identity') throw new Fault('BAD_ENCODING', 422)
    const raw = result.headers.get('content-length')
    const declared = raw === null ? null : Number(raw)
    if (raw !== null && (!/^\d+$/.test(raw) || !Number.isSafeInteger(declared) || !declared))
      throw new Fault('INVALID_SIZE', 422)
    if (declared > max) throw new Fault('TOO_LARGE', 422)
    const movie = mime === 'video/mp4' ? new Movie() : null
    const imageEnd = mime === 'image/jpeg' ? new JpegEnd() : mime === 'image/png' ? new PngEnd() : null
    let lastByte, riffLength
    const hash = createHash('sha256')
    // Leave room for concurrent requests in the same isolate. Most images
    // without Content-Length fit the small buffer. Grow only on demand.
    const capacity = Math.min(5 * MiB, declared ?? max, max)
    let block = new Uint8Array(declared === null ? Math.min(256 * 1024, capacity) : capacity)
    const parts = []
    let bytes = 0,
      used = 0,
      metadata
    function inspectPicture() {
      const dimensions = picture(block.subarray(0, used), mime)
      if (mime === 'image/webp') riffLength = new DataView(block.buffer).getUint32(4, true) + 8
      return dimensions
    }
    function inspectBlock() {
      const part = block.subarray(0, used)
      hash.update(part)
      movie?.push(part)
      imageEnd?.push(part)
      if (mime === 'image/gif' && used) lastByte = part[used - 1]
    }
    async function flush() {
      if (!movie) metadata ??= inspectPicture()
      upload ??= await env.MEDIA.createMultipartUpload(key, { httpMetadata: { contentType: mime } })
      parts.push(await upload.uploadPart(parts.length + 1, block.subarray(0, used)))
      used = 0
    }
    for (;;) {
      const chunk = await reader.read()
      if (chunk.done) {
        done = true
        break
      }
      const part = chunk.value
      bytes += part.length
      if (bytes > max) throw new Fault('TOO_LARGE', 422)
      if (declared !== null && bytes > declared) throw new Fault('INCOMPLETE', 422, true)
      for (let i = 0; i < part.length; ) {
        if (used === block.length) {
          if (used < capacity) {
            const next = new Uint8Array(Math.min(capacity, used * 4))
            next.set(block)
            block = next
          } else {
            inspectBlock()
            await flush()
          }
        }
        const n = Math.min(part.length - i, block.length - used)
        block.set(part.subarray(i, i + n), used)
        used += n
        i += n
      }
    }
    if (!bytes || (declared !== null && bytes !== declared)) throw new Fault('INCOMPLETE', 422, true)
    inspectBlock()
    metadata ??= movie ? movie.finish() : inspectPicture()
    if (imageEnd) imageEnd.finish()
    else if (!movie) checkEnd(mime, lastByte, bytes, riffLength)
    const sha256 = hash.digest('hex')
    if (upload) {
      if (used) await flush()
      await upload.complete(parts)
      upload = null
    } else {
      await env.MEDIA.put(key, block.subarray(0, used), { sha256, httpMetadata: { contentType: mime } })
    }
    return { stage, sha256, bytes, mime, ...metadata }
  } finally {
    if (!done) await reader.cancel().catch(() => {})
    reader.releaseLock()
    if (upload) await upload.abort().catch(() => console.warn({ event: 'multipart_cleanup_pending' }))
  }
}

async function publish({ key, stage, bytes, mime, sha256 }, env) {
  if (
    typeof sha256 !== 'string' ||
    !/^[0-9a-f]{64}$/.test(sha256) ||
    typeof key !== 'string' ||
    !/^objects\/[0-9a-f]{2}\/[0-9a-f]{64}\/[0-9a-f]{32}$/.test(key) ||
    !key.startsWith('objects/' + sha256.slice(0, 2) + '/' + sha256 + '/') ||
    !Number.isSafeInteger(bytes) ||
    bytes < 1 ||
    bytes > maxSize(env) ||
    !types.has(mime)
  )
    throw new Fault('INVALID_OBJECT')
  const bucket = env.MEDIA
  const temp = tempKey(stage)
  if (!(await bucket.head(key))) {
    const staged = await bucket.get(temp)
    if (!staged) throw new Fault('STAGE_MISSING', 409, true)
    try {
      if (
        staged.size !== bytes ||
        staged.httpMetadata.contentType !== mime ||
        (staged.checksums?.sha256 && hex(staged.checksums.sha256) !== sha256)
      )
        throw new Fault('STAGE_MISMATCH', 409)
      // The R2 checksum constraint is also enforced for multipart sources.
      await bucket.put(key, staged.body, {
        onlyIf: new Headers({ 'If-None-Match': '*' }),
        sha256,
        customMetadata: { sha256, xmedia: '1' },
        httpMetadata: { contentType: mime, cacheControl: 'private, no-store' },
      })
    } finally {
      if (!staged.body.locked) await staged.body.cancel().catch(() => {})
    }
  }
  // Preserve the archive's sha256_readback contract even for a replay or a lost PUT race.
  const stored = await bucket.get(key)
  if (!stored) throw new Fault('STORAGE_UNAVAILABLE', 503, true)
  if (
    stored.size !== bytes ||
    stored.httpMetadata?.contentType !== mime ||
    stored.customMetadata?.sha256 !== sha256 ||
    stored.customMetadata?.xmedia !== '1'
  ) {
    await stored.body.cancel()
    throw new Fault('PATH_CONFLICT', 409)
  }
  const hash = new crypto.DigestStream('SHA-256')
  await stored.body.pipeTo(hash)
  if (hex(await hash.digest) !== sha256) throw new Fault('HASH_MISMATCH', 409)
  await bucket.delete(temp).catch(() => console.warn({ event: 'stage_cleanup_pending' }))
  return { key, bytes, sha256, mime, etag: stored.etag }
}
const hex = (buffer) => Array.from(new Uint8Array(buffer), (n) => n.toString(16).padStart(2, '0')).join('')
const routes = {
  '/v1/probe': ['bucket'],
  '/v1/pack': [
    'bucket',
    'key',
    'uploadId',
    'part',
    'step',
    'crc',
    'carry',
    'stage',
    'from',
    'meta',
    'entries',
  ],
  '/v1/stage': ['bucket', 'url', 'kind', 'limit'],
  '/v1/publish': ['bucket', 'stage', 'key', 'bytes', 'mime', 'sha256'],
  '/v1/discard': ['bucket', 'stage'],
}
async function route(request, env) {
  authenticate(request, env)
  const { pathname, search } = new URL(request.url)
  if (search) throw new Fault('NO_QUERY')
  if (pathname === '/v1/health' && request.method === 'GET')
    return json({ version: '1.0', bucket: env.BUCKET_NAME, maxBytes: maxSize(env) })
  if (
    pathname === '/v1/channel' &&
    request.method === 'GET' &&
    request.headers.get('upgrade')?.toLowerCase() === 'websocket'
  )
    return channel(env)
  if (!Object.hasOwn(routes, pathname) || request.method !== 'POST') throw new Fault('NOT_FOUND', 404)
  return operation(pathname, await readJson(request), env)
}
async function operation(pathname, body, env) {
  if (Object.keys(body).some((k) => !routes[pathname].includes(k))) throw new Fault('INVALID_BODY')
  if (body.bucket !== env.BUCKET_NAME) throw new Fault('WRONG_BUCKET', 409)
  if (pathname === '/v1/pack') return json(await pack(body, env.MEDIA, maxSize(env)))
  if (pathname === '/v1/probe') {
    const maxBytes = maxSize(env)
    const stage = crypto.randomUUID().replaceAll('-', '')
    const saved = await env.MEDIA.put(tempKey(stage), crypto.getRandomValues(new Uint8Array(32)))
    return json({ stage, etag: saved.etag, maxBytes })
  }
  if (pathname === '/v1/stage') return json(await stage(body, env))
  if (typeof body.stage !== 'string' || !/^[a-f0-9]{32}$/.test(body.stage)) throw new Fault('INVALID_STAGE')
  if (pathname === '/v1/publish') return json(await publish(body, env))
  await env.MEDIA.delete(tempKey(body.stage))
  return json({ ok: true })
}
function failure(e) {
  if (e instanceof Fault) return json({ error: e.error }, e.status)
  console.error({ event: 'transfer_unavailable' })
  return json({ error: { code: 'UNAVAILABLE', retryable: true } }, 503)
}

// Keep only the control path open. One in-flight operation per authenticated
// lane, at most six stage/publish pairs. No image bytes travel on this socket.
function channel(env) {
  const [client, server] = Object.values(new WebSocketPair())
  server.accept()
  let busy = false,
    seq = 0
  let packing = null
  const deadline = Date.now() + 180000
  server.addEventListener('message', async ({ data }) => {
    if (
      busy ||
      Date.now() >= deadline ||
      seq >= 12 ||
      typeof data !== 'string' ||
      data.length > 16384 ||
      new TextEncoder().encode(data).length > 16384
    ) {
      server.close(1008, 'channel limit')
      return
    }
    let packet
    try {
      packet = JSON.parse(data)
    } catch {
      /* reject malformed frames below */
    }
    if (packet?.id !== seq + 1) {
      server.close(1008, 'invalid sequence')
      return
    }
    busy = true
    const { action, body } = packet
    let result
    try {
      if (
        !['stage', 'publish', 'discard', 'pack'].includes(action) ||
        !body ||
        typeof body !== 'object' ||
        Array.isArray(body) ||
        (action === 'stage' && body.kind !== 'image')
      )
        throw new Fault('INVALID_BODY')
      // A packing channel may only continue the same upload in order.
      // Never mix it with the image stage/publish path.
      if (action === 'pack') {
        if (
          seq >= 10 ||
          (seq > 0 &&
            (!packing ||
              packing.key !== body.key ||
              packing.uploadId !== body.uploadId ||
              body.step !== packing.step + 1))
        ) {
          throw new Fault('INVALID_PACK')
        }
        packing = { key: body.key, uploadId: body.uploadId, step: body.step }
      } else if (packing) throw new Fault('INVALID_PACK')
      result = await operation('/v1/' + action, body, env)
    } catch (e) {
      result = failure(e)
    }
    try {
      const body = await result.json()
      server.send(JSON.stringify({ id: ++seq, status: result.status, body }))
    } catch {
      server.close(1011, 'channel interrupted')
    } finally {
      busy = false
    }
  })
  return new Response(null, { status: 101, webSocket: client })
}

export default {
  async fetch(request, env) {
    try {
      return await route(request, env)
    } catch (e) {
      return failure(e)
    }
  },
}
