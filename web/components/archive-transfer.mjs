// Only allowlisted rows and media leave the browser. Checkpoints belong to
// the authenticated server session, never to a browser-wide cache.
const CHUNK = 4 * 1024 * 1024;
const WORKERS = 4;
const CHECK = 200;
const ROWS = 200;
const OLD_ROWS = 100;
const encoder = new TextEncoder();
// Only remember digests for an inspected, immutable File/Blob. Both the
// entry and its reader must match, and server receipts are always rechecked.
const fingerprints = new WeakMap();

// An overlapping export can repeat a post across volumes. If the last
// occurrence already has a receipt, replaying an earlier batch would undo it.
function latestEntries(rows) {
  const unique = new Map();
  for (const row of rows) {
    const key = row.kind + "/" + row.id;
    unique.delete(key);
    unique.set(key, row);
  }
  return unique.size === rows.length ? rows : [...unique.values()];
}

async function digest(value, signal) {
  signal.throwIfAborted();
  const bytes = typeof value === "string" ? encoder.encode(value) : value;
  if (globalThis.crypto?.subtle) {
    const result = await crypto.subtle.digest("SHA-256", bytes);
    return Array.from(new Uint8Array(result), (n) =>
      n.toString(16).padStart(2, "0"),
    ).join("");
  }
  // Plain HTTP on a LAN has no SubtleCrypto. Lazy-load the SHA-256 module
  // distributed with our pinned Next.js release and yield to pause/paint.
  const { default: sha256 } =
    await import("next/dist/compiled/hash.js/sha256/256.js");
  const hash = sha256();
  let start = performance.now();
  // hash.js converts typed arrays to JS arrays on every update. Keep these
  // temporary allocations small, especially for multi-megabyte video slices.
  for (let i = 0; i < bytes.length; i += 4096) {
    signal.throwIfAborted();
    hash.update(bytes.subarray(i, i + 4096));
    if (performance.now() - start > 12) {
      await new Promise((resolve) => setTimeout(resolve, 0));
      start = performance.now();
    }
  }
  return hash.digest("hex");
}

function delay(ms, signal) {
  signal.throwIfAborted();
  return new Promise((resolve, reject) => {
    const timer = setTimeout(() => {
      signal.removeEventListener("abort", stop);
      resolve();
    }, ms);
    function stop() {
      clearTimeout(timer);
      reject(signal.reason);
    }
    signal.addEventListener("abort", stop, { once: true });
  });
}

function temporary(error) {
  return (
    error instanceof TypeError ||
    error.name === "TimeoutError" ||
    [408, 429, 500, 502, 503, 504].includes(error.status)
  );
}

function uploader(api, signal) {
  // A throttle applies to all four lanes in this transfer.
  let cooldown = 0;
  return async (path, body) => {
    const headers =
      body instanceof Blob
        ? { "Content-Type": "application/octet-stream" }
        : {};
    for (let attempt = 0; ; attempt++) {
      while (cooldown > Date.now()) await delay(cooldown - Date.now(), signal);
      signal.throwIfAborted();
      try {
        const result = await api(path, {
          method: "POST",
          body,
          headers,
          signal,
        });
        signal.throwIfAborted();
        return result;
      } catch (error) {
        signal.throwIfAborted();
        if (!temporary(error) || attempt >= 2) throw error;
        const retry = error.retryAfter;
        const requested = /^\d+$/.test(retry)
          ? Number(retry) * 1000
          : Date.parse(retry) - Date.now();
        if (requested > 30_000) throw error;
        const wait = Math.max(requested || 0, 300 * 2 ** attempt);
        if (error.status === 429) cooldown = Date.now() + wait;
        else await delay(wait, signal);
      }
    }
  };
}

// A producer can be a ZIP decompressor. Backpressure limits both active
// fetches and decompressed bytes. Drain on any failure before returning.
async function concurrent(controller, produce) {
  const pending = new Set();
  const { signal } = controller;
  async function schedule(task) {
    if (pending.size === WORKERS) await Promise.race(pending);
    signal.throwIfAborted();
    const run = Promise.resolve()
      .then(task)
      .catch((error) => controller.abort(error))
      .finally(() => pending.delete(run));
    pending.add(run);
  }
  try {
    await produce(schedule);
  } catch (error) {
    controller.abort(error);
  }
  await Promise.all(pending);
  signal.throwIfAborted();
}

// For a large ZIP entry, stream twice. The first pass validates its CRC
// and names the upload; the second produces only bounded network slices.
// Loose files support random access. Small ZIP entries are inflated once.
async function visitParts(asset, signal, visit) {
  let offset = 0,
    used = 0;
  let buffer = new Uint8Array(CHUNK);
  await asset.extract(async (bytes) => {
    for (let start = 0; start < bytes.length;) {
      const n = Math.min(CHUNK - used, bytes.length - start);
      buffer.set(bytes.subarray(start, start + n), used);
      used += n;
      start += n;
      if (used === CHUNK) {
        await visit(offset, buffer);
        offset += used;
        used = 0;
        buffer = new Uint8Array(CHUNK);
      }
    }
  }, signal);
  if (used) await visit(offset, buffer.subarray(0, used));
}

