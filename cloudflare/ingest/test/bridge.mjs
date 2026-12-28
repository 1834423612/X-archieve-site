// Line-delimited transport for tests/test_edge_bridge.py. Neither the CDN nor R2 uses the network.
import { createInterface } from 'node:readline'
import { runtime } from './runtime.mjs'

const input = createInterface({ input: process.stdin })
let mf, bucket
try {
  for await (const line of input) {
    const msg = JSON.parse(line)
    if (msg.movie) {
      const bytes = Buffer.from(msg.movie, 'base64')
      mf = await runtime(
        msg.bucket,
        msg.token,
        () => new Response(bytes, { headers: { 'Content-Type': 'video/mp4' } }),
      )
      bucket = await mf.getR2Bucket('MEDIA')
      console.log('{}')
    } else if (msg.head) {
      const obj = await bucket.head(msg.head)
      console.log(
        JSON.stringify({
          ETag: obj.httpEtag,
          ContentLength: obj.size,
          ContentType: obj.httpMetadata.contentType,
          Metadata: obj.customMetadata,
        }),
      )
    } else if (msg.list) {
      console.log(JSON.stringify((await bucket.list()).objects.map((obj) => obj.key)))
    } else {
      const res = await mf.dispatchFetch('https://worker.invalid' + msg.path, msg.init)
      console.log(JSON.stringify({ status: res.status, body: await res.text() }))
    }
  }
} finally {
  await mf?.dispose()
}
