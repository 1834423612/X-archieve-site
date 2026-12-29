import { test } from "node:test";
import assert from "node:assert/strict";
import { createHash } from "node:crypto";
import { crc32 } from "node:zlib";
import { BlobWriter, TextReader, ZipWriter } from "@zip.js/zip.js";
import { inspectArchive, sendArchive } from "./x-export.mjs";

const account = [
  {
    account: {
      accountId: "719",
      username: "tester",
      accountDisplayName: "My account",
      email: "ignored",
    },
  },
];
const tweet = {
  tweet: {
    id_str: "1890333999488888888",
    full_text: "my post",
    created_at: "Thu Jun 12 18:31:02 +0000 2025",
  },
};
const source = (name, rows) =>
  "window.YTD." + name + ".part0 = " + JSON.stringify(rows) + ";";
const file = (name, data) => new File([data], name);
const sha = (bytes) => createHash("sha256").update(bytes).digest("hex");
const MB = 1024 * 1024;
const chunk = 4 * MB;
const owner = { uid: "71", handle: "test", name: "小海" };
const progressPath = "/personal/import/progress";

test("only allowlisted archive data, exact string IDs and attached post media leave the browser", async () => {
  const writer = new ZipWriter(new BlobWriter(), { useWebWorkers: false });
  for (const [name, content] of [
    ["account.js", source("account", account)],
    ["tweets.js", source("tweets", [tweet])],
    [
      "like.js",
      source("like", [{ like: { tweetId: "811", fullText: "liked" } }]),
    ],
    ["bookmark.js", source("bookmark", [{ bookmark: { tweetId: "812" } }])],
    ["direct-messages.js", "ignored sensitive message"],
    ["tweets_media/1890333999488888888-file.jpg", "photo"],
    ["tweets_media/1-orphan.jpg", "ignored"],
    ["direct_messages_media/1890333999488888888-message.jpg", "ignored"],
  ])
    await writer.add("data/" + name, new TextReader(content));
  const bundle = await inspectArchive([
    file("archive.zip", await writer.close()),
  ]);
  assert.deepEqual(bundle.account, {
    uid: "719",
    handle: "tester",
    name: "My account",
  });
  assert.equal(bundle.entries.length, 3);
  assert.equal(
    bundle.entries.find((x) => x.kind === "post").id,
    "1890333999488888888",
  );
  assert.equal(bundle.media.length, 1);
  const calls = [];
  const result = await sendArchive(bundle, async (path, options) => {
    if (path === progressPath) return { batches: [], media: [] };
    calls.push([path, options.body]);
    return { added: 3, updated: 0, complete: true };
  });
  assert.equal(result.added, 3);
  assert.equal(result.files, 1);
  assert.ok(!calls[0][1].includes("ignored"));
  assert.equal(calls[1][1].size, 5);
  await bundle.close();
});
test("loose JS data files parse without execution and imports are chunked", async () => {
  const files = [file("account.js", source("account", account))];
  const rows = Array.from({ length: 210 }, (_, i) => ({
    tweet: { id_str: String(i + 1), full_text: "post" },
  }));
  const archive = await inspectArchive([
    ...files,
    file("tweets-part1.js", source("tweets", rows)),
  ]);
  const sizes = [];
  await sendArchive(archive, async (path, options) => {
    if (path === progressPath) return { batches: [], media: [] };
    const n = JSON.parse(options.body).entries.length;
    sizes.push(n);
    return { added: n, updated: 0 };
  });
  assert.equal(
    sizes.reduce((a, b) => a + b),
    210,
  );
  assert.deepEqual(sizes, [200, 10]);
  await assert.rejects(
    inspectArchive([
      ...files,
      file("tweets.js", "window.YTD.tweets.part0 = []; throw 1;"),
    ]),
  );
  await assert.rejects(inspectArchive([file("like.js", "[]")]));
  await assert.rejects(inspectArchive([...files, ...files]));
});

test("do not repeatedly submit attachments after a full quota or lost session", async () => {
  for (const status of [401, 403, 413, 429]) {
    let sends = 0;
    const file = {
      post: "1",
      slot: 0,
      size: 1,
      read: async () => new Blob(["a"]),
    };
    const send = async (path) => {
      if (path === "/personal/import") return { added: 0, updated: 0 };
      if (path === progressPath) return { batches: [], media: [] };
      sends++;
      throw Object.assign(new Error("cannot upload"), {
        status,
        retryAfter: "90",
      });
    };
    await assert.rejects(
      sendArchive({ account: owner, entries: [], media: [file] }, send),
    );
    assert.equal(sends, 1);
  }
});

