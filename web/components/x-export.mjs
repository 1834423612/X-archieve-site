// Parse allowlisted data files locally. Never execute archive scripts or send
// the original ZIP, direct messages, contact details or account credentials.
const MB = 1024 * 1024;
export { sendArchive } from "./archive-transfer.mjs";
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
      const extract = async (consume, active) => {
        active?.throwIfAborted();
        if (entry.encrypted) throw new Error("请先解密压缩包。");
        let size = 0;
        await entry.getData(
          new WritableStream({
            write(bytes) {
              active?.throwIfAborted();
              size += bytes.length;
              if (size > entry.uncompressedSize)
                throw new Error("导出文件大小异常。");
              return consume(bytes);
            },
          }),
          { signal: active, checkSignature: true, useWebWorkers: false },
        );
        active?.throwIfAborted();
        if (size !== entry.uncompressedSize)
          throw new Error("导出文件不完整。");
      };
      files.push({
        name: entry.filename,
        size: entry.uncompressedSize,
        zipCrc32:
          !entry.encrypted && Number.isInteger(entry.signature)
            ? (entry.signature >>> 0).toString(16).padStart(8, "0")
            : null,
        immutable: file instanceof Blob,
        extract,
        async read(active = signal) {
          const chunks = [];
          await extract((bytes) => {
            chunks.push(bytes);
          }, active);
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
          immutable: file instanceof Blob,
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
      const source = await (await file.read(signal)).text();
      signal?.throwIfAborted();
      const rows = records(source, name);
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
      signal?.throwIfAborted();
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
