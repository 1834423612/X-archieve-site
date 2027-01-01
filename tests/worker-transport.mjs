// Offline experiment only. No app import, credentials, Wrangler or real origin.
import assert from 'node:assert/strict'
import { createRequire } from 'node:module'
import { test } from 'node:test'

const require = createRequire(new URL('../cloudflare/ingest/package.json', import.meta.url))
const { Miniflare, convertV4MiniflareOptions } = require('miniflare')
const origin = 'https://transport.invalid'
const worker = String.raw`
import { DurableObject } from 'cloudflare:workers'

// Synthetic substitute for the existing pool.read() RPC, not an X client.
export class LocalReader extends DurableObject {
  calls = 0
  tickets = new Map()
  async read(path, ticket) {
    const calls = ++this.calls
    const profile = path.match(/^\/2\/profile\/id:([1-9][0-9]{0,18})(\/statuses(?:\?with_replies=true)?)?$/)
    if (profile) {
      const account = profile[1]
      if (!profile[2]) return { status: 200, calls, account }
      // Synthetic handles model issuer-local state only. No live credentials,
      // raw upstream cursors or real account identities enter this fixture.
      const checkpoint = this.tickets.get(ticket)
      if (ticket && !checkpoint) return { status: 409, calls }
      if (ticket && checkpoint.path !== path) return { status: 403, calls }
      const page = 1 + (checkpoint?.page ?? 0)
      if (ticket) this.tickets.delete(ticket)
      const next = 'lab.' + calls
      this.tickets.set(next, {path, page})
      return {status: 200, calls, account, page, ticket: next}
    }
    const n = Number(path.split('/').pop())
    if (n === 100) await new Promise(resolve => setTimeout(resolve, 100))
    return { status: [403, 429].includes(n) ? n : 200, calls }
  }
}

export default {
  async fetch(request, env) {
    if (request.headers.get('Authorization') !== 'Bearer synthetic') return new Response(null, {status:401})
    if (request.headers.get('Upgrade') !== 'websocket') return new Response(null, {status:426})
    const [client, ws] = Object.values(new WebSocketPair())
    const reader = env.READS.getByName('lab')
    const used = new Set()
    let pending = 0
    ws.accept()
    ws.addEventListener('message', async event => {
      let frame
      try {
        if (typeof event.data !== 'string' || event.data.length > 8192) throw new Error()
        frame = JSON.parse(event.data)
      } catch {
        ws.close(1008, 'invalid')
        return
      }
      const {id, path, ticket} = frame ?? {}
      const send = data => {
        if (ws.readyState === 1) ws.send(JSON.stringify({ id, ...data }))
      }
      if (!Number.isSafeInteger(id) || id < 1 || typeof path !== 'string' || path.length > 96 ||
          Object.keys(frame).some(k => !['id','path','ticket'].includes(k))) return send({status:400})
      const listing = /^\/2\/profile\/id:[1-9][0-9]{0,18}\/statuses(?:\?with_replies=true)?$/.test(path)
      if (!listing && !/^\/2\/(status\/|profile\/id:)[1-9][0-9]{0,18}$/.test(path)) return send({status:400})
      if (ticket !== undefined && (!listing || typeof ticket !== 'string' || !/^lab\.[1-9][0-9]{0,8}$/.test(ticket))) {
        return send({status:400})
      }
      if (used.has(id)) return send({status:409})
      if (used.size >= 16) return send({status:429})
      if (pending >= 2) return send({status:503})
      used.add(id)
      pending++
      try {
        const result = await reader.read(path, ticket)
        if (path === '/2/status/999') return ws.close(1011, 'simulated reply loss')
        send(result)
      } catch {
        ws.close(1011, 'RPC failed')
      } finally {
        pending--
      }
    })
    return new Response(null, { status:101, webSocket:client })
  }
}
`