test("resumes UTF8 batches in order with 200 digests per check and no unbounded requests", async () => {
  const entries = Array.from({ length: 20001 }, (_, i) => ({
    kind: "post",
    id: String(10001 + i),
    text: "日期🌊" + i,
  }));
  const digest = (i) =>
    sha(JSON.stringify({ ...owner, entries: entries.slice(i, i + 100) }));
  const oldBatches = new Set(
    Array.from({ length: 200 }, (_, i) => digest(i * 100)),
  );
  oldBatches.delete(digest(100));
  const writes = [];
  const result = await sendArchive(
    { account: owner, entries, media: [] },
    async (path, req) => {
      const body = JSON.parse(req.body);
      if (path === progressPath) {
        assert.equal(body.uid, owner.uid);
        assert.equal(body.name, owner.name);
        assert.equal(body.handle, owner.handle);
        assert.ok(body.batches.length > 0 && body.batches.length <= 200);
        return {
          batches: body.batches.filter((id) => oldBatches.has(id)),
          media: [],
        };
      }
      writes.push(sha(req.body));
      return { added: body.entries.length, updated: 0 };
    },
  );
  assert.deepEqual(writes, [digest(100), digest(20000)]);
  assert.equal(result.skippedBatches, 199);
  assert.equal(result.skippedEntries, 19900);
  assert.equal(result.added, 101);
});

test("writes 12,400 records over 62 ordered requests with at most four in flight", async () => {
  const entries = Array.from({ length: 12400 }, (_, i) => ({
    kind: "post",
    id: String(i + 1),
    text: "测试",
  }));
  const ids = [],
    counters = [],
    receipts = new Set();
  let active = 0,
    peak = 0,
    checks = 0;
  const api = async (path, req) => {
    const body = JSON.parse(req.body);
    if (path === progressPath) {
      checks++;
      assert.ok(body.batches.length <= 200);
      return {
        batches: body.batches.filter((id) => receipts.has(id)),
        media: [],
      };
    }
    assert.equal(body.entries.length, 200);
    ids.push(...body.entries.map((item) => item.id));
    receipts.add(sha(req.body));
    peak = Math.max(++active, peak);
    await new Promise((r) => setTimeout(r, 2));
    active--;
    return { added: body.entries.length, updated: 0 };
  };
  const bundle = { account: owner, entries, media: [] };
  const result = await sendArchive(bundle, api);
  assert.equal(result.added, 12400);
  assert.equal(peak, 4);
  assert.equal(receipts.size, 62);
  assert.equal(checks, 1);
  assert.deepEqual(
    ids,
    entries.map((item) => item.id),
  );
  const next = await sendArchive(bundle, api, (_, percent, count) =>
    counters.push({ percent, count }),
  );
  assert.equal(next.skippedEntries, 12400);
  assert.equal(next.skippedBatches, 62);
  assert.equal(ids.length, 12400);
  assert.equal(counters[0].count.skippedEntries, 0);
  assert.ok(
    counters.some(
      ({ percent, count }) => percent < 100 && count.skippedEntries === 12400,
    ),
  );
});

test("splits very long text on row boundaries to fit the media-sized proxy limit", async () => {
  const entries = Array.from({ length: 200 }, (_, i) => ({
    kind: "post",
    id: String(i + 1),
    text: "测".repeat(32768),
  }));
  const result = await sendArchive(
    { account: owner, entries, media: [] },
    async (path, req) => {
      if (path === progressPath) return { batches: [], media: [] };
      assert.ok(Buffer.byteLength(req.body) <= chunk);
      return { added: JSON.parse(req.body).entries.length, updated: 0 };
    },
  );
  assert.equal(result.added, 200);
});

