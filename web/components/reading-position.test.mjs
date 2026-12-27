import assert from "node:assert/strict";
import test from "node:test";
import {
  cameFromFeed,
  rememberFeed,
  returnPosition,
} from "./reading-position.js";

function browser(t, crypto) {
  const history = {
    state: { next: "preserved" },
    replaceState(state) {
      this.state = state;
    },
  };
  const globals = { crypto, history, window: { scrollY: 415 } };
  for (const [key, value] of Object.entries(globals)) {
    const original = Object.getOwnPropertyDescriptor(globalThis, key);
    Object.defineProperty(globalThis, key, { configurable: true, value });
    t.after(() => {
      if (original) Object.defineProperty(globalThis, key, original);
      else delete globalThis[key];
    });
  }
  return history;
}

test("普通 HTTP 缺少 randomUUID 时仍可进入帖子并恢复分页和滚动位置", (t) => {
  const history = browser(t, {});
  t.mock.method(Date, "now", () => 1700000000000);
  const extra = { posts: [{ id: "103" }], nextCursor: "page-3" };
  rememberFeed("/feed", "103", extra);
  const first = history.state;
  assert.ok(first.archiveFeed);
  assert.equal(first.next, "preserved");
  assert.deepEqual(returnPosition("/feed"), {
    key: first.archiveFeed,
    endpoint: "/feed",
    postId: "103",
    extra,
    y: 415,
  });
  assert.equal(cameFromFeed("103"), true);
  assert.equal(returnPosition("/feed?kind=reply"), null);

  rememberFeed("/feed", "104", null);
  assert.notEqual(history.state.archiveFeed, first.archiveFeed);
  assert.equal(cameFromFeed("103"), false);
  history.state = first;
  assert.equal(returnPosition("/feed"), null);
});

test("安全上下文保留浏览器生成的历史标识", (t) => {
  const history = browser(t, { randomUUID: () => "browser-uuid" });
  rememberFeed("/feed", "205", null);
  assert.equal(history.state.archiveFeed, "browser-uuid");
  assert.equal(returnPosition("/feed").postId, "205");
});
