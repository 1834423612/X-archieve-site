// Offline integration transport. Node and workerd share the same in-memory bucket.
import { createInterface } from 'node:readline'
import { runtime } from './runtime.mjs'

const input = createInterface({ input: process.stdin })
let mf, r2, mpu, channel
async function run({ op, key, token, bucket, bytes, n, parts, path, init }) {
  switch (op) {
    case 'init':
      mf = await runtime(bucket, token, () => {
        throw new Error('Unexpected CDN access')
      })
      r2 = await mf.getR2Bucket('MEDIA')
      return {}
    case 'put':
      return (await r2.put(key, Buffer.from(bytes, 'base64'))).httpEtag
    case 'head':
      return (await r2.head(key))?.size
    case 'get':
      return Buffer.from(await (await r2.get(key)).arrayBuffer()).toString('base64')
    case 'list':
      return (await r2.list({ prefix: 'offline-packages/' })).objects.map((obj) => obj.key)
    case 'delete':
      await r2.delete(key)
      return {}
    case 'start':
      mpu = await r2.createMultipartUpload(key)
      return mpu.uploadId
    case 'part':
      return (await mpu.uploadPart(n, Buffer.from(bytes, 'base64'))).etag
    case 'finish':
      await mpu.complete(parts)
      return {}
    case 'abort':
      await mpu.abort()
      return {}
    case 'open': {
      const response = await mf.dispatchFetch('https://worker.invalid/v1/channel', {
        headers: { Upgrade: 'websocket', Authorization: 'Bearer ' + token },
      })
      if (response.status !== 101) throw Error('Upgrade failed')
      channel = response.webSocket
      channel.accept()
      return {}
    }
    case 'channel': {
      return new Promise((resolve, reject) => {
        channel.addEventListener('message', (event) => resolve(event.data), { once: true })
        channel.addEventListener('close', () => reject(Error('Dropped control channel')), { once: true })
        channel.send(bytes)
      })
    }
    case 'close':
      channel.close(1000, 'done')
      return {}
    case 'worker': {
      const res = await mf.dispatchFetch('https://worker.invalid' + path, init)
      return { status: res.status, body: await res.text() }
    }
    default:
      throw new Error('Unexpected command')
  }
}
try {
  for await (const line of input) console.log(JSON.stringify(await run(JSON.parse(line))))
} finally {
  await mf?.dispose()
}
