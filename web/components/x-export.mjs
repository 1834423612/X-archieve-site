// Parse allowlisted data files locally. Never execute archive scripts or send
// the original ZIP, direct messages, contact details or account credentials.
const MB = 1024 * 1024;
const CHUNK = 4 * MB;
const ID = /^[1-9]\d{0,19}$/;
const dataFile =
  /^(account|tweets?|likes?|bookmarks?)(?:-part\d+)?\.(?:js|json)$/i;
const mediaFile =
  /(?:^|\/)tweets?_media\/([1-9]\d{0,19})-[^/]+\.(jpe?g|png|gif|webp|mp4)$/i;

function records(source, name) {
  // A YTD assignment is JSON with a fixed prefix. No expression is allowed.
  const text = source
    .trim()
    .replace(/^window\.YTD\.[a-zA-Z_]+\.(?:part\d+)\s*=\s*/, "")
    .replace(/;\s*$/, "");
  try {
    const result = JSON.parse(text);
    if (Array.isArray(result)) return result;
  } catch {
    /* give a filename, never expose raw account data */
  }
  throw new Error(name + " 不是有效的 X 导出数据。");
}

function numericId(value) {
  if (typeof value === "number" && !Number.isSafeInteger(value)) return null;
  return ID.test(String(value)) ? String(value) : null;
}

function entryOf(row, kind) {
  const body = row?.[kind === "post" ? "tweet" : kind];
  const id = numericId(body?.id_str ?? body?.tweetId ?? body?.id);
  if (!id) return null;
  const text = body.full_text ?? body.fullText ?? body.text ?? "";
  const date = new Date(body.created_at || body.createdAt || "");
  if (typeof text !== "string" || text.length > 32768) return null;
  return {
    kind,
    id,
    text,
    createdAt: Number.isFinite(+date) ? date.toISOString() : null,
  };
}

async function zipEntries(file, signal) {
  const { ZipReader, BlobReader } =
    await import("@zip.js/zip.js/index-native.js");
  const reader = new ZipReader(new BlobReader(file), { useWebWorkers: false });
  try {
    const files = [];
    for await (const entry of reader.getEntriesGenerator({ signal })) {
      if (entry.directory) continue;
      if (files.length >= 300000)
        throw new Error("压缩包文件过多，请解压后选择数据文件。");
      files.push({
        name: entry.filename,
        size: entry.uncompressedSize,
        async read() {
          if (entry.encrypted) throw new Error("请先解密压缩包。");
          const chunks = [];
          let size = 0;
          await entry.getData(
            new WritableStream({
              write(bytes) {
                size += bytes.length;
                if (size > entry.uncompressedSize)
                  throw new Error("导出文件大小异常。");
                chunks.push(bytes);
              },
            }),
            { signal, checkSignature: true, useWebWorkers: false },
          );
          return new Blob(chunks);
        },
      });
    }
    return { files, close: () => reader.close() };
  } catch (error) {
    await reader.close();
    throw error;
  }
}

