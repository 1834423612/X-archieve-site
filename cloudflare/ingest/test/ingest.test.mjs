import { after, before, test } from 'node:test'
import assert from 'node:assert/strict'
import { createHash } from 'node:crypto'
import { crc32 } from 'node:zlib'
import { runtime } from './runtime.mjs'

const token = 'local-test-'.repeat(4)
const bucket = 'test-private'
const image = Buffer.from(
  'iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mNk+A8AAQUBAScY42YAAAAASUVORK5CYII=',
  'base64',
)
const hash = (bytes) => createHash('sha256').update(bytes).digest('hex')
// One-pixel JPEG. Profile images can have many KiB of ASCII spaces after EOI.
const jpeg = Buffer.from(
  '/9j/2wBDAAYEBQYFBAYGBQYHBwYIChAKCgkJChQODwwQFxQYGBcUFhYaHSUfGhsjHBYWICwgIyYnKSopGR8tMC0oMCUoKSj/2wBDAQcHBwoIChMKChMoGhYaKCgoKCgoKCgoKCgoKCgoKCgoKCgoKCgoKCgoKCgoKCgoKCgoKCgoKCgoKCgoKCgoKCj/wAARCAABAAEDASIAAhEBAxEB/8QAFQABAQAAAAAAAAAAAAAAAAAAAAj/xAAUEAEAAAAAAAAAAAAAAAAAAAAA/8QAFAEBAAAAAAAAAAAAAAAAAAAAAP/EABQRAQAAAAAAAAAAAAAAAAAAAAD/2gAMAwEAAhEDEQA/AKpAB//Z',
  'base64',
)
const spaces = Buffer.alloc(12198, 0x20)
const paddedPng = Buffer.concat([image, Buffer.alloc(27741, 0x20)])
const end = image.subarray(-12)
const pngBodies = {
  'padded.png': paddedPng,
  'short.png': Buffer.concat([image.subarray(0, -1), spaces]),
  'junk.png': Buffer.concat([image, Buffer.from('<html>'), spaces]),
  'null.png': Buffer.concat([image, Buffer.of(0)]),
  'bad-crc.png': Buffer.concat([image.subarray(0, -1), Buffer.of(0)]),
  'nonempty.png': Buffer.concat([image.subarray(0, -12), number(1), end.subarray(4)]),
  'duplicate.png': Buffer.concat([image, end]),
  'empty.png': Buffer.concat([image.subarray(0, 33), end]),
  // Extend the IDAT length over the real end. A simple suffix check is unsafe.
  'inside.png': Buffer.concat([
    image.subarray(0, 33),
    number(image.readUInt32BE(33) + 12),
    image.subarray(37),
  ]),
}
const jpegChunks = {
  'padded.jpg': [jpeg.subarray(0, -1), jpeg.subarray(-1), spaces, spaces],
  'short.jpg': [jpeg.subarray(0, -1), spaces],
  'gap.jpg': [jpeg.subarray(0, -1), spaces, jpeg.subarray(-1)],
  'junk.jpg': [jpeg, Buffer.from('<html>'), spaces],
}
const png = {
  url: 'https://pbs.twimg.com/profile_images/1/avatar.png',
  kind: 'image',
  limit: 1024,
}
function number(n) {
  const b = Buffer.alloc(4)
  b.writeUInt32BE(n)
  return b
}
function box(name, ...parts) {
  const data = Buffer.concat(parts)
  return Buffer.concat([number(8 + data.length), Buffer.from(name), data])
}
const tkhd = box('tkhd', Buffer.alloc(76), number(640 << 16), number(360 << 16))
const mdia = box(
  'mdia',
  box('hdlr', Buffer.alloc(8), Buffer.from('vide')),
  box('minf', box('stbl', box('stsd', number(0), number(1), box('avc1', Buffer.alloc(78))))),
)
const moov = box('moov', box('mvhd', Buffer.alloc(12), number(1000), number(2300)), box('trak', tkhd, mdia))
const movie = Buffer.concat([
  box('ftyp', Buffer.from('isom0000')),
  box('mdat', Buffer.alloc(9 * 1024 * 1024)),
  moov,
])
const mp4 = {
  url: 'https://video.twimg.com/ext_tw_video/123/vid/test.mp4?tag=12',
  kind: 'video',
  limit: movie.length,
}
let mf, r2
const requests = []
async function upstream(req) {
  requests.push(req)
  const name = new URL(req.url).pathname.split('/').at(-1)
  if (Object.hasOwn(pngBodies, name))
    return new Response(pngBodies[name], { headers: { 'Content-Type': 'image/png' } })
  if (Object.hasOwn(jpegChunks, name))
    return new Response(
      new ReadableStream({
        start(controller) {
          for (const chunk of jpegChunks[name]) controller.enqueue(Uint8Array.from(chunk))
          controller.close()
        },
      }),
      { headers: { 'Content-Type': 'image/jpeg' } },
    )
  if (name === 'redirect') return Response.redirect('https://example.org/private')
  if (name === 'busy')
    return new Response(null, {
      status: 429,
      headers: { 'Retry-After': '31' },
    })
  if (name === 'html') return new Response('<html>blocked</html>')
  if (name === 'fake')
    return new Response(Buffer.alloc(512), {
      headers: { 'Content-Type': 'image/png' },
    })
  if (name === 'truncated')
    return new Response(image.subarray(0, -12), {
      headers: { 'Content-Type': 'image/png' },
    })
  if (name === 'empty.mp4')
    return new Response(
      Buffer.concat([box('ftyp', Buffer.from('isom0000')), moov, number(0), Buffer.from('mdat')]),
      {
        headers: { 'Content-Type': 'video/mp4' },
      },
    )
  if (name === 'partial') return new Response(image, { status: 206 })
  if (name.endsWith('.mp4')) {
    const bytes = name === 'broken.mp4' ? movie.subarray(0, -3) : movie
    return new Response(
      new ReadableStream({
        start(controller) {
          for (let i = 0; i < bytes.length; i += 65123) controller.enqueue(bytes.subarray(i, i + 65123))
          controller.close()
        },
      }),
      { headers: { 'Content-Type': 'video/mp4' } },
    )
  }
  return new Response(image, { headers: { 'Content-Type': 'image/png' } })
}
before(async () => {
  mf = await runtime(bucket, token, upstream)
  r2 = await mf.getR2Bucket('MEDIA')
})
after(async () => mf?.dispose())
async function call(path, body, expected = 200, secret = token) {
  const res = await mf.dispatchFetch('https://archive.invalid/v1/' + path, {
    method: body ? 'POST' : 'GET',
    headers: {
      authorization: 'Bearer ' + secret,
      'content-type': 'application/json',
      cookie: 'no=forward',
    },
    body: body && JSON.stringify({ bucket, ...body }),
  })
  const result = await res.text()
  assert.equal(res.status, expected, result.slice(0, 220))
  assert.equal(res.headers.get('cache-control'), 'no-store')
  return JSON.parse(result)
}
function publication({ stage, sha256, bytes, mime }, n = 'a') {
  return {
    stage,
    sha256,
    bytes,
    mime,
    key: 'objects/' + sha256.slice(0, 2) + '/' + sha256 + '/' + n.repeat(32),
  }
}
test('authenticate, enforce bucket, host, format and body allowlists before fetching', async () => {
  await call('health', null, 401, 'bad')
  assert.deepEqual(await call('health'), {
    bucket,
    version: '1.0',
    maxBytes: 1024 * 1024 * 1024,
  })
  await call('stage', { ...png, bucket: 'other' }, 409)
  await call('stage', { ...png, headers: {} }, 400)
  for (const url of [
    'http://pbs.twimg.com/x',
    'https://pbs.twimg.com@localhost/x',
    'https://video.twimg.com/a.m3u8',
    'https://pbs.twimg.com/a#b',
    'https://pbs.twimg.com.evil/x',
  ])
    await call('stage', { ...png, url }, 400)
  assert.equal(requests.length, 0)
})
test('v1 deployment with only a token digest rejects missing or incorrect credentials', async () => {
  const instance = await runtime(bucket, '', upstream, {
    API_TOKEN_SHA256: hash(token),
  })
  try {
    for (const [authorization, status] of [
      ['', 401],
      ['Bearer ' + hash(token), 401],
      ['Basic ' + token, 401],
      ['Bearer ' + token, 200],
    ]) {
      const res = await instance.dispatchFetch('https://archive.invalid/v1/health', {
        headers: { authorization },
      })
      assert.equal(res.status, status)
      await res.text()
    }
  } finally {
    await instance.dispose()
  }
})
test('deployment probe creates and removes only a temporary object', async () => {
  await call('probe', { bucket: 'other' }, 409)
  const probe = await call('probe', {})
  assert.match(probe.stage, /^[0-9a-f]{32}$/)
  const object = await r2.head('__xmedia_tmp/' + probe.stage)
  assert.equal(object.etag, probe.etag)
  assert.equal(object.size, 32)
  await call('discard', { stage: probe.stage })
  assert.equal((await r2.list()).objects.length, 0)
})
test('stage, publish, verify a retry after a lost response and never delete a final key', async () => {
  const meta = await call('stage', png)
  assert.deepEqual([meta.sha256, meta.bytes, meta.width, meta.height], [hash(image), image.length, 1, 1])
  assert.equal(requests.at(-1).headers.get('authorization'), null)
  assert.equal(requests.at(-1).headers.get('cookie'), null)
  const args = publication(meta)
  await call('publish', { ...args, key: 'objects/other' }, 400)
  const saved = await call('publish', args)
  assert.equal(saved.key, args.key)
  assert.equal((await call('publish', args)).etag, saved.etag)
  await call('discard', { stage: args.key }, 400)
  assert.equal(hash(Buffer.from(await (await r2.get(args.key)).arrayBuffer())), meta.sha256)
  assert.equal((await r2.list({ prefix: '__xmedia_tmp/' })).objects.length, 0)
})
test('one authenticated upgrade handles multiple images with the same publication checks', async () => {
  const upgrade = (key) =>
    mf.dispatchFetch('https://archive.invalid/v1/channel', {
      headers: { Upgrade: 'websocket', Authorization: 'Bearer ' + key },
    })
  assert.equal((await upgrade('invalid')).status, 401)
  const res = await upgrade(token)
  assert.equal(res.status, 101)
  const ws = res.webSocket
  ws.accept()
  let id = 0
  function send(action, data, expected = 200) {
    return new Promise((resolve, reject) => {
      const tag = ++id
      ws.addEventListener(
        'message',
        ({ data }) => {
          try {
            const { id, status, body } = JSON.parse(data)
            assert.equal(id, tag)
            assert.equal(status, expected)
            resolve(body)
          } catch (error) {
            reject(error)
          }
        },
        { once: true },
      )
      ws.send(JSON.stringify({ id: tag, action, body: { bucket, ...data } }))
    })
  }
  try {
    await send('stage', { ...png, bucket: 'another' }, 409)
    await send('stage', mp4, 400)
    await send('probe', {}, 400)
    const args = publication(await send('stage', png), 'e')
    await send('publish', { ...args, key: 'objects/other' }, 400)
    const saved = await send('publish', args)
    assert.equal(saved.sha256, hash(image))
    assert.equal(saved.etag, (await r2.head(args.key)).etag)
    const duplicate = await send('stage', png)
    await send('discard', { stage: duplicate.stage })
    assert.equal((await r2.list({ prefix: '__xmedia_tmp/' })).objects.length, 0)
  } finally {
    ws.close()
  }
})
test('padded PNG avatar keeps its original bytes and SHA-256 through publication', async () => {
  const request = { ...png, url: png.url.replace('avatar.png', 'padded.png'), limit: paddedPng.length }
  const meta = await call('stage', request)
  assert.deepEqual(
    [meta.width, meta.height, meta.mime, meta.bytes, meta.sha256],
    [1, 1, 'image/png', paddedPng.length, hash(paddedPng)],
  )
  const published = await call('publish', publication(meta))
  const object = await r2.get(published.key)
  assert.equal(object.httpMetadata.contentType, 'image/png')
  assert.deepEqual(Buffer.from(await object.arrayBuffer()), paddedPng)
  const over = await call('stage', { ...request, limit: paddedPng.length - 1 }, 422)
  assert.equal(over.error.code, 'TOO_LARGE')
  assert.equal((await r2.list({ prefix: '__xmedia_tmp/' })).objects.length, 0)
})
test('PNG requires a complete IEND at a chunk boundary and only ASCII spaces afterwards', async () => {
  for (const name of ['short', 'junk', 'null', 'bad-crc', 'nonempty', 'duplicate', 'empty', 'inside']) {
    const request = { ...png, url: png.url.replace('avatar.png', name + '.png'), limit: 65536 }
    const fault = await call('stage', request, 422)
    assert.equal(fault.error.code, 'INVALID_MEDIA', name)
  }
  assert.equal((await r2.list({ prefix: '__xmedia_tmp/' })).objects.length, 0)
})
test('PNG end split at an R2 multipart boundary preserves all padding and aborts on junk', async () => {
  // Include a valid ancillary text chunk so IEND starts 6 bytes before the part ends.
  const partSize = 5 * 1024 * 1024
  const text = Buffer.alloc(partSize - 6 - (image.length - 12) - 12, 0x61)
  text.write('note\0')
  const payload = Buffer.concat([Buffer.from('tEXt'), text])
  const data = Buffer.concat([
    image.subarray(0, -12),
    number(text.length),
    payload,
    number(crc32(payload)),
    end,
    spaces,
  ])
  const request = { ...png, url: png.url.replace('avatar.png', 'multipart.png'), limit: data.length }
  pngBodies['multipart.png'] = data
  try {
    const meta = await call('stage', request)
    assert.equal(meta.sha256, hash(data))
    const published = await call('publish', publication(meta))
    assert.deepEqual(Buffer.from(await (await r2.get(published.key)).arrayBuffer()), data)
    data[data.length - 3] = 0x21
    const fault = await call('stage', request, 422)
    assert.equal(fault.error.code, 'INVALID_MEDIA')
    assert.equal((await r2.list({ prefix: '__xmedia_tmp/' })).objects.length, 0)
  } finally {
    delete pngBodies['multipart.png']
  }
})
test('padded CDN avatar keeps exact bytes, digest and MIME through publication', async () => {
  const bytes = Buffer.concat(jpegChunks['padded.jpg'])
  const request = {
    ...png,
    url: 'https://pbs.twimg.com/profile_images/1/padded.jpg',
    limit: bytes.length,
  }
  const meta = await call('stage', request)
  assert.deepEqual(
    [meta.width, meta.height, meta.mime, meta.bytes, meta.sha256],
    [1, 1, 'image/jpeg', bytes.length, hash(bytes)],
  )
  const published = await call('publish', publication(meta))
  const object = await r2.get(published.key)
  assert.equal(object.httpMetadata.contentType, 'image/jpeg')
  assert.deepEqual(Buffer.from(await object.arrayBuffer()), bytes)
  for (const name of ['short.jpg', 'gap.jpg', 'junk.jpg']) {
    const fault = await call('stage', { ...request, url: request.url.replace('padded.jpg', name) }, 422)
    assert.equal(fault.error.code, 'INVALID_MEDIA')
  }
  assert.equal((await r2.list({ prefix: '__xmedia_tmp/' })).objects.length, 0)
})
test('preserve pre-existing objects and reject mismatched digests', async () => {
  const meta = await call('stage', png)
  const args = publication(meta, 'b')
  await r2.put(args.key, 'preserve')
  await call('publish', args, 409)
  assert.equal(await (await r2.get(args.key)).text(), 'preserve')
  const bad = publication({ ...meta, sha256: 'a'.repeat(64) })
  await call('publish', bad, 409)
  assert.equal(await r2.head(bad.key), null)
  await call('discard', { stage: args.stage })
})
test('replay checks the actual stored bytes even with matching metadata', async () => {
  const meta = await call('stage', png)
  const args = publication(meta, 'd')
  await r2.put(args.key, Buffer.alloc(image.length), {
    httpMetadata: { contentType: meta.mime },
    customMetadata: { sha256: meta.sha256, xmedia: '1' },
  })
  const failure = await call('publish', args, 409)
  assert.equal(failure.error.code, 'HASH_MISMATCH')
  await call('discard', { stage: args.stage })
})
test('stream MP4 across multipart boundaries, including moov at EOF', async () => {
  const meta = await call('stage', mp4)
  assert.deepEqual(
    [meta.sha256, meta.width, meta.height, meta.codec, meta.duration],
    [hash(movie), 640, 360, 'h264', 2.3],
  )
  await call('publish', publication(meta))
  await call('stage', { ...mp4, limit: mp4.limit - 1 }, 422)
  await call('stage', { ...mp4, url: 'https://video.twimg.com/broken.mp4' }, 422)
  await call('stage', { ...mp4, url: 'https://video.twimg.com/empty.mp4' }, 422)
  assert.equal((await r2.list({ prefix: '__xmedia_tmp/' })).objects.length, 0)
})
test('reject CDN errors, redirects, wrong types, fake signatures, partial and oversized data', async () => {
  for (const name of ['redirect', 'partial', 'fake', 'truncated', 'html', 'busy']) {
    const fault = await call('stage', { ...png, url: 'https://pbs.twimg.com/' + name }, 422)
    if (name === 'busy') assert.equal(fault.error.retryAfter, 31)
    assert.ok(!JSON.stringify(fault).includes('twimg'))
  }
  await call('stage', { ...png, limit: 1 }, 422)
  assert.equal((await r2.list({ prefix: '__xmedia_tmp/' })).objects.length, 0)
})