test("a re-selected ZIP skips inflation only for matching complete server-verified slots", async () => {
  const writer = new ZipWriter(new BlobWriter(), { useWebWorkers: false });
  await writer.add(
    "data/account.js",
    new TextReader(source("account", account)),
  );
  await writer.add("data/tweets.js", new TextReader(source("tweets", [tweet])));
  const post = tweet.tweet.id_str;
  for (let slot = 0; slot < 4; slot++)
    await writer.add(
      "data/tweets_media/" + post + "-" + slot + ".jpg",
      new TextReader("photo"),
    );
  const zip = file("archive.zip", await writer.close());
  const bundle = await inspectArchive([zip]);
  const checksum = crc32("photo").toString(16).padStart(8, "0");
  const receipt = {
    post,
    complete: true,
    upload: sha(sha("photo")),
    size: 5,
    crc32: checksum,
    received: [],
  };
  const reads = [],
    sends = [],
    stats = [];
  for (const asset of bundle.media) {
    const read = asset.read;
    asset.read = (signal) => {
      reads.push(asset.slot);
      return read(signal);
    };
  }
  try {
    const saved = [
      { ...receipt, slot: 0 },
      { ...receipt, slot: 1, crc32: "ffffffff", upload: sha("stale") },
      { ...receipt, slot: 2, size: 6, upload: sha("another") },
      {
        ...receipt,
        slot: 3,
        complete: false,
        upload: sha("partial"),
        received: [0],
      },
    ];
    const result = await sendArchive(
      bundle,
      async (path, req) => {
        if (path === progressPath)
          return { batches: JSON.parse(req.body).batches, media: saved };
        sends.push(Number(path.split("?")[0].split("/").at(-1)));
        return { complete: true };
      },
      (_text, _pct, count) => stats.push(count),
    );
    assert.deepEqual(reads.sort(), [1, 2, 3]);
    assert.deepEqual(sends.sort(), [1, 2, 3]);
    assert.equal(result.skippedFiles, 1);
    assert.equal(result.resumedParts, 1);
    assert.equal(result.files, 4);
    assert.equal(stats.at(-1).skippedFiles, 1);
    assert.equal(stats.at(-1).skippedEntries, 1);
    const before = [];
    const done = await sendArchive(
      bundle,
      async (path, req) => {
        if (path !== progressPath) throw new Error("unexpected upload");
        return {
          batches: JSON.parse(req.body).batches,
          media: saved.map(({ slot }) => ({ ...receipt, slot })),
        };
      },
      (_label, _pct, count) => {
        if (count.skippedFiles) before.push(count.skippedFiles);
      },
    );
    assert.equal(done.skippedFiles, 4);
    assert.deepEqual(
      before,
      [4, 4],
      "one aggregated media update followed by completion",
    );
    const stale = [];
    await sendArchive(bundle, async (path, req) => {
      if (path === progressPath)
        return {
          batches: JSON.parse(req.body).batches,
          media: saved.map(({ slot }) => ({
            ...receipt,
            slot,
            upload: slot === 1 ? sha("conflict") : receipt.upload,
          })),
        };
      stale.push(path.split("?")[0]);
      return { complete: true };
    });
    assert.deepEqual(
      stale,
      ["/personal/media/719/" + post + "/1"],
      "same-page SHA-256 takes priority over CRC32",
    );
  } finally {
    await bundle.close();
  }
});

test("matches slices by whole upload, skips saved slices, accepts out-of-order completion", async () => {
  const bytes = new Uint8Array(5 * chunk + 33);
  for (let n = 0; n < 6; n++) bytes[n * chunk] = n + 1;
  const hash = Array.from({ length: 6 }, (_, n) =>
    sha(bytes.subarray(n * chunk, (n + 1) * chunk)),
  );
  const upload = sha(hash.join(""));
  const media = [
    {
      post: "999",
      slot: 0,
      read: async () => new Blob([bytes]),
      size: bytes.length,
    },
  ];
  const parts = [];
  let active = 0,
    high = 0;
  const values = [];
  const result = await sendArchive(
    { account: owner, entries: [], media },
    async (path, req) => {
      if (path === progressPath)
        return {
          batches: [],
          media: [
            {
              post: "999",
              slot: 0,
              upload,
              received: [2, 0, 0],
              complete: false,
            },
          ],
        };
      if (path === "/personal/import") return { added: 0, updated: 0 };
      high = Math.max(high, ++active);
      const query = new URL(path, "http://localhost").searchParams;
      const n = Number(query.get("offset")) / chunk;
      assert.equal(query.get("total"), String(bytes.length));
      assert.equal(query.get("upload"), upload);
      assert.equal(query.get("part"), hash[n]);
      assert.equal(sha(new Uint8Array(await req.body.arrayBuffer())), hash[n]);
      await new Promise((resolve) => setTimeout(resolve, n === 5 ? 4 : 25));
      parts.push(n);
      active--;
      return { complete: n === 5 };
    },
    (label, pct) => values.push(pct),
  );
  assert.deepEqual(parts.sort(), [1, 3, 4, 5]);
  assert.equal(high, 4);
  assert.equal(result.files, 1);
  assert.equal(result.resumedParts, 2);
  assert.ok(
    values.every(
      (value, i) =>
        value >= 0 && value <= 100 && (!i || value >= values[i - 1]),
    ),
  );
  assert.equal(values.at(-1), 100);
});

