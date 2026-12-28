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

test("site sessions are narrowly forwarded and only auth endpoints can set them", async (t) => {
  const token = "xarchive_session=" + "B".repeat(43);
  const loginCookie = token + "; Expires=Fri, 01 Jan 2038 00:00:00 GMT; Max-Age=2592000; HttpOnly; Path=/; SameSite=Lax";
  const expired = "xarchive_session=; Max-Age=0; HttpOnly; Path=/; SameSite=Lax";
  let update = loginCookie;
  const socket = await fixture(t, (req, res) => {
    res.setHeader("Set-Cookie", update);
    res.end(req.headers.cookie || "");
  });
  const call = (path, cookie = "private=1; " + token) => forward(request("/api/" + path,
    { method:"POST", headers:{ origin, cookie } }), socket);
  const feed = await call("feed");
  assert.equal(await feed.text(), token);
  assert.equal(feed.headers.get("set-cookie"), null);
  assert.equal(await (await call("feed", token + "; " + token)).text(), "");
  for (const name of ["login","register"])
    assert.equal((await call("auth/" + name)).headers.get("set-cookie"), loginCookie);
  assert.equal((await call("auth/password")).headers.get("set-cookie"), null);
  for (const unsafe of [loginCookie + "; Domain=example.org", loginCookie.replace("HttpOnly",""),
    loginCookie.replace("Lax","None"), [loginCookie,loginCookie]]) {
    update = unsafe;
    assert.equal((await call("auth/login")).headers.get("set-cookie"), null);
  }
  update = expired;
  assert.equal((await call("auth/logout")).headers.get("set-cookie"), expired);
  assert.equal((await call("auth/password")).headers.get("set-cookie"), expired);
  assert.equal((await call("auth/password?other=1")).headers.get("set-cookie"), null);
});

test("stuck dashboard reads release the socket before the next polling cycle", async (t) => {
  t.mock.timers.enable({ apis: ["setTimeout"] });
  const socket = await fixture(t, (_req, res) => {
    t.mock.timers.tick(21_000);
    setImmediate(() => res.end("too late"));
  });
  for (const path of ["/api/crawl?filter=all&page=2", "/api/status", "/api/private-fx/session"]) {
    const response = await forward(request(path), socket);
    assert.equal(response.status, 504);
    assert.match((await response.json()).error, /超时/);
  }
});

test("switching forwards the expected viewer and rotates only the site session", async (t) => {
  const site = "xarchive_session=" + "A".repeat(43);
  const admin = "xarchive_fx_admin=" + "B".repeat(43);
  const fresh = "xarchive_session=" + "C".repeat(43) + "; Max-Age=2592000; HttpOnly; Path=/; SameSite=Lax";
  const expired = "xarchive_session=; Max-Age=0; HttpOnly; Path=/; SameSite=Lax";
  let update = fresh;
  const socket = await fixture(t, (req, res) => {
    res.setHeader("Set-Cookie", update);
    res.end(JSON.stringify([req.headers.cookie, req.headers["x-archive-user"]]));
  });
  async function call(path, method="POST") {
    const response = await forward(request("/api/" + path, {
      method, headers: { origin, cookie: site + "; " + admin, "X-Archive-User": "123" },
    }), socket);
    assert.deepEqual(await response.json(), [site, "123"]);
    return response.headers.get("set-cookie");
  }
  for (const path of ["auth/add", "auth/switch", "auth/logout"])
    assert.equal(await call(path), fresh);
  for (const path of ["auth/password", "auth/remove", "auth/switch?x=1"])
    assert.equal(await call(path), null);
  for (const path of ["auth/accounts", "feed", "media/15?viewer=123"])
    assert.equal(await call(path, "GET"), null);
  update = expired;
  for (const path of ["auth/add", "auth/switch"]) assert.equal(await call(path), null);
  assert.equal(await call("auth/logout"), expired);
});

test("a partial queue response cannot hang body consumption indefinitely", async (t) => {
  t.mock.timers.enable({ apis: ["setTimeout"] });
  let finish;
  const socket = await fixture(t, (_req, res) => {
    res.write('{"jobs":');
    finish = () => res.end("[]}");
  });
  const response = await forward(request("/api/crawl"), socket);
  const body = response.text();
  t.mock.timers.tick(21_000);
  setImmediate(finish);
  await assert.rejects(body);
});

test("dashboard deadlines do not shorten downloads, long jobs or retry writes", async (t) => {
  t.mock.timers.enable({ apis: ["setTimeout"] });
  const calls = [];
  const socket = await fixture(t, (req, res) => {
    calls.push([req.method, req.url]);
    t.mock.timers.tick(30_000);
    res.end("finished");
  });
  const paths = [
    ["POST", "/api/crawl"],
    ["POST", "/api/jobs/force-run"],
    ["GET", "/api/media/12"],
    ["GET", "/api/exports/12/download"],
    ["POST", "/api/import"],
  ];
  for (const [method, path] of paths) {
    const response = await forward(request(path, { method }), socket);
    assert.equal(await response.text(), "finished");
  }
  assert.deepEqual(calls, paths);
});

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

