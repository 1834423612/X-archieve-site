import { test } from "node:test";
import assert from "node:assert/strict";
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
  await sendArchive(archive, async (_, options) => {
    const n = JSON.parse(options.body).entries.length;
    sizes.push(n);
    return { added: n, updated: 0 };
  });
  assert.equal(
    sizes.reduce((a, b) => a + b),
    210,
  );
  assert.ok(sizes.every((n) => n <= 200));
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
  for (const status of [401, 403, 413, 429, 503]) {
    let sends = 0;
    const file = { read: async () => new Blob(["a"]) };
    const send = async (path) => {
      if (path === "/personal/import") return { added: 0, updated: 0 };
      sends++;
      throw Object.assign(new Error("cannot upload"), { status });
    };
    await assert.rejects(
      sendArchive(
        { account: { uid: "1" }, entries: [], media: [file, file] },
        send,
      ),
    );
    assert.equal(sends, 1);
  }
});