async function lab(t) {
  const mf = new Miniflare(convertV4MiniflareOptions({
    compatibilityDate: '2026-12-28',
    modules: true,
    script: worker,
    durableObjects: { READS: 'LocalReader' },
    outboundService() { throw new Error('Network forbidden') },
  }))
  t.after(() => mf.dispose())
  const upgrade = (key = 'synthetic') => mf.dispatchFetch(origin + '/test', {
    headers: { Upgrade: 'websocket', Authorization: 'Bearer ' + key },
  })
  assert.equal((await upgrade('wrong')).status, 401)
  const open = async () => {
    const response = await upgrade()
    assert.equal(response.status, 101)
    const ws = response.webSocket
    ws.accept()
    const waiting = new Map()
    let closed = false
    ws.addEventListener('message', event => {
      const result = JSON.parse(event.data)
      const resolve = waiting.get(result.id)
      waiting.delete(result.id)
      resolve?.(result)
    })
    ws.addEventListener('close', () => {
      closed = true
      for (const resolve of waiting.values()) resolve({ status: 'unknown' })
      waiting.clear()
    })
    t.after(() => { if (!closed) ws.close(1000, 'done') })
    return (id, path = '/2/status/1', ticket) => new Promise(resolve => {
      if (closed) return resolve({status: 'unknown'})
      if (waiting.has(id)) return resolve({id, status: 409})
      waiting.set(id, resolve)
      ws.send(JSON.stringify({ id, path, ticket }))
    })
  }

  return open
}

test('one outer upgrade can carry 16 guarded reads, one object RPC per logical read', {timeout: 15000}, async (t) => {
  const open = await lab(t)
  const read = await open()
  for (let i = 1; i <= 16; i++) {
    const response = await read(i)
    assert.deepEqual(response, { id: i, status: 200, calls: i })
  }
  assert.equal((await read(17)).status, 429)
  const next = await open()
  assert.equal((await next(1, 'https://example.invalid')).status, 400)
  assert.equal((await next(2, '/private')).status, 400)
  assert.equal((await next(3, '/2/status/' + '9'.repeat(5000))).status, 400)
  assert.deepEqual(await next(4, '/2/status/403'), { id: 4, status: 403, calls: 17 })
  assert.equal((await next(4)).status, 409)
  assert.deepEqual(await next(5, '/2/status/429'), { id: 5, status: 429, calls: 18 })
  const results = await Promise.all([next(6, '/2/status/100'), next(7, '/2/status/100'), next(8)])
  assert.deepEqual(results.map(r => r.status), [200, 200, 503])
  assert.equal((await next(9, '/2/status/999')).status, 'unknown')
  // Resume with new work. Never replay the ambiguous frame on reconnect.
  const resumed = await open()
  assert.deepEqual(await resumed(1), { id: 1, status: 200, calls: 22 })
})

test('two public account walks share an upgrade and keep their own checkpoints', {timeout: 15000}, async t => {
  const open = await lab(t)
  const read = await open()
  const profiles = ['/2/profile/id:7', '/2/profile/id:8']
  const routes = profiles.map((profile, i) => profile + '/statuses' + (i ? '?with_replies=true' : ''))
  const identities = await Promise.all(profiles.map((path, i) => read(i + 1, path)))
  assert.deepEqual(identities.map(r => r.account), ['7', '8'])
  let tickets = []
  for (let page = 1; page <= 7; page++) {
    const result = await Promise.all(routes.map((path, i) => read(2 * page + 1 + i, path, tickets[i])))
    assert.deepEqual(result.map(r => [r.status, r.account, r.page]), [[200, '7', page], [200, '8', page]])
    tickets = result.map(r => r.ticket)
    assert.equal(new Set(tickets).size, 2)
  }
  assert.equal((await read(17, routes[0], tickets[0])).status, 429)
  const resume = await open()
  assert.equal((await resume(1, routes[0], tickets[1])).status, 403)
  assert.equal((await resume(2, routes[0] + '?with_replies=true', tickets[0])).status, 403)
  assert.equal((await resume(3, profiles[0], tickets[0])).status, 400)
  assert.equal((await resume(4, routes[0], 'arbitrary')).status, 400)
  const last = await resume(5, routes[0], tickets[0])
  assert.deepEqual([last.status, last.account, last.page, last.calls], [200, '7', 8, 19])
  assert.equal((await resume(6, routes[0], tickets[0])).status, 409)
  const other = await resume(7, routes[1], tickets[1])
  assert.deepEqual([other.status, other.account, other.page, other.calls], [200, '8', 8, 21])
})
