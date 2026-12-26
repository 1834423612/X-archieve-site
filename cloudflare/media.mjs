// Only the private archive backend can issue links. Neither listing nor writes
// are reachable through this Worker. A signature is valid for GET and HEAD.
const objectPath = /^\/objects\/[a-f0-9]{2}\/[a-f0-9]{64}\/[a-f0-9]{32}$/;
const encoder = new TextEncoder();
const error = (status, extra = {}) => new Response(null, {
  status, headers: { "Cache-Control": "private, no-store", ...extra },
});

async function permitted(url, env) {
  if (url.origin !== env.ORIGIN || !objectPath.test(url.pathname)) return false;
  const fields = /^\?expires=([0-9]{10})&sig=([0-9a-f]{64})$/.exec(url.search);
  if (!fields) return false;
  const [, expires, signature] = fields;
  const now = Math.floor(Date.now() / 1000);
  if (Number(expires) <= now || Number(expires) > now + 930) return false;
  const key = await crypto.subtle.importKey(
    "raw", encoder.encode(env.SIGNING_SECRET), { name: "HMAC", hash: "SHA-256" }, false, ["verify"],
  );
  const bytes = Uint8Array.from(signature.match(/../g), (hex) => parseInt(hex, 16));
  return crypto.subtle.verify("HMAC", key, bytes, encoder.encode(url.origin + url.pathname + "\n" + expires));
}

export default {
  async fetch(request, env) {
    if (!["GET", "HEAD"].includes(request.method)) return error(405, { Allow: "GET, HEAD" });
    const url = new URL(request.url);
    if (!(await permitted(url, env))) return error(403);
    const key = url.pathname.slice(1);
    const range = request.headers.get("Range");
    const head = request.method === "HEAD";
    let object, begin = 0, length;
    if (head || range) {
      object = await env.ARCHIVE.head(key);
      if (!object) return error(404);
      if (range) {
        const match = /^bytes=(\d*)-(\d*)$/.exec(range);
        const invalid = () => error(416, { "Content-Range": "bytes */" + object.size });
        if (!match || (!match[1] && !match[2])) return invalid();
        begin = match[1] ? Number(match[1]) : Math.max(0, object.size - Number(match[2]));
        const end = match[1] && match[2] ? Math.min(object.size - 1, Number(match[2])) : object.size - 1;
        if (begin > end || !Number.isSafeInteger(begin) || !Number.isSafeInteger(end)) return invalid();
        length = end - begin + 1;
      }
    }
    if (!head) object = await env.ARCHIVE.get(key, range ? { range: { offset: begin, length } } : {});
    if (!object) return error(404);
    const mime = object.httpMetadata?.contentType || "";
    const headers = new Headers({
      "Accept-Ranges": "bytes", "ETag": object.httpEtag,
      "Content-Length": String(length ?? object.size),
      "Content-Type": /^(image\/(png|jpeg|webp|gif|avif)|video\/mp4)$/.test(mime) ? mime : "application/octet-stream",
      "Cache-Control": "private, no-store", "X-Content-Type-Options": "nosniff",
      "Referrer-Policy": "no-referrer", "X-Robots-Tag": "noindex, nofollow",
      "Content-Security-Policy": "default-src 'none'; sandbox",
    });
    if (range) headers.set("Content-Range", "bytes " + begin + "-" + (begin + length - 1) + "/" + object.size);
    return new Response(head ? null : object.body, { status: range ? 206 : 200, headers });
  },
};
