import assert from "node:assert/strict";
import { execFileSync } from "node:child_process";
import { mkdtemp, rm } from "node:fs/promises";
import { createServer } from "node:http";
import { once } from "node:events";
import { tmpdir } from "node:os";
import { join } from "node:path";
import test from "node:test";
import { forward } from "./archive-socket.mjs";

const host = "127.0.0.1:3000";
const origin = "http://" + host;

test("socket mode bypasses external rewrites and HTTP mode retains R2 signing", () => {
  function rewrites(socket) {
    const configURL = new URL("../next.config.mjs", import.meta.url);
    const code = `import config from ${JSON.stringify(configURL.href)};
      console.log(JSON.stringify(await config.rewrites()));`;
    return JSON.parse(execFileSync(process.execPath, ["--input-type=module", "-e", code], {
      env: {
        ARCHIVE_API_SOCKET: socket,
        ARCHIVE_API_ORIGIN: "http://127.0.0.1:8811",
        R2_SIGNED_ORIGIN: "https://media.example.test",
      },
      stdio: "pipe",
    }));
  }
  assert.deepEqual(rewrites("/tmp/test.sock"), []);
  assert.throws(() => rewrites("relative.sock"), /absolute path/);
  assert.deepEqual(rewrites("").map((r) => r.destination), [
    "http://127.0.0.1:8811/api/media/:variant?signed=1",
    "http://127.0.0.1:8811/api/:path*",
  ]);
});

function request(path, { headers, ...options } = {}) {
  return new Request(origin + path, { ...options, headers: { host, ...headers } });
}

async function fixture(t, handler) {
  const dir = await mkdtemp(join(tmpdir(), "archive-test-"));
  const socket = join(dir, "api.sock");
  const server = createServer(handler);
  t.after(async () => {
    server.closeAllConnections();
    await new Promise((done) => server.close(done));
    await rm(dir, { recursive: true, force: true });
  });
  server.listen(socket);
  await once(server, "listening");
  return socket;
}

test("socket forwards mutation bodies, auth and idempotency without forwarding browser cookies", async (t) => {
  const socket = await fixture(t, async (req, res) => {
    const body = [];
    for await (const chunk of req) body.push(chunk);
    res.writeHead(202, { "Content-Type": "application/json" });
    res.end(JSON.stringify({
      method: req.method, path: req.url, host: req.headers.host, origin: req.headers.origin,
      authorization: req.headers.authorization, cookie: req.headers.cookie,
      key: req.headers["idempotency-key"], body: Buffer.concat(body).toString(),
    }));
  });
  for (const method of ["POST", "PUT", "DELETE", "PATCH"]) {
    const body = JSON.stringify({ text: "示例" });
    const response = await forward(request("/api/crawl?filter=a%2Bb", {
      method, body, headers: {
        "content-type": "application/json", origin, authorization: "Basic fixture",
        cookie: "private=fixture", "idempotency-key": "once",
      },
    }), socket);
    assert.equal(response.status, 202);
    assert.deepEqual(await response.json(), {
      method, path: "/api/crawl?filter=a%2Bb", host, origin, authorization: "Basic fixture",
      key: "once", body,
    });
  }
});

test("media preserves signed redirects, byte ranges, HEAD and direct proxy overrides", async (t) => {
  const socket = await fixture(t, (req, res) => {
    const url = new URL(req.url, origin);
    if (url.searchParams.get("signed") === "1" && !url.searchParams.has("proxy")) {
      res.writeHead(307, { Location: "https://media.example.test/object" });
    } else if (req.headers.range === "bytes=2-4") {
      res.writeHead(206, {
        "Content-Range": "bytes 2-4/6", "Accept-Ranges": "bytes", "Content-Length": "3",
      });
      res.write("cde");
    } else {
      res.writeHead(416, { "Content-Range": "bytes */6" });
    }
    res.end();
  });
  const signed = await forward(request("/api/media/12"), socket, true);
  assert.equal(signed.status, 307);
  assert.equal(signed.headers.get("location"), "https://media.example.test/object");
  await signed.text();
  for (const method of ["GET", "HEAD"]) {
    const res = await forward(request("/api/media/12?proxy=1", {
      method, headers: { range: "bytes=2-4" },
    }), socket, true);
    assert.equal(res.status, 206);
    assert.equal(res.headers.get("content-range"), "bytes 2-4/6");
    assert.equal(res.headers.get("content-length"), "3");
    assert.equal(await res.text(), method === "HEAD" ? "" : "cde");
  }
  assert.equal((await forward(request("/api/media/12"), socket)).status, 416);
});

