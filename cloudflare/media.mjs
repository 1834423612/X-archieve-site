// Only the private archive backend can issue links. Neither listing nor writes
// are reachable through this Worker. A signature is valid for GET and HEAD.
const objectPath = /^\/objects\/[a-f0-9]{2}\/[a-f0-9]{64}\/[a-f0-9]{32}$/;
const encoder = new TextEncoder();
const error = (status, extra = {}) =>
  new Response(null, {
    status,
    headers: { "Cache-Control": "private, no-store", ...extra },
  });

async function permitted(url, env) {
  if (url.origin !== env.ORIGIN || !objectPath.test(url.pathname)) return false;
  const fields = /^\?expires=([0-9]{10})&sig=([0-9a-f]{64})$/.exec(url.search);
  if (!fields) return false;
  const [, expires, signature] = fields;
  const now = Math.floor(Date.now() / 1000);
  if (Number(expires) <= now || Number(expires) > now + 930) return false;
  const key = await crypto.subtle.importKey(
    "raw",
    encoder.encode(env.SIGNING_SECRET),
    { name: "HMAC", hash: "SHA-256" },
    false,
    ["verify"],
  );
  const bytes = Uint8Array.from(signature.match(/../g), (hex) =>
    parseInt(hex, 16),
  );
  return crypto.subtle.verify(
    "HMAC",
    key,
    bytes,
    encoder.encode(url.origin + url.pathname + "\n" + expires),
  );
}

// Each upload has its own immutable key. Only lookup cache entries after
// authentication. Internal cache keys are never valid public request paths.
const cachePolicy = "public, max-age=2592000";
const lookup = async (cache, key) => cache?.match(key).catch(() => undefined);

function requestedBytes(range, size) {
  const match = /^bytes=(\d*)-(\d*)$/.exec(range);
  if (!match || (!match[1] && !match[2])) return;
  const begin = match[1]
    ? Number(match[1])
    : Math.max(0, size - Number(match[2]));
  const end =
    match[1] && match[2] ? Math.min(size - 1, Number(match[2])) : size - 1;
  if (begin > end || !Number.isSafeInteger(begin) || !Number.isSafeInteger(end))
    return;
  return { begin, end, length: end - begin + 1 };
}

function deliver(response, head, part, size, result) {
  const headers = new Headers(response.headers);
  headers.delete("X-Archive-Size");
  headers.set("Cache-Control", "private, no-store");
  headers.set("Content-Length", String(part?.length ?? size));
  headers.set("X-Archive-Cache", result);
  if (part)
    headers.set(
      "Content-Range",
      "bytes " + part.begin + "-" + part.end + "/" + size,
    );
  if (head) response.body?.cancel().catch(() => {});
  return new Response(head ? null : response.body, {
    status: part ? 206 : 200,
    headers,
  });
}

// Keep both consumers backpressured for large movies. A slow client or a
// failed cache write must not accumulate a whole video on the Worker heap.
function share(body, length, ctx) {
  if (length <= 16 * 1024 * 1024 || typeof FixedLengthStream === "undefined")
    return body.tee();
  const pipes = [new FixedLengthStream(length), new FixedLengthStream(length)];
  const writers = pipes.map((s) => s.writable.getWriter());
  const reader = body.getReader();
  ctx.waitUntil(
    (async () => {
      try {
        while (writers.length) {
          const { value, done } = await reader.read();
          if (done) break;
          const results = await Promise.allSettled(
            writers.map((w) => w.write(value)),
          );
          for (let i = writers.length - 1; i >= 0; i--)
            if (results[i].status === "rejected") writers.splice(i, 1);
        }
        if (!writers.length) await reader.cancel();
        await Promise.allSettled(writers.map((w) => w.close()));
      } catch (e) {
        await Promise.allSettled(writers.map((w) => w.abort(e)));
      }
    })(),
  );
  return pipes.map((s) => s.readable);
}

