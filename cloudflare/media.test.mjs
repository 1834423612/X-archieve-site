import { test } from "node:test";
import assert from "node:assert/strict";
import { createHmac } from "node:crypto";
import worker from "./media.mjs";
import { webcrypto } from "node:crypto";
globalThis.crypto ??= webcrypto;
const ORIGIN = "https://media.example.org",
  SIGNING_SECRET = "fixture";
const path = "/objects/ab/" + "ab".repeat(32) + "/" + "9".repeat(32);
const meta = {
  size: 10,
  httpEtag: '"etag"',
  httpMetadata: { contentType: "video/mp4" },
};
const env = {
  ORIGIN,
  SIGNING_SECRET,
  ARCHIVE: {
    head: async () => meta,
    get: async (key, opts) => ({
      ...meta,
      body: opts.range ? "345" : "0123456789",
    }),
  },
};
const link = (seconds = 60) => {
  const exp = Math.floor(Date.now() / 1000) + seconds;
  const url = ORIGIN + path;
  return (
    url +
    "?expires=" +
    exp +
    "&sig=" +
    createHmac("sha256", SIGNING_SECRET)
      .update(url + "\n" + exp)
      .digest("hex")
  );
};
const run = (url, init) => worker.fetch(new Request(url, init), env);
test("denies expired, tampered and unsigned requests and all mutations", async () => {
  for (const url of [
    ORIGIN + path,
    link(9999),
    link(-1),
    link().replace("/ab/", "/aa/"),
    link() + "&expires=1",
    link().replace("media.", "other."),
  ])
    assert.equal((await run(url)).status, 403);
  for (const method of ["POST", "DELETE", "PUT"])
    assert.equal((await run(link(), { method })).status, 405);
});
test("valid GET HEAD and bounded byte ranges", async () => {
  const response = await run(link());
  assert.equal(response.status, 200);
  assert.equal(await response.text(), "0123456789");
  assert.equal((await run(link(), { method: "HEAD" })).body, null);
  const partial = await run(link(), { headers: { Range: "bytes=3-5" } });
  assert.equal(partial.status, 206);
  assert.equal(partial.headers.get("Content-Range"), "bytes 3-5/10");
  assert.equal(await partial.text(), "345");
  for (const value of ["bytes=10-", "bytes=-0", "bytes=0-1,3-4"])
    assert.equal(
      (await run(link(), { headers: { Range: value } })).status,
      416,
    );
});

test("reuses complete objects, metadata and byte ranges only after verifying each URL", async (t) => {
  const entries = new Map(),
    tasks = [],
    reads = [];
  const cache = {
    async match(req) {
      const hit = entries.get(req.url);
      if (!hit) return;
      const range = req.headers.get("Range");
      if (!range) return hit.clone();
      const [, start, end] = /^bytes=(\d+)-(\d+)$/.exec(range);
      const value = (await hit.clone().text()).slice(+start, +end + 1);
      const headers = new Headers(hit.headers);
      headers.set("Content-Range", "bytes " + start + "-" + end + "/10");
      headers.set("Content-Length", String(value.length));
      return new Response(value, { headers, status: 206 });
    },
    async put(req, res) {
      assert.equal(res.status, 200);
      assert.equal(res.headers.get("Cache-Control"), "public, max-age=2592000");
      assert.equal(req.url.includes("?"), false);
      entries.set(req.url, res);
    },
  };
  const prior = globalThis.caches;
  globalThis.caches = { default: cache };
  t.after(() => {
    globalThis.caches = prior;
  });
  const bucket = {
    async head() {
      reads.push("head");
      return meta;
    },
    async get(k, opts) {
      reads.push("get");
      return env.ARCHIVE.get(k, opts);
    },
  };
  async function call(range, method = "GET", address = link()) {
    const res = await worker.fetch(
      new Request(address, { method, headers: range ? { Range: range } : {} }),
      { ...env, ARCHIVE: bucket },
      {
        waitUntil(p) {
          tasks.push(p);
        },
      },
    );
    await Promise.all(tasks);
    assert.equal(res.headers.get("Cache-Control"), "private, no-store");
    return res;
  }
  const first = await call("bytes=0-");
  assert.equal(first.status, 206);
  assert.equal(await first.text(), "0123456789");
  assert.equal(
    (await call(null, "GET", link(75))).headers.get("X-Archive-Cache"),
    "HIT",
  );
  assert.equal((await call(null, "HEAD")).body, null);
  assert.equal(await (await call("bytes=3-5")).text(), "345");
  assert.equal(await (await call("bytes=-3")).text(), "789");
  assert.equal((await call("bytes=15-")).status, 416);
  for (const url of [
    link(-1),
    link().replace("sig=", "sig=1"),
    ORIGIN + path,
    ORIGIN + "/__cache" + path,
  ])
    assert.equal((await call(null, "GET", url)).status, 403);
  assert.deepEqual(reads, ["get"]);
  entries.clear();
  await call(null, "HEAD");
  await call(null, "HEAD");
  assert.equal(await (await call("bytes=3-5")).text(), "345");
  assert.equal(await (await call("bytes=3-5")).text(), "345");
  assert.deepEqual(reads, ["get", "head", "get"]);
  cache.match = cache.put = async () => {
    throw Error("no edge cache");
  };
  assert.equal(await (await call(null)).text(), "0123456789");
});
