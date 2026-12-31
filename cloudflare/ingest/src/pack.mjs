// Authenticated, bounded ZIP STORE assembler. The site keeps the central
// directory. Each call writes one 5 MiB part or a private short-lived prefix
// when many small files hit the subrequest cap before filling a part.
import { Buffer } from 'node:buffer'
import { crc32 } from 'node:zlib'
import { Fault } from './common.mjs'

const PART = 5 * 1024 * 1024
const TARGET = /^offline-packages\/[a-f0-9]{8}-(?:[a-f0-9]{4}-){3}[a-f0-9]{12}\/[a-f0-9]{32}\.zip$/
const OBJECT = /^objects\/([a-f0-9]{2})\/([a-f0-9]{64})\/[a-f0-9]{32}$/
const EXT = /^(?:jpg|png|webp|gif|avif|mp4|webm|mov|bin)$/
const integer = (n, min, max) => Number.isSafeInteger(n) && n >= min && n <= max
const etag = (value) => typeof value === 'string' && /^[a-f0-9]{32}(?:-[0-9]{1,5})?$/.test(value)
function check(valid) {
  if (!valid) throw new Fault('INVALID_PACK')
}

function scratch(ref) {
  if (ref === null) return 0
  check(Array.isArray(ref) && ref.length === 2 && integer(ref[0], 1, PART - 1) && etag(ref[1]))
  return ref[0]
}

function plan({ key, uploadId, part, step, crc, carry, entries, from, meta, stage }, maxBytes) {
  check(typeof key === 'string' && TARGET.test(key))
  check(typeof uploadId === 'string' && /^[!-~]{1,2048}$/.test(uploadId))
  check(integer(part, 1, 2048) && integer(step, part, 4000) && typeof stage === 'boolean')
  check(integer(crc, 0, 0xffffffff) && (carry === null || etag(carry)))
  check(Array.isArray(entries) && entries.length <= 24)
  check(meta ? from && entries.length === 0 && !stage : entries.length > 0)
  check(!from || step > 1)
  let bytes = scratch(from) + scratch(meta)
  const spans = entries.map((entry, i) => {
    check(Array.isArray(entry) && entry.length === 6)
    const [source, ext, size, start, end, expected] = entry
    const match = typeof source === 'string' && OBJECT.exec(source)
    check(match && match[1] === match[2].slice(0, 2) && typeof ext === 'string' && EXT.test(ext))
    check(integer(size, 1, Math.min(maxBytes, 1024 ** 3)) && (expected === null || etag(expected)))
    const name = 'objects/' + match[2] + '.' + ext
    const header = 30 + name.length
    const total = header + size + 16
    check(integer(start, 0, total - 1) && integer(end, start + 1, total))
    check((i === 0 || start === 0) && (i === entries.length - 1 || end === total))
    // Splits inside a payload must be pinned to the exact first R2 version.
    if (start > header && start < header + size) check(carry && !from)
    bytes += end - start
    return { source, sha: match[2], name, header, size, start, end, expected, total }
  })
  check(bytes > 0 && bytes <= PART && (stage ? bytes < PART : bytes === PART || !!meta))
  return { spans, bytes }
}

function mismatch() {
  throw new Fault('PACK_SOURCE_CHANGED', 409)
}

async function fetchSlice(bucket, key, bytes, match, offset, length) {
  const file = await bucket.get(key, {
    range: { offset, length },
    ...(match ? { onlyIf: { etagMatches: match } } : {}),
  })
  if (!file?.body) mismatch()
  if (file.size !== bytes || !etag(file.etag) || (match && file.etag !== match)) {
    await file.body.cancel()
    mismatch()
  }
  const data = new Uint8Array(await file.arrayBuffer())
  if (data.byteLength !== length) mismatch()
  return { file, data }
}

async function verifySource(bucket, span, file, data) {
  const { sha, size, source, expected } = span
  const checksum = file.checksums?.sha256
  if (checksum && Buffer.from(checksum).toString('hex') !== sha) mismatch()
  if (file.customMetadata?.sha256 && file.customMetadata.sha256 !== sha) mismatch()
  // R2's content checksum or the verified replica's ETag seals the bytes.
  // Legacy replicas without either require a single full, native hash.
  if (checksum || expected) return
  let digest
  if (data.byteLength === size) {
    digest = await crypto.subtle.digest('SHA-256', data)
  } else {
    const full = await bucket.get(source, { onlyIf: { etagMatches: file.etag } })
    if (!full?.body) mismatch()
    const hash = new crypto.DigestStream('SHA-256')
    await full.body.pipeTo(hash)
    digest = await hash.digest
  }
  if (Buffer.from(digest).toString('hex') !== sha) mismatch()
}

// A span intersects up to three fields. It may consist solely of the
// continuation of a split header or data descriptor.
function localHeader({ name, header }) {
  const b = Buffer.alloc(header)
  b.writeUInt32LE(0x04034b50, 0)
  b.writeUInt16LE(20, 4)
  b.writeUInt16LE(8, 6) // bit 3: sizes and CRC follow the payload
  b.writeUInt16LE(33, 12) // 1980-01-01
  b.writeUInt16LE(name.length, 26)
  b.write(name, 30, 'ascii')
  return b
}
function descriptor(crc, size) {
  const b = Buffer.alloc(16)
  b.writeUInt32LE(0x08074b50, 0)
  b.writeUInt32LE(crc, 4)
  b.writeUInt32LE(size, 8)
  b.writeUInt32LE(size, 12)
  return b
}

export async function pack(body, bucket, maxBytes) {
  const { spans, bytes } = plan(body, maxBytes)
  const { key, step, part, uploadId, stage, from, meta } = body
  const out = new Uint8Array(bytes)
  const completed = []
  let cursor = 0,
    crc = body.crc,
    carry = body.carry
  function append(data) {
    out.set(data, cursor)
    cursor += data.length
  }
  async function prefix(suffix, [length, expected]) {
    const { data } = await fetchSlice(bucket, key + suffix, length, expected, 0, length)
    append(data)
  }
  if (from) await prefix('.piece-' + (step - 1), from)
  for (const item of spans) {
    const { header, size, start, end, expected, source, total } = item
    if (!start) {
      crc = 0
      carry = null
    }
    if (start < header) append(localHeader(item).subarray(start, Math.min(end, header)))
    const lo = Math.max(0, start - header),
      hi = Math.min(size, end - header)
    if (hi > lo) {
      const { file, data } = await fetchSlice(bucket, source, size, carry || expected, lo, hi - lo)
      if (expected && expected !== file.etag) mismatch()
      if (!lo) await verifySource(bucket, item, file, data)
      carry = file.etag
      crc = crc32(data, crc)
      append(data)
    }
    if (end > header + size) {
      append(descriptor(crc, size).subarray(Math.max(0, start - header - size), end - header - size))
    }
    if (end === total) {
      completed.push(crc)
      carry = null
      crc = 0
    }
  }
  if (meta) await prefix('.meta', meta)
  check(cursor === bytes)
  const result = stage
    ? await bucket.put(key + '.piece-' + step, out, {
        onlyIf: new Headers({ 'If-None-Match': '*' }),
        httpMetadata: { contentType: 'application/octet-stream', cacheControl: 'private, no-store' },
      })
    : await bucket.resumeMultipartUpload(key, uploadId).uploadPart(part, out)
  if (!result) throw new Fault('PACK_CONFLICT', 409)
  return { part, step, bytes, completed, crc, carry, etag: result.etag }
}