test("plain HTTP hash fallback, bounded small-file concurrency and stale slot replacement", async () => {
  const before = Object.getOwnPropertyDescriptor(globalThis, "crypto");
  Object.defineProperty(globalThis, "crypto", {
    configurable: true,
    value: {},
  });
  try {
    const files = Array.from({ length: 9 }, (_, i) => ({
      post: String(i + 1),
      slot: 0,
      size: 3,
      read: async () => new Blob(["abc"]),
    }));
    const upload = sha(sha("abc"));
    let active = 0,
      high = 0;
    const sent = new Set();
    const result = await sendArchive(
      { account: owner, entries: [], media: files },
      async (path, req) => {
        if (path === progressPath) {
          const { batches } = JSON.parse(req.body);
          if (batches.length)
            assert.equal(
              batches[0],
              sha(JSON.stringify({ ...owner, entries: [] })),
            );
          return {
            batches,
            media: [
              { post: "1", slot: 0, upload, complete: true, received: [] },
              {
                post: "2",
                slot: 0,
                upload: sha("other"),
                complete: true,
                received: [0],
              },
            ],
          };
        }
        high = Math.max(high, ++active);
        assert.equal(
          new URL(path, "http://localhost").searchParams.get("upload"),
          upload,
        );
        sent.add(path.split("/")[4]);
        await new Promise((resolve) => setTimeout(resolve, 7));
        active--;
        return { complete: true };
      },
    );
    assert.equal(high, 4);
    assert.equal(result.files, 9);
    assert.equal(result.resumedParts, 1);
    assert.equal(sent.size, 8);
    assert.equal(sent.has("1"), false);
    assert.equal(sent.has("2"), true);
  } finally {
    if (before) Object.defineProperty(globalThis, "crypto", before);
    else delete globalThis.crypto;
  }
});

test("aborting interrupts in-flight uploads and drains workers before sendArchive settles", async () => {
  const aborter = new AbortController();
  const blob = new Blob([new Uint8Array(6 * chunk)]);
  let active = 0,
    started = 0;
  const media = [
    { size: blob.size, post: "99", slot: 0, read: async () => blob },
  ];
  await assert.rejects(
    sendArchive(
      { account: owner, entries: [], media },
      async (path, req) => {
        if (path === progressPath) return { batches: [], media: [] };
        if (path === "/personal/import") return { added: 0, updated: 0 };
        return new Promise((resolve, reject) => {
          ++started;
          ++active;
          req.signal.addEventListener(
            "abort",
            () =>
              setTimeout(() => {
                active--;
                reject(req.signal.reason);
              }, 5),
            { once: true },
          );
          if (started === 1) setTimeout(() => aborter.abort(), 8);
        });
      },
      () => {},
      aborter.signal,
    ),
    { name: "AbortError" },
  );
  assert.equal(active, 0);
  assert.ok(started <= 4 && started > 0);
});

test("network and throttle retries are bounded and preserve the identical text payload", async () => {
  const bodies = [];
  const send = async (path, req) => {
    if (path === progressPath) return { batches: [], media: [] };
    bodies.push(req.body);
    if (bodies.length === 1) throw new TypeError("offline");
    if (bodies.length === 2)
      throw Object.assign(new Error("wait"), { status: 429, retryAfter: "0" });
    return { added: 1, updated: 0 };
  };
  const result = await sendArchive(
    { account: owner, entries: [], media: [] },
    send,
  );
  assert.equal(result.added, 1);
  assert.equal(bodies.length, 3);
  assert.equal(new Set(bodies).size, 1);
});

