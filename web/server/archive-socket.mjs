import { request as httpRequest } from "node:http";
import { isAbsolute } from "node:path";
import { Readable } from "node:stream";
import { pipeline } from "node:stream/promises";
import { tailnetHosts } from "./tailnet.mjs";

// Do not forward browser cookies, hop-by-hop headers or Next's internal headers.
const requestFields = [
  "accept", "authorization", "content-length", "content-type", "host",
  "idempotency-key", "if-modified-since", "if-none-match", "if-range",
  "origin", "range",
];
const responseFields = [
  "accept-ranges", "allow", "content-disposition", "content-encoding",
  "content-length", "content-range", "content-type", "etag", "last-modified",
  "location", "retry-after", "www-authenticate",
];

function allowed(headers, protocol) {
  const host = headers.get("host");
  const forwarded = headers.get("x-forwarded-host");
  const scheme = headers.get("x-forwarded-proto") || protocol.slice(0, -1);
  if (!host || (forwarded && forwarded !== host) || !/^https?$/.test(scheme))
    return false;
  const origin = scheme + "://" + host;
  const local = /^(?:localhost|127\.0\.0\.1|\[::1\])(?::\d{1,5})?$/i.test(host);
  const tailnet = tailnetHosts().some((name) => origin === "http://" + name + ":3000");
  if (!local && !tailnet && origin !== process.env.ARCHIVE_PUBLIC_ORIGIN?.replace(/\/$/, ""))
    return false;
  return !headers.has("origin") || headers.get("origin") === origin;
}

function unavailable(status) {
  return Response.json(
    { error: status === 403 ? "请求来源不受信任" : "归档服务暂时无法连接" },
    { status, headers: { "Cache-Control": "private, no-store" } },
  );
}

export async function forward(request, socketPath, signMedia = false) {
  if (!socketPath || !isAbsolute(socketPath)) return unavailable(503);
  const url = new URL(request.url);
  if (!allowed(request.headers, url.protocol) || !/^\/api(?:\/|$)/.test(url.pathname))
    return unavailable(403);
  if (signMedia && /^\/api\/media\/\d+$/.test(url.pathname))
    url.searchParams.set("signed", "1");

  const headers = {};
  for (const field of requestFields) {
    if (request.headers.has(field)) headers[field] = request.headers.get(field);
  }
  // Node does not select chunked framing automatically for DELETE uploads.
  if (request.body && !headers["content-length"])
    headers["transfer-encoding"] = "chunked";
  const { method, signal } = request;
  try {
    const incoming = await new Promise((resolve, reject) => {
      const upstream = httpRequest({
        socketPath, method, path: url.pathname + url.search,
        headers, signal, agent: false,
      }, resolve);
      upstream.on("error", reject);
      upstream.setTimeout(120_000, () => upstream.destroy(new Error("API timeout")));
      if (request.body) pipeline(Readable.fromWeb(request.body), upstream).catch(reject);
      else upstream.end();
    });
    const status = incoming.statusCode;
    const outgoing = new Headers({ "cache-control": "private, no-store" });
    for (const field of responseFields) {
      const value = incoming.headers[field];
      if (value !== undefined) outgoing.set(field, value);
    }
    if (method === "HEAD" || [204, 205, 304].includes(status)) {
      incoming.resume();
      return new Response(null, { status, headers: outgoing });
    }
    // Count bytes, not chunks, so a fast backend can't buffer an entire video
    // while the client is still playing. Cancellation closes the socket.
    const stream = Readable.toWeb(incoming, {
      strategy: new ByteLengthQueuingStrategy({ highWaterMark: 64 * 1024 }),
    });
    return new Response(stream, { status, headers: outgoing });
  } catch {
    return unavailable(502);
  }
}
