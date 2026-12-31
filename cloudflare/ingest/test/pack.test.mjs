import { after, before, test } from 'node:test'
import assert from 'node:assert/strict'
import { createHash } from 'node:crypto'
import { crc32 } from 'node:zlib'
import { runtime } from './runtime.mjs'

const token = 'test-private-'.repeat(3)
const bucket = 'archive'
const data = Buffer.from('offline synthetic entry')
const sha = createHash('sha256').update(data).digest('hex')
const key = 'offline-packages/57bc79ad-22cc-4912-9867-110c52921021/' + '0'.repeat(32) + '.zip'
const obj = 'objects/' + sha.slice(0, 2) + '/' + sha + '/' + 'e'.repeat(32)
const entry = [obj, 'jpg', data.length, 0, data.length + 122, null]
let mf, store, uploadId
before(async () => {
  mf = await runtime(bucket, token, () => {
    throw Error('no network')
  })
  store = await mf.getR2Bucket('MEDIA')
  await store.put(obj, data)
  uploadId = (await store.createMultipartUpload(key)).uploadId
})
after(async () => {
  await mf?.dispose()
})
async function request(fields, bearer = token) {
  const resp = await mf.dispatchFetch('https://worker.invalid/v1/pack', {
    method: 'POST',
    headers: { authorization: 'Bearer ' + bearer, 'content-type': 'application/json' },
    body: JSON.stringify({
      bucket,
      key,
      uploadId,
      part: 1,
      step: 1,
      crc: 0,
      from: null,
      carry: null,
      stage: true,
      entries: [entry],
      meta: null,
      ...fields,
    }),
  })
  const result = await resp.json()
  return { status: resp.status, ...result }
}

test('validates every field before IO and isolates generations', async () => {
  assert.equal((await request({}, 'x'.repeat(33))).status, 401)
  assert.equal((await request({ bucket: 'other' })).status, 409)
  for (const opts of [
    { key: obj },
    { key: key + '../' },
    { key: key.replace('.zip', '.html') },
    { url: 'https://example.org/' },
    { entries: Array(25).fill(entry) },
    { entries: [] },
    { part: 0 },
    { part: 2049, step: 2049 },
    { crc: -1 },
    { step: 0 },
    { entries: [[key, ...entry.slice(1)]] },
    { entries: [['__xmedia_tmp/' + 'a'.repeat(32), ...entry.slice(1)]] },
    { entries: [[obj, '../', ...entry.slice(2)]] },
    { entries: [[obj, 'png', 1, 0, 124, null]] },
    { entries: [[obj, 'png', 6000000, 0, 6000000, null]] },
    { entries: [entry.slice(0, 4)] },
    { from: { key: obj, size: 1 } },
    { meta: [123, 'broken'] },
    { stage: false },
    { carry: 'invalid' },
  ]) {
    assert.equal((await request(opts)).status, 400, JSON.stringify(opts).slice(0, 100))
  }
  assert.equal((await store.list({ prefix: 'offline-packages/' })).objects.length, 0)
})
test('a private staged slice carries the correct ZIP header, CRC and descriptor', async () => {
  const result = await request({})
  assert.equal(result.status, 200, JSON.stringify(result))
  assert.equal(result.bytes, entry[4])
  assert.deepEqual(result.completed, [crc32(data)])
  const item = await store.get(key + '.piece-1')
  const stored = Buffer.from(await item.arrayBuffer())
  assert.equal(item.etag, result.etag)
  assert.equal(stored.readUInt32LE(0), 0x04034b50)
  assert.equal(stored.subarray(30, 106).toString(), 'objects/' + sha + '.jpg')
  assert.equal(stored.readUInt32LE(106 + data.length), 0x08074b50)
  assert.equal(stored.readUInt32LE(110 + data.length), crc32(data))
})
test('replaced, corrupt and missing R2 objects fail closed', async () => {
  const stale = [...entry]
  stale[5] = '0'.repeat(32)
  assert.equal((await request({ entries: [stale] })).status, 409)
  await store.put(obj, Buffer.alloc(data.length))
  assert.equal((await request({})).status, 409)
  await store.delete(obj)
  assert.equal((await request({})).status, 409)
})
