import { readFile } from 'node:fs/promises'
import { build } from 'esbuild'
import { Miniflare, convertV4MiniflareOptions } from 'miniflare'

export async function runtime(bucket, token, upstream, config = {}) {
  const cfg = JSON.parse(await readFile('wrangler.jsonc', 'utf8'))
  const { outputFiles } = await build({
    entryPoints: ['src/index.mjs'],
    bundle: true,
    format: 'esm',
    platform: 'neutral',
    external: ['node:crypto', 'node:buffer', 'node:zlib'],
    write: false,
  })
  return new Miniflare(
    convertV4MiniflareOptions({
      compatibilityDate: cfg.compatibility_date,
      compatibilityFlags: cfg.compatibility_flags,
      modules: true,
      script: outputFiles[0].text,
      bindings: { ...cfg.vars, BUCKET_NAME: bucket, API_TOKEN: token, ...config },
      r2Buckets: ['MEDIA'],
      outboundService: upstream,
    }),
  )
}