function readerFor(asset) {
  return asset.extract && asset.size > 4 * CHUNK ? asset.extract : asset.read;
}

function alreadyUploaded(asset, prior) {
  // This is only a local fast skip of an already committed ZIP member.
  // A partial resume or any write always requires the full SHA-256 manifest.
  const cached = fingerprints.get(asset)?.get(readerFor(asset));
  return (
    prior?.complete === true &&
    asset.extract &&
    asset.immutable &&
    asset.size === prior.size &&
    /^[a-f0-9]{8}$/.test(asset.zipCrc32) &&
    asset.zipCrc32 === prior.crc32 &&
    /^[a-f0-9]{64}$/.test(prior.upload) &&
    (!cached || cached.upload === prior.upload)
  );
}

async function transfer(asset, prior, state) {
  const { controller, send, account, report, totals } = state;
  const { signal } = controller;
  const reader = readerFor(asset);
  const stream = reader === asset.extract;
  const cached = fingerprints.get(asset)?.get(reader);
  const blob =
    stream || (cached && prior?.complete && prior.upload === cached.upload)
      ? null
      : await asset.read(signal);
  const size = blob?.size ?? asset.size;
  if (!size || (asset.size && asset.size !== size)) return false;
  const hashes = cached?.hashes ?? [];
  async function hashPart(offset, bytes) {
    hashes.push(await digest(bytes, signal));
    report("核对媒体", bytes.length / 5);
  }
  if (cached) report("核对媒体", size / 5);
  else if (stream) await visitParts(asset, signal, hashPart);
  else {
    for (let offset = 0; offset < size; offset += CHUNK) {
      signal.throwIfAborted();
      await hashPart(
        offset,
        new Uint8Array(await blob.slice(offset, offset + CHUNK).arrayBuffer()),
      );
    }
  }
  const upload = cached?.upload ?? (await digest(hashes.join(""), signal));
  if (!cached && asset.immutable)
    fingerprints.set(asset, new WeakMap([[reader, { hashes, upload }]]));
  const saved = prior?.upload === upload ? prior : null;
  const received = new Set(saved?.received || []);
  const missing = new Set();
  for (let index = 0; index < hashes.length; index++) {
    if (saved?.complete || received.has(index)) {
      totals.resumedParts++;
      report("续传媒体", Math.min(CHUNK, size - index * CHUNK) * 0.8);
    } else missing.add(index);
  }
  if (saved?.complete) {
    totals.skippedFiles++;
    return true;
  }
  let complete = false,
    invalid = false;
  const path =
    "/personal/media/" + account.uid + "/" + asset.post + "/" + asset.slot;
  async function part(offset, data) {
    if (invalid) return;
    const url =
      path +
      "?offset=" +
      offset +
      "&total=" +
      size +
      "&upload=" +
      upload +
      "&part=" +
      hashes[offset / CHUNK];
    try {
      const response = await send(url, data);
      if (response.complete) complete = true;
    } catch (error) {
      // A malformed file does not invalidate other slots in the archive.
      if (![400, 404, 415, 422].includes(error.status)) throw error;
      invalid = true;
    }
    report("上传媒体", data.size * 0.8);
  }
  if (hashes.length === 1) {
    if (missing.size) await part(0, blob);
  } else {
    await concurrent(controller, async (schedule) => {
      if (stream) {
        await visitParts(asset, signal, async (offset, bytes) => {
          if (missing.has(offset / CHUNK))
            await schedule(() => part(offset, new Blob([bytes])));
        });
      } else {
        for (const index of missing) {
          const offset = index * CHUNK;
          await schedule(() =>
            part(offset, blob.slice(offset, offset + CHUNK)),
          );
        }
      }
    });
  }
  return complete && !invalid;
}

// Retain just ranges and checksums between the progress lookup and the
// write. One lookup checks new batches and both of their legacy halves.
async function* textWindows(length, body, signal) {
  let groups = [],
    hashes = [];
  let lastYield = performance.now();
  async function* batches(start, end) {
    signal.throwIfAborted();
    const bytes = encoder.encode(body(start, end));
    const mid = start + Math.min(OLD_ROWS, Math.ceil((end - start) / 2));
    if (bytes.length > CHUNK && end - start > 1) {
      yield* batches(start, mid);
      yield* batches(mid, end);
      return;
    }
    const batch = { start, end, hash: await digest(bytes, signal) };
    const old = [];
    if (end - start > OLD_ROWS) {
      const split = start + OLD_ROWS;
      old.push(
        { start, end: split, hash: await digest(body(start, split), signal) },
        { start: split, end, hash: await digest(body(split, end), signal) },
      );
    }
    yield { batch, old };
  }
  for (let first = 0; first < Math.max(length, 1); first += ROWS) {
    // On HTTP, many short JS digests can otherwise starve pause events.
    if (!globalThis.crypto?.subtle && performance.now() - lastYield >= 16) {
      await delay(0, signal);
      lastYield = performance.now();
    }
    for await (const group of batches(first, Math.min(length, first + ROWS))) {
      if (hashes.length + 1 + group.old.length > CHECK) {
        yield { groups, hashes };
        groups = [];
        hashes = [];
      }
      hashes.push(group.batch.hash, ...group.old.map((row) => row.hash));
      groups.push(group);
    }
  }
  if (groups.length) yield { groups, hashes };
}

