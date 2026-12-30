import { imageSize } from 'image-size'
import { Fault } from './common.mjs'

const invalid = () => {
  throw new Fault('INVALID_MEDIA', 422)
}
function dimensions(width, height, video = false) {
  const max = video ? 8192 : 65535
  if (
    !Number.isSafeInteger(width) ||
    !Number.isSafeInteger(height) ||
    width <= 0 ||
    height <= 0 ||
    width > max ||
    height > max ||
    width * height > (video ? 34000000 : 100000000)
  )
    invalid()
  return { width, height }
}

const tag = (bytes, at) => String.fromCharCode(...bytes.subarray(at, at + 4))
const view = (bytes) => new DataView(bytes.buffer, bytes.byteOffset, bytes.byteLength)
const u32 = (bytes, at) => view(bytes).getUint32(at)
const u64 = (bytes, at) => Number(view(bytes).getBigUint64(at))

// X sometimes pads JPEG avatars with ASCII spaces beyond the EOI marker.
// Track the last non-padding byte and its *immediate* predecessor, even
// across chunks. Keep all bytes for length checks, hashing and R2 storage.
export class JpegEnd {
  previous = -1
  complete = false
  push(chunk) {
    if (!chunk.length) return
    let i = chunk.length - 1
    while (i >= 0 && chunk[i] === 0x20) i--
    if (i >= 0) this.complete = chunk[i] === 0xd9 && (i ? chunk[i - 1] : this.previous) === 0xff
    this.previous = chunk[chunk.length - 1]
  }
  finish() {
    if (!this.complete) invalid()
  }
}

// Each PNG chunk is length + type + payload + CRC. Keep just the first
// 12 bytes to recognize an empty IEND, then skip the remaining payload-size
// bytes. Never search inside compressed data for a possible end marker.
export class PngEnd {
  prefix = new Uint8Array(12)
  filled = 0
  skip = 8 // signature, checked by picture()
  header = false
  data = false
  complete = false

  push(bytes) {
    let pos = 0
    while (pos < bytes.length) {
      if (this.complete) {
        // X can append several KiB of spaces, including across upload parts.
        for (; pos < bytes.length; pos++) if (bytes[pos] !== 0x20) invalid()
        return
      }
      if (this.skip) {
        const n = Math.min(this.skip, bytes.length - pos)
        this.skip -= n
        pos += n
        continue
      }
      const n = Math.min(this.prefix.length - this.filled, bytes.length - pos)
      this.prefix.set(bytes.subarray(pos, pos + n), this.filled)
      this.filled += n
      pos += n
      if (this.filled < this.prefix.length) return

      this.filled = 0
      const type = tag(this.prefix, 4)
      const size = u32(this.prefix, 0)
      if (!this.header) {
        if (type !== 'IHDR' || size !== 13) invalid()
        this.header = true
      } else if (type === 'IHDR') invalid()
      if (type === 'IDAT' && size) this.data = true
      if (type === 'IEND') {
        if (!this.data || size !== 0 || u32(this.prefix, 8) !== 0xae426082) invalid()
        this.complete = true
      }
      this.skip = size
    }
  }
  finish() {
    if (!this.complete) invalid()
  }
}

// A valid header alone does not prove that the last CDN chunk arrived.
export function checkEnd(mime, lastByte, length, riffLength) {
  if (mime === 'image/gif' && lastByte !== 59) invalid()
  if (mime === 'image/webp' && length !== riffLength) invalid()
}

export function picture(bytes, mime) {
  const valid = {
    'image/jpeg': bytes[0] === 255 && bytes[1] === 216 && bytes[2] === 255,
    'image/png': tag(bytes, 0) === '\x89PNG' && tag(bytes, 4) === '\r\n\x1a\n',
    'image/gif': tag(bytes, 0) === 'GIF8',
    'image/webp': tag(bytes, 0) === 'RIFF' && tag(bytes, 8) === 'WEBP',
    'image/avif': tag(bytes, 4) === 'ftyp' && ['avif', 'avis'].includes(tag(bytes, 8)),
  }
  if (!Object.hasOwn(valid, mime) || !valid[mime]) invalid()
  try {
    const { width, height } = imageSize(bytes)
    return dimensions(width, height)
  } catch {
    invalid()
  }
}

