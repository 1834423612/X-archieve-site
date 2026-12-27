import assert from "node:assert/strict";
import test from "node:test";
import {
  enterView,
  readFeed,
  rememberPostMarks,
  saveFeed,
  hasPreviousView,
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
  const original = enterView();
  saveFeed("/feed", extra);
  const first = history.state;
  assert.ok(first.archiveView);
  assert.equal(first.next, "preserved");
  assert.equal(hasPreviousView(), false);
  assert.deepEqual(readFeed("/feed"), extra);
  assert.equal(readFeed("/feed?kind=reply"), null);
  history.state = { next: "new" };
  const child = enterView();
  saveFeed("/feed", { posts: [{ id: "104" }] });
  assert.equal(hasPreviousView(), true);
  assert.notEqual(history.state.archiveView, first.archiveView);
  rememberPostMarks("103", { liked: true });
  history.state = first;
  assert.equal(enterView(), original);
  assert.equal(hasPreviousView(), false);
  assert.deepEqual(readFeed("/feed").posts, [{ id: "103", liked: true }]);
  assert.equal(child.extra.posts[0].id, "104");
  assert.equal(JSON.stringify(history.state).includes("page-3"), false);
});

test("安全上下文保留浏览器生成的历史标识", (t) => {
  const history = browser(t, { randomUUID: () => "browser-uuid" });
  const visit = enterView();
  assert.equal(history.state.archiveView, "browser-uuid");
  assert.equal(visit, enterView());
});