test("empty responses preserve headers and do not synthesize a body", async (t) => {
  const socket = await fixture(t, (_req, res) => {
    res.writeHead(204, { Allow: "OPTIONS, GET", Connection: "close" });
    res.end();
  });
  const res = await forward(request("/api/status", { method: "OPTIONS" }), socket);
  assert.equal(res.status, 204);
  assert.equal(res.body, null);
  assert.equal(res.headers.get("allow"), "OPTIONS, GET");
  assert.equal(res.headers.has("connection"), false);
});

test("streaming begins before the backend finishes and cancellation closes the socket", { timeout: 5000 }, async (t) => {
  let closed;
  const socket = await fixture(t, (_req, res) => {
    closed = once(res, "close");
    res.writeHead(200, { "Content-Disposition": 'attachment; filename="archive.zip"' });
    res.write("first");
  });
  const response = await forward(request("/api/exports/1/file"), socket);
  assert.match(response.headers.get("content-disposition"), /archive.zip/);
  const reader = response.body.getReader();
  assert.equal(new TextDecoder().decode((await reader.read()).value), "first");
  await reader.cancel();
  await closed;
});

test("only configured tailnet hosts can use same-origin APIs and media on port 3000", async (t) => {
  const hosts = ["100.77.22.15", "reader.example.ts.net", "[fd7a:115c:a1e0::1234]"];
  const socket = await fixture(t, (req, res) => {
    res.end(JSON.stringify([req.headers.host, req.headers.origin, req.url]));
  });
  const saved = process.env.ARCHIVE_TAILSCALE_HOSTS;
  t.after(() => {
    if (saved == null) delete process.env.ARCHIVE_TAILSCALE_HOSTS;
    else process.env.ARCHIVE_TAILSCALE_HOSTS = saved;
  });
  delete process.env.ARCHIVE_TAILSCALE_HOSTS;
  const call = (host, headers = {}) =>
    forward(request("/api/media/8", { headers: { host, ...headers } }), socket, true);
  assert.equal((await call(hosts[0] + ":3000")).status, 403);
  process.env.ARCHIVE_TAILSCALE_HOSTS = hosts.join(",");
  for (const name of hosts) {
    const host = name + ":3000";
    for (const headers of [{}, { origin: "http://" + host, "x-forwarded-host": host }]) {
      const res = await call(host, headers);
      assert.equal(res.status, 200);
      assert.deepEqual(await res.json(), [host, headers.origin ?? null, "/api/media/8?signed=1"]);
    }
  }
  for (const candidate of ["100.77.22.16:3000", "reader.example.ts.net.bad:3000", hosts[0] + ":80"])
    assert.equal((await call(candidate)).status, 403);
  for (const headers of [{ origin }, { "x-forwarded-host": host }, { "x-forwarded-proto": "https" }])
    assert.equal((await call(hosts[0] + ":3000", headers)).status, 403);
});

test("unsafe requests never reach the backend and errors never disclose the socket", async (t) => {
  const socket = await fixture(t, (_req, res) => res.end("unexpected request"));
  for (const headers of [
    { host: "other.example.test" }, { origin: "https://other.example.test" },
    { origin: "null" }, { "x-forwarded-host": "other.example.test" },
    { "x-forwarded-proto": "file" },
  ]) {
    const res = await forward(request("/api/status", { headers }), socket);
    assert.equal(res.status, 403);
  }
  const failure = await forward(request("/api/feed"), socket + ".missing");
  assert.equal(failure.status, 502);
  assert.ok(!(await failure.text()).includes(socket));
});