test("private media retains its isolation headers without forwarding arbitrary upstream metadata", async (t) => {
  const isolation = {
    "X-Content-Type-Options": "nosniff",
    "Content-Security-Policy": "default-src 'none'; sandbox",
    "Cross-Origin-Resource-Policy": "same-origin",
  };
  const socket = await fixture(t, (_req, res) => {
    res.writeHead(206, {
      ...isolation,
      "Content-Range": "bytes 0-2/6",
      "Cache-Control": "public, max-age=3600",
      "Access-Control-Allow-Origin": "*",
      "X-Internal-Metadata": "private",
      "Set-Cookie": "unrelated=1",
    });
    res.end("abc");
  });
  for (const method of ["GET", "HEAD"]) {
    const response = await forward(request("/api/personal/media/50/854/1", {
      method, headers: { range: "bytes=0-2" },
    }), socket);
    assert.equal(response.status, 206);
    assert.equal(await response.text(), method === "HEAD" ? "" : "abc");
    for (const [key, value] of Object.entries(isolation))
      assert.equal(response.headers.get(key), value, key);
    assert.equal(response.headers.get("cache-control"), "private, no-store");
    for (const key of ["access-control-allow-origin", "x-internal-metadata", "set-cookie"])
      assert.equal(response.headers.has(key), false, key);
  }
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

const admin = "xarchive_fx_admin=" + "A_-".repeat(14) + "a";
const base = "/api/private-fx";
const attrs = "HttpOnly; Path=" + base + "; SameSite=Strict";
const login = admin + "; Expires=Sun, 06 Nov 2033 08:49:37 GMT; Max-Age=86400; " + attrs;
const logout = "xarchive_fx_admin=; Expires=Thu, 01 Jan 1970 00:00:00 GMT; Max-Age=0; " + attrs;

test("only the five exact admin actions receive a single valid session cookie", async (t) => {
  const socket = await fixture(t, (req, res) => {
    res.setHeader("Set-Cookie", ["unrelated=ignored", req.url.endsWith("logout") ? logout : login]);
    res.end(req.headers.cookie || "");
  });
  const cookie = "prefs=none; " + admin + "; other=ignored";
  for (const action of ["login", "logout", "run", "stop", "session"]) {
    const method = action === "session" ? "GET" : "POST";
    const headers = method === "GET" ? { cookie } : { cookie, origin };
    const response = await forward(request(base + "/" + action, { method, headers }), socket);
    assert.equal(await response.text(), admin);
    assert.deepEqual(
      response.headers.getSetCookie(),
      action === "login" ? [login] : action === "logout" ? [logout] : [],
    );
    assert.equal(response.headers.get("cache-control"), "private, no-store");
  }
  for (const path of [
    "/api/crawl", "/api/feed", "/api/media/10", base + "/query", base + "/run/",
    base + "/login?test=1", base + "/login/extra", base + "/%6cogin", base + "/LOGIN",
  ]) {
    const result = await forward(request(path, { method: "POST", headers: { cookie, origin } }), socket);
    assert.equal(await result.text(), "");
    assert.equal(result.headers.has("set-cookie"), false);
  }
  for (const [path, method] of [["login", "GET"], ["session", "POST"], ["run", "PUT"]]) {
    const result = await forward(request(base + "/" + path, { method, headers: { cookie, origin } }), socket);
    assert.equal(await result.text(), "");
    assert.equal(result.headers.has("set-cookie"), false);
  }
});

test("invalid and duplicate admin cookies fail closed in both directions", async (t) => {
  let reply;
  const socket = await fixture(t, (req, res) => {
    res.setHeader("Set-Cookie", reply);
    res.end(req.headers.cookie || "");
  });
  const send = (cookie) => forward(request(base + "/login", {
    method: "POST", headers: { origin, cookie },
  }), socket);
  reply = ["unrelated=1"];
  for (const value of [
    admin + "; " + admin, "xarchive_fx_admin=bad; " + admin, "prefix_" + admin,
    admin.slice(0, -1), admin + "A", admin.slice(0, -1) + "=", admin + ", another=1",
  ]) {
    assert.equal(await (await send(value)).text(), "");
  }
  for (reply of [
    [login, login], [logout], [login + "; Domain=example.test"], [login.replace("HttpOnly; ", "")],
    [login.replace("Strict", "None")], [login.replace(base, "/")], [login + "; Path=/"],
    [login.replace("86400", "86401")], [login.replace(admin, admin + "x")],
    [login + ", unexpected=value"],
  ]) {
    const result = await send(admin);
    assert.equal(result.headers.has("set-cookie"), false);
    await result.text();
  }
});

test("management sessions stay on same-origin local or configured tailnet hosts", async (t) => {
  for (const key of ["ARCHIVE_TAILSCALE_HOSTS", "ARCHIVE_PUBLIC_ORIGIN"]) {
    const before = process.env[key];
    t.after(() => {
      if (before === undefined) delete process.env[key];
      else process.env[key] = before;
    });
  }
  process.env.ARCHIVE_TAILSCALE_HOSTS = "reader.example.ts.net";
  process.env.ARCHIVE_PUBLIC_ORIGIN = "https://public.example.test";
  const calls = [];
  const socket = await fixture(t, (req, res) => {
    calls.push(req.headers.cookie);
    res.writeHead(204, { "Set-Cookie": [logout, "irrelevant=ignore"] });
    res.end();
  });
  const call = (headers, action = "logout") => forward(request(base + "/" + action, {
    method: action === "session" ? "GET" : "POST", headers: { cookie: admin, ...headers },
  }), socket);
  const tailnet = "reader.example.ts.net:3000";
  const response = await call({ host: tailnet, origin: "http://" + tailnet });
  assert.equal(response.status, 204);
  assert.deepEqual(response.headers.getSetCookie(), [logout]);
  for (const headers of [
    {}, { host: tailnet, origin }, { origin, "sec-fetch-site": "cross-site" },
    { host: "public.example.test", origin: "https://public.example.test", "x-forwarded-proto": "https" },
  ]) assert.equal((await call(headers)).status, 403);
  assert.equal((await call({ "sec-fetch-site": "same-site" }, "session")).status, 403);
  assert.deepEqual(calls, [admin]);
});