export async function sendArchive(
  bundle,
  api,
  progress = () => {},
  signal,
  withMedia = true,
) {
  signal?.throwIfAborted();
  const controller = new AbortController();
  const cancel = () => controller.abort(signal.reason);
  signal?.addEventListener("abort", cancel, { once: true });
  const send = uploader(api, controller.signal);
  const { account } = bundle;
  const entries = latestEntries(bundle.entries);
  const media = withMedia ? bundle.media : [];
  const totals = {
    added: 0,
    updated: 0,
    files: 0,
    failed: 0,
    resumedParts: 0,
    skippedBatches: 0,
    skippedEntries: 0,
    skippedFiles: 0,
  };
  const emit = (label, percent) => progress(label, percent, { ...totals });
  const body = (start, end) =>
    JSON.stringify({ ...account, entries: entries.slice(start, end) });
  const check = (batches, media) =>
    send(
      "/personal/import/progress",
      JSON.stringify({ ...account, batches, media }),
    );
  const textShare = media.length ? 20 : 100;
  const bytes = media.reduce((count, asset) => count + (asset.size || 0), 0);
  let transferred = 0;
  function report(stage, delta) {
    controller.signal.throwIfAborted();
    transferred += delta;
    const count = totals.files + totals.failed;
    emit(
      stage + " " + count + " / " + media.length,
      Math.min(
        99,
        Math.floor(textShare + (80 * transferred) / Math.max(bytes, 1)),
      ),
    );
  }

  try {
    emit("核对导入记录", 0);
    let processed = 0;
    for await (const { groups, hashes } of textWindows(
      entries.length,
      body,
      controller.signal,
    )) {
      const known = new Set((await check(hashes, [])).batches);
      // latestEntries guarantees distinct (kind,id) keys. Independent writes
      // start in source order and may finish in any order.
      await concurrent(controller, async (schedule) => {
        for (const { batch, old } of groups) {
          const useOld =
            !known.has(batch.hash) && old.some((row) => known.has(row.hash));
          for (const { start, end, hash } of useOld ? old : [batch]) {
            await schedule(async () => {
              controller.signal.throwIfAborted();
              const skip = known.has(hash);
              if (skip) {
                totals.skippedBatches++;
                totals.skippedEntries += end - start;
              } else {
                const result = await send("/personal/import", body(start, end));
                totals.added += result.added;
                totals.updated += result.updated;
              }
              processed += end - start;
              emit(
                (skip ? "复用记录 " : "导入记录 ") +
                  processed +
                  " / " +
                  entries.length,
                Math.min(
                  99,
                  Math.floor(
                    textShare * ((processed || 1) / (entries.length || 1)),
                  ),
                ),
              );
            });
          }
        }
      });
    }

    const state = { account, controller, send, report, totals };
    async function file(asset, saved) {
      try {
        if (await transfer(asset, saved, state)) totals.files++;
        else totals.failed++;
      } catch (error) {
        controller.signal.throwIfAborted();
        if (temporary(error) || error.status || error.name === "AbortError")
          throw error;
        totals.failed++;
      }
      report("上传媒体", 0);
    }
    for (let first = 0; first < media.length; first += CHECK) {
      const page = media.slice(first, first + CHECK);
      const status = await check(
        [],
        page.map(({ post, slot }) => ({ post, slot })),
      );
      const slots = new Map(
        (status.media || []).map((item) => [item.post + "/" + item.slot, item]),
      );
      // Report an entire page of completed slots in one render.
      let reused = 0;
      const pending = page.filter((asset) => {
        if (!alreadyUploaded(asset, slots.get(asset.post + "/" + asset.slot)))
          return true;
        totals.files++;
        totals.skippedFiles++;
        totals.resumedParts += Math.ceil(asset.size / CHUNK);
        reused += asset.size;
        return false;
      });
      if (reused) report("复用媒体", reused);
      const run = (asset) =>
        file(asset, slots.get(asset.post + "/" + asset.slot));
      // A video uses all four lanes by itself. Do not inflate four videos
      // at once, even if an archive contains hundreds of large entries.
      for (const asset of pending) if (asset.size > CHUNK) await run(asset);
      await concurrent(controller, async (schedule) => {
        for (const asset of pending)
          if (!(asset.size > CHUNK)) await schedule(() => run(asset));
      });
    }
    controller.signal.throwIfAborted();
    emit("导入完成", 100);
    return totals;
  } catch (error) {
    if (error.status === 413)
      throw new Error(
        "上传超过媒体额度或服务器大小限制，请检查空间或仅导入文字。",
      );
    throw error;
  } finally {
    signal?.removeEventListener("abort", cancel);
  }
}
