import assert from "node:assert/strict";
import test from "node:test";
import { anchorRequest, canVerifyAuthor } from "./crawl-anchor.mjs";

const job = {
  target: "folio",
  mode: "timeline",
  provider: "fxembed",
  state: "paused",
  pages: 0,
  error: "http_404",
};

test("初次查找账号失败时允许用帖子重试，保留已有断点和限流", () => {
  assert.equal(canVerifyAuthor(job), true);
  assert.equal(canVerifyAuthor({ ...job, error: "profile_unconfirmed" }), true);
  assert.equal(canVerifyAuthor({ ...job, error: "profile_suspended" }), true);
  assert.equal(
    canVerifyAuthor({ ...job, error: "http_500", state: "dead_letter" }),
    true,
  );
  for (const changes of [
    { state: "ready" },
    { mode: "status" },
    { mode: "window" },
    { provider: "twitterapi" },
    { pages: 1 },
    { error: "http_429" },
    { error: "http_403" },
    { error: "manual_pause" },
    { error: "profile_suspended", pages: 1 },
    { error: "profile_suspended", recoveryRoute: "media" },
    { error: "post_suspended", mode: "status" },
  ])
    assert.equal(canVerifyAuthor({ ...job, ...changes }), false);
});

test("只提交指定账号和精确帖子 ID，舍弃分享参数和媒体序号", () => {
  const id = "2125830110867837229";
  for (const url of [
    "https://x.com/FolIO/status/" + id + "?s=19&x=foo",
    "https://mobile.twitter.com/folio/status/" + id + "/photo/1",
    "https://www.x.com/i/web/status/" + id + "/video/2#clip",
    "https://x.com/i/status/" + id,
  ])
    assert.deepEqual(anchorRequest(job.target, url), {
      text: "@folio",
      anchorPostId: id,
    });
});

test("拒绝其他账号、非帖子链接和伪造域名", () => {
  for (const value of [
    "https://x.com/other/status/101",
    "https://x.com/folio",
    "https://x.com/folio/status/0",
    "https://x.com/folio/status/111/videos",
    "https://x.com/folio/status/123\n@someone",
    "https://x.com@other.com/folio/status/123",
    "http://x.com/folio/status/123",
  ])
    assert.throws(() => anchorRequest(job.target, value), /@folio/);
});
