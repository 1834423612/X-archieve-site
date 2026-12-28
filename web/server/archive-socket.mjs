import { request as httpRequest } from "node:http";
import { isAbsolute } from "node:path";
import { Readable } from "node:stream";
import { pipeline } from "node:stream/promises";
import { tailnetHosts } from "./tailnet.mjs";

// Cookies never enter the generic header lists. The local admin session is
// filtered separately in both directions.
const requestFields = [
  "accept", "authorization", "content-length", "content-type", "host",
  "idempotency-key", "if-modified-since", "if-none-match", "if-range",
  "origin", "range", "x-archive-user",
];
const responseFields = [
  "accept-ranges", "allow", "content-disposition", "content-encoding",
  "content-length", "content-range", "content-security-policy", "content-type",
  "cross-origin-resource-policy", "etag", "last-modified", "location",
  "retry-after", "www-authenticate", "x-content-type-options",
];

const adminName = /^xarchive_fx_admin(?:\s*=|$)/;
const adminPair = /^xarchive_fx_admin=[A-Za-z0-9_-]{43}$/;
const siteName = /^xarchive_session(?:\s*=|$)/;
const sitePair = /^xarchive_session=[A-Za-z0-9_-]{43}$/;

function selectedCookie(header, name, format) {
  if (!header || header.includes(",")) return;
  const matches = header.split(";").map((part) => part.trim()).filter((pair) => name.test(pair));
  if (matches.length === 1 && format.test(matches[0])) return matches[0];
}

function sessionUpdate(cookies = [], action, site = false, secure = false) {
  if (action !== "login" && action !== "logout") return;
  // Node keeps Set-Cookie lines separate, including the comma in Expires.
  const matches = cookies.filter((line) => (site ? siteName : adminName).test(line));
  if (matches.length !== 1) return;
  const [pair, ...attributes] = matches[0].split(";").map((part) => part.trim());
  const empty = site ? "xarchive_session=" : "xarchive_fx_admin=";
  if (action === "login" ? !(site ? sitePair : adminPair).test(pair) : pair !== empty) return;

  const required = new Set([
    "HttpOnly", site ? "Path=/" : "Path=/api/private-fx", site ? "SameSite=Lax" : "SameSite=Strict",
    action === "login" ? (site ? "Max-Age=2592000" : "Max-Age=86400") : "Max-Age=0",
  ]);
  const optional = new Set(["Secure", "Expires"]);
  if (site && secure) {
    required.add("Secure");
    optional.delete("Secure");
  }
  for (const field of attributes) {
    if (required.delete(field)) continue;
    if (field === "Secure" && optional.delete("Secure")) continue;
    if (/^Expires=\w{3}, \d{2} \w{3} \d{4} \d{2}:\d{2}:\d{2} GMT$/.test(field)
        && optional.delete("Expires")) continue;
    return; // Reject a Domain, duplicate, or otherwise unexpected attribute.
  }
  if (!required.size) return matches[0];
}

function allowed(headers, protocol, privatePath, method) {
  const host = headers.get("host");
  const forwarded = headers.get("x-forwarded-host");
  const scheme = headers.get("x-forwarded-proto") || protocol.slice(0, -1);
  if (!host || (forwarded && forwarded !== host) || !/^https?$/.test(scheme))
    return false;
  const origin = scheme + "://" + host;
  const local = /^(?:localhost|127\.0\.0\.1|\[::1\])(?::\d{1,5})?$/i.test(host);
  const port = process.env.ARCHIVE_WEB_PORT || "3000";
  const tailnet = tailnetHosts().some((name) => origin === "http://" + name + ":" + port);
  if (!["GET", "HEAD", "OPTIONS"].includes(method) && headers.has("sec-fetch-site")
      && headers.get("sec-fetch-site") !== "same-origin") return false;
  if (privatePath) {
    if (!local && !tailnet) return false;
    if (headers.has("sec-fetch-site") && headers.get("sec-fetch-site") !== "same-origin") return false;
    if (method === "POST" && !headers.has("origin")) return false;
  }
  if (!local && !tailnet && origin !== process.env.ARCHIVE_PUBLIC_ORIGIN?.replace(/\/$/, ""))
    return false;
  return !headers.has("origin") || headers.get("origin") === origin;
}

function unavailable(status) {
  const error = {
    403: "请求来源不受信任",
    504: "读取状态超时，请稍后重试。",
  }[status] ?? "归档服务暂时无法连接";
  return Response.json(
    { error },
    { status, headers: { "Cache-Control": "private, no-store" } },
  );
}

export async function forward(request, socketPath, signMedia = false) {
  if (!socketPath || !isAbsolute(socketPath)) return unavailable(503);
  const url = new URL(request.url);
  const { method, signal } = request;
  const privatePath = /^\/api\/private-fx(?:\/|$)/.test(url.pathname);
  if (!allowed(request.headers, url.protocol, privatePath, method) || !/^\/api(?:\/|$)/.test(url.pathname))
    return unavailable(403);
  if (signMedia && /^\/api\/media\/\d+$/.test(url.pathname))
    url.searchParams.set("signed", "1");

  const headers = {};
  for (const field of requestFields) {
    if (request.headers.has(field)) headers[field] = request.headers.get(field);
  }
  const match = !url.search && /^\/api\/private-fx\/(login|logout|run|stop|session)$/.exec(url.pathname);
  const action = match && method === (match[1] === "session" ? "GET" : "POST") ? match[1] : null;
  const cookies = request.headers.get("cookie");
  const selected = [selectedCookie(cookies, siteName, sitePair)];
  if (action) selected.push(selectedCookie(cookies, adminName, adminPair));
  const cookie = selected.filter(Boolean).join("; ");
  if (cookie) headers.cookie = cookie;
  const siteAction = !url.search && method === "POST" &&
    /^\/api\/auth\/(login|register|logout|password|add|switch)$/.exec(url.pathname)?.[1];
  // Node does not select chunked framing automatically for DELETE uploads.
  if (request.body && !headers["content-length"])
    headers["transfer-encoding"] = "chunked";
  let expired = false;
  try {
    const incoming = await new Promise((resolve, reject) => {
      const upstream = httpRequest({
        socketPath, method, path: url.pathname + url.search,
        headers, signal, agent: false,
      }, resolve);
      upstream.on("error", reject);
      // Socket idle time excludes connection setup and restarts on every byte.
      // Bound only short dashboard reads, including an incomplete JSON body.
      if (method === "GET" && ["/api/crawl", "/api/status", "/api/private-fx/session"].includes(url.pathname)) {
        const deadline = setTimeout(() => {
          expired = true;
          upstream.destroy(new Error("Dashboard timeout"));
        }, 20_000);
        upstream.once("close", () => clearTimeout(deadline));
      }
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
    const updates = incoming.headers["set-cookie"];
    let update;
    if (siteAction) {
      const secure = (request.headers.get("x-forwarded-proto") || url.protocol.slice(0, -1)) === "https";
      // Signing out may select another account on this device, or clear the last one.
      if (siteAction !== "password") update = sessionUpdate(updates, "login", true, secure);
      if (!update && (siteAction === "logout" || siteAction === "password"))
        update = sessionUpdate(updates, "logout", true, secure);
    } else {
      update = sessionUpdate(updates, action);
    }
    if (update) outgoing.set("set-cookie", update);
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
    return unavailable(expired ? 504 : 502);
  }
}