// Retain only the MP4 index. Video bytes flow straight through to the multipart writer.
// Box headers may cross arbitrary CDN chunk and upload-part boundaries.
export class Movie {
  header = new Uint8Array(16)
  filled = 0
  remaining = 0
  index = null
  data = false
  boxes = 0
  push(bytes) {
    let pos = 0
    while (pos < bytes.length) {
      if (this.remaining) {
        const n = Math.min(bytes.length - pos, this.remaining)
        if (this.type === 'mdat') this.data = true
        if (this.type === 'moov')
          this.index.set(bytes.subarray(pos, pos + n), this.index.length - this.remaining)
        this.remaining -= n
        pos += n
        continue
      }
      this.header[this.filled++] = bytes[pos++]
      if (this.filled !== 8 && this.filled !== 16) continue
      let size = u32(this.header, 0)
      if (size === 1 && this.filled === 8) continue
      if (size === 1) size = u64(this.header, 8)
      this.type = tag(this.header, 4)
      // A size of zero extends to EOF and is legal for the last mdat.
      if (size === 0 && this.type === 'mdat') size = Infinity
      if (++this.boxes > 65536 || size < this.filled || (this.boxes === 1 && this.type !== 'ftyp')) invalid()
      this.remaining = size - this.filled
      this.filled = 0
      if (this.type === 'moov') {
        if (this.index || this.remaining > 8 * 1024 * 1024) invalid()
        this.index = new Uint8Array(this.remaining)
      }
    }
  }
  finish() {
    if (this.filled || (this.remaining && this.remaining !== Infinity) || !this.data || !this.index) invalid()
    try {
      return tracks(this.index)
    } catch {
      invalid()
    }
  }
}

function children(bytes, name) {
  const found = []
  for (let i = 0; i < bytes.length; ) {
    let size = u32(bytes, i)
    const start = i + (size === 1 ? 16 : 8)
    if (size === 1) size = u64(bytes, i + 8)
    if (!size) size = bytes.length - i
    if (i + size < start || i + size > bytes.length) invalid()
    if (tag(bytes, i + 4) === name) {
      if (found.length >= 16) invalid()
      found.push(bytes.subarray(start, i + size))
    }
    i += size
  }
  return found
}
const first = (bytes, name) => children(bytes, name)[0]
function tracks(index) {
  const mvhd = first(index, 'mvhd')
  const duration = (mvhd[0] === 1 ? u64(mvhd, 24) : u32(mvhd, 16)) / u32(mvhd, mvhd[0] === 1 ? 20 : 12)
  if (!Number.isFinite(duration) || duration <= 0) invalid()
  let video,
    audio = 0
  for (const track of children(index, 'trak')) {
    const mdia = first(track, 'mdia')
    const role = tag(first(mdia, 'hdlr'), 8)
    if (role === 'soun' && ++audio > 1) invalid()
    if (role !== 'vide') continue
    if (video) invalid()
    const tkhd = first(track, 'tkhd')
    const stsd = first(first(first(mdia, 'minf'), 'stbl'), 'stsd')
    const codec = new Map([
      ['avc1', 'h264'],
      ['avc3', 'h264'],
      ['hvc1', 'hevc'],
      ['hev1', 'hevc'],
      ['av01', 'av1'],
      ['vp09', 'vp9'],
      ['mp4v', 'mpeg4'],
    ]).get(tag(stsd, 12))
    if (!codec || tkhd.length < 84 || u32(stsd, 4) < 1) invalid()
    video = {
      ...dimensions(u32(tkhd, tkhd.length - 8) >>> 16, u32(tkhd, tkhd.length - 4) >>> 16, true),
      duration,
      codec,
    }
  }
  return video || invalid()
}