export default {
  async fetch(request, env, ctx) {
    if (!["GET", "HEAD"].includes(request.method))
      return error(405, { Allow: "GET, HEAD" });
    const url = new URL(request.url);
    if (!(await permitted(url, env))) return error(403);
    const key = url.pathname.slice(1);
    const range = request.headers.get("Range");
    const head = request.method === "HEAD";
    const cache = ctx?.waitUntil && globalThis.caches?.default;
    const cacheKey = new Request(url.origin + "/__archive/v1" + url.pathname);
    const metaKey = new Request(cacheKey.url + "/metadata");
    const full = await lookup(cache, cacheKey);
    if (full && !range)
      return deliver(
        full,
        head,
        null,
        Number(full.headers.get("X-Archive-Size")),
        "HIT",
      );
    let part,
      object,
      size,
      storeKey = cacheKey;
    if (head || (range && range !== "bytes=0-") || full) {
      const meta = full || (await lookup(cache, metaKey));
      if (meta) {
        size = Number(meta.headers.get("X-Archive-Size"));
        meta.body?.cancel().catch(() => {});
      } else {
        object = await env.ARCHIVE.head(key);
        if (!object) return error(404);
        size = object.size;
      }
      if (range) {
        part = requestedBytes(range, size);
        if (!part) return error(416, { "Content-Range": "bytes */" + size });
      }
      if (head && meta)
        return deliver(
          new Response(null, { headers: meta.headers }),
          true,
          part,
          size,
          "HIT",
        );
      if (full && part) {
        const hit = await lookup(
          cache,
          new Request(cacheKey, {
            headers: { Range: "bytes=" + part.begin + "-" + part.end },
          }),
        );
        if (
          hit?.status === 206 &&
          hit.headers.get("Content-Range") ===
            "bytes " + part.begin + "-" + part.end + "/" + size
        )
          return deliver(hit, false, part, size, "HIT");
        hit?.body?.cancel().catch(() => {});
      }
      if (part && part.length !== size && !head) {
        storeKey = new Request(
          cacheKey.url + "/slice/" + part.begin + "-" + part.end,
        );
        const hit = await lookup(cache, storeKey);
        if (hit) return deliver(hit, false, part, size, "HIT");
      }
    }
    if (!head) {
      object = await env.ARCHIVE.get(
        key,
        storeKey !== cacheKey
          ? { range: { offset: part.begin, length: part.length } }
          : {},
      );
      if (!object) return error(404);
      size = object.size;
      if (range && !part) part = requestedBytes(range, size);
    }
    const mime = object.httpMetadata?.contentType || "";
    const headers = new Headers({
      "Accept-Ranges": "bytes",
      ETag: object.httpEtag,
      "X-Archive-Size": String(size),
      "Content-Type": /^(image\/(png|jpeg|webp|gif|avif)|video\/mp4)$/.test(
        mime,
      )
        ? mime
        : "application/octet-stream",
      "Cache-Control": cachePolicy,
      "X-Content-Type-Options": "nosniff",
      "Referrer-Policy": "no-referrer",
      "X-Robots-Tag": "noindex, nofollow",
      "Content-Security-Policy": "default-src 'none'; sandbox",
    });
    const result = cache ? "MISS" : "BYPASS";
    if (cache && (head || storeKey !== cacheKey)) {
      ctx.waitUntil(
        cache.put(metaKey, new Response(null, { headers })).catch(() => {}),
      );
    }
    const length = part?.length ?? size;
    headers.set("Content-Length", String(length));
    let body = head ? null : object.body;
    if (cache && body && length <= 512 * 1024 * 1024) {
      const [client, copy] = share(new Response(body).body, length, ctx);
      const entry = new Response(copy, { headers });
      ctx.waitUntil(
        cache.put(storeKey, entry).catch(() => {
          entry.body?.cancel().catch(() => {});
        }),
      );
      body = client;
    }
    return deliver(new Response(body, { headers }), head, part, size, result);
  },
};