export async function inspectArchive(input, signal) {
  const selection = Array.from(input);
  const zipped = selection.some((file) => /\.zip$/i.test(file.name));
  if (zipped && selection.length !== 1)
    throw new Error("请一次选择一个完整 ZIP。");
  const { files, close } = zipped
    ? await zipEntries(selection[0], signal)
    : {
        files: selection.map((file) => ({
          name: file.webkitRelativePath || file.name,
          size: file.size,
          read: async () => file,
        })),
        close: async () => {},
      };
  try {
    const entries = [],
      assets = [],
      media = [],
      slots = new Map();
    let account,
      skipped = 0,
      dataBytes = 0;
    for (const file of files) {
      signal?.throwIfAborted();
      if (file.name.includes("\\") || /(?:^|\/)\.\.(?:\/|$)/.test(file.name))
        continue;
      const match = file.name.match(mediaFile);
      if (match) {
        assets.push({ ...file, post: match[1] });
        continue;
      }
      const name = file.name.split("/").at(-1);
      const type = name.match(dataFile)?.[1]?.toLowerCase();
      if (
        !type ||
        (file.name.includes("/") && !/(?:^|\/)data\/[^/]+$/.test(file.name))
      )
        continue;
      dataBytes += file.size;
      if (dataBytes > 256 * MB || file.size > 128 * MB)
        throw new Error(
          "文本数据过大，请解压后将 account.js 和分卷文件分批导入。",
        );
      const rows = records(await (await file.read()).text(), name);
      if (type === "account") {
        if (account || rows.length !== 1)
          throw new Error("请一次只导入一个 X 账号。");
        const owner = rows[0]?.account;
        const uid = numericId(owner?.accountId);
        const handle = owner?.username;
        if (
          !uid ||
          typeof handle !== "string" ||
          !/^[A-Za-z0-9_]{1,15}$/.test(handle)
        )
          throw new Error("无法识别 account.js 的账号信息。");
        account = {
          uid,
          handle,
          name: String(owner.accountDisplayName || handle).slice(0, 100),
        };
      } else {
        const kind = type.startsWith("tweet")
          ? "post"
          : type.startsWith("like")
            ? "like"
            : "bookmark";
        for (const row of rows) {
          const item = entryOf(row, kind);
          if (item) entries.push(item);
          else skipped++;
        }
      }
    }
    if (!account)
      throw new Error("请同时选择导出包 data 目录中的 account.js。");
    const posts = new Set(
      entries.filter((e) => e.kind === "post").map((e) => e.id),
    );
    for (const asset of assets) {
      if (!posts.has(asset.post)) continue;
      const slot = slots.get(asset.post) || 0;
      if (slot >= 4 || asset.size > 512 * MB || !asset.size) {
        skipped++;
        continue;
      }
      slots.set(asset.post, slot + 1);
      media.push({ ...asset, slot });
    }
    return { account, entries, media, skipped, close };
  } catch (error) {
    await close();
    throw error;
  }
}

export async function sendArchive(
  bundle,
  api,
  progress = () => {},
  signal,
  withMedia = true,
) {
  const { account, entries, media } = bundle;
  let added = 0,
    updated = 0,
    files = 0,
    failed = 0;
  // 100 maximum-length UTF-8 entries still fit under the proxy's 20 MiB cap.
  for (let i = 0; i < Math.max(entries.length, 1); i += 100) {
    signal?.throwIfAborted();
    const rows = entries.slice(i, i + 100);
    progress(
      "导入记录 " + Math.min(i + 100, entries.length) + " / " + entries.length,
    );
    const result = await api("/personal/import", {
      method: "POST",
      body: JSON.stringify({ ...account, entries: rows }),
      signal,
    });
    added += result.added;
    updated += result.updated;
  }
  if (withMedia)
    for (const asset of media) {
      signal?.throwIfAborted();
      try {
        const blob = await asset.read();
        let response;
        for (let i = 0; i < blob.size; i += CHUNK) {
          signal?.throwIfAborted();
          progress(
            "上传媒体 " +
              (files + failed + 1) +
              " / " +
              media.length +
              " · " +
              Math.round((100 * i) / blob.size) +
              "%",
          );
          const path =
            "/personal/media/" +
            account.uid +
            "/" +
            asset.post +
            "/" +
            asset.slot;
          response = await api(path + "?offset=" + i + "&total=" + blob.size, {
            method: "POST",
            headers: { "Content-Type": "application/octet-stream" },
            body: blob.slice(i, i + CHUNK),
            signal,
          });
        }
        if (response?.complete) files++;
        else failed++;
      } catch (err) {
        if (err.status === 413)
          throw new Error(
            "上传超过媒体额度或服务器大小限制，请检查空间或仅导入文字。",
          );
        if (
          signal?.aborted ||
          err instanceof TypeError ||
          [401, 403, 429].includes(err.status) ||
          err.status >= 500
        )
          throw err;
        failed++;
      }
    }
  return { added, updated, files, failed };
}