test("a repeated kind and post cannot overwrite the final value via an earlier batch", async () => {
  const entries = Array.from({ length: 100 }, (_, i) => ({
    kind: "post",
    id: String(1 + i),
    text: "old",
  }));
  entries.push(
    { kind: "post", id: "1", text: "latest" },
    { kind: "like", id: "1", text: "like" },
  );
  const lastHash = sha(
    JSON.stringify({ ...owner, entries: entries.slice(100) }),
  );
  const writes = [];
  await sendArchive(
    { account: owner, entries, media: [] },
    async (path, req) => {
      if (path === progressPath) return { batches: [lastHash], media: [] };
      const { entries } = JSON.parse(req.body);
      writes.push(...entries.filter((e) => e.id === "1").map((e) => e.text));
      return { added: entries.length, updated: 0 };
    },
  );
  assert.deepEqual(writes, ["latest", "like"]);
});

test("failed MIME validation for one multipart upload does not stop other files", async () => {
  const media = [
    new Blob([new Uint8Array(chunk + 17)]),
    new Blob(["valid"]),
  ].map((blob, i) => ({
    post: "421",
    slot: i,
    size: blob.size,
    read: async () => blob,
  }));
  const result = await sendArchive(
    { account: owner, entries: [], media },
    async (path, req) => {
      if (path === progressPath) return { batches: [], media: [] };
      if (path === "/personal/import") return { added: 0, updated: 0 };
      if (path.includes("/421/0?")) {
        if (req.body.size === 17)
          throw Object.assign(new Error("Rejected"), { status: 400 });
        return { complete: false };
      }
      return { complete: true };
    },
  );
  assert.equal(result.failed, 1);
  assert.equal(result.files, 1);
});

test("large ZIP media streams with bounded buffers, resumes the same entry after abort", async () => {
  const writer = new ZipWriter(new BlobWriter(), { useWebWorkers: false });
  await writer.add(
    "data/account.js",
    new TextReader(source("account", account)),
  );
  await writer.add("data/tweets.js", new TextReader(source("tweets", [tweet])));
  const size = 4 * chunk + 67;
  await writer.add(
    "data/tweets_media/" + tweet.tweet.id_str + "-clip.mp4",
    new TextReader("a".repeat(size)),
  );
  const bundle = await inspectArchive([file("a.zip", await writer.close())]);
  const ctrl = new AbortController();
  let accepted;
  const offsets = [];
  const extract = bundle.media[0].extract;
  let passes = 0;
  bundle.media[0].extract = (...args) => {
    passes++;
    return extract(...args);
  };
  bundle.media[0].read = () => {
    throw new Error("No whole-file inflation");
  };
  const send = async (path, req) => {
    if (path === progressPath)
      return { batches: [], media: accepted ? [accepted] : [] };
    if (path === "/personal/import") return { added: 0, updated: 0 };
    const q = new URL(path, "http://localhost").searchParams;
    if (!accepted) {
      accepted = {
        post: tweet.tweet.id_str,
        slot: 0,
        upload: q.get("upload"),
        received: [0],
        complete: false,
      };
      ctrl.abort();
      return { complete: false };
    }
    req.signal.throwIfAborted();
    offsets.push(Number(q.get("offset")));
    assert.equal(
      sha(new Uint8Array(await req.body.arrayBuffer())),
      q.get("part"),
    );
    return { complete: req.body.size === 67 };
  };
  try {
    await assert.rejects(
      sendArchive(bundle, send, () => {}, ctrl.signal),
      { name: "AbortError" },
    );
    const result = await sendArchive(bundle, send);
    assert.equal(result.files, 1);
    assert.equal(result.resumedParts, 1);
    assert.deepEqual(offsets, [chunk, 2 * chunk, 3 * chunk, 4 * chunk]);
    assert.equal(
      passes,
      3,
      "Resume streams once without re-hashing the ZIP entry",
    );
    accepted.complete = true;
    const done = await sendArchive(bundle, send);
    assert.equal(done.resumedParts, 5);
    assert.equal(passes, 3, "Confirmed entries are not decompressed again");
  } finally {
    await bundle.close();
  }
});
