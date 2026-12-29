import assert from "node:assert/strict";
import test from "node:test";
import {
  enterView,
  clearReadingHistory,
  invalidateProfile,
  switchSection,
  readFeed,
  forgetPosts,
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
  clearReadingHistory();
  t.after(clearReadingHistory);
  const location = { pathname: "/", search: "" };
  const globals = {
    crypto,
    history,
    location,
    window: { scrollY: 415, location },
  };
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

test("手动刷新只使对应资料过期，返回时保留滚动与原始资料", (t) => {
  const history = browser(t, {});
  const profile = enterView();
  profile.y = 580;
  const data = { account: { id: "41" } };
  profile.resources.set("/accounts/41", { checked: 1000, data });
  profile.resources.set("/accounts/42", { checked: 1000 });
  profile.resources.set("/accounts", {
    checked: 1000,
    data: { accounts: [data.account] },
  });
  history.state = {};
  enterView();
  invalidateProfile("41");
  assert.deepEqual(profile.resources.get("/accounts/41"), { checked: 0, data });
  assert.deepEqual(profile.resources.get("/accounts"), {
    checked: 0,
    data: { accounts: [data.account] },
  });
  assert.equal(profile.resources.get("/accounts/42").checked, 1000);
  assert.equal(profile.y, 580);
});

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

test("删除同步清除所有访问记录缓存的原帖、转帖副本与嵌入引用，同时保留游标", async (t) => {
  const history = browser(t, {});
  const older = enterView();
  saveFeed("/feed", {
    posts: [
      { id: "12" },
      { id: "13", quoteId: "12", quote: { id: "12", text: "hidden" } },
    ],
    nextCursor: "later",
  });
  history.state = {};
  enterView();
  saveFeed("/feed?owner=5", {
    posts: [{ id: "12", kind: "repost" }, { id: "14" }],
  });
  forgetPosts(["12"]);
  assert.deepEqual(older.extra, {
    posts: [{ id: "13", quoteId: "12", quote: null }],
    nextCursor: "later",
  });
  assert.deepEqual(readFeed("/feed?owner=5").posts, [{ id: "14" }]);
});

test("新动态、首屏、详情的标记同步，删除时清除嵌入数据并保留其他行", (t) => {
  const history = browser(t, {});
  const view = enterView();
  const page = { posts: [{ id: "1" }, { id: "2", quote: { id: "1" } }] };
  const snapshot = { data: page, pending: page };
  view.resources.set("/feed", snapshot);
  const thread = { data: { post: { id: "1" }, replies: [{ id: "2" }] } };
  view.resources.set("/posts/1", thread);
  history.state = {};
  enterView();
  rememberPostMarks("1", { bookmarked: true });
  expectMarked(snapshot.data.posts[0]);
  expectMarked(snapshot.pending.posts[0]);
  expectMarked(thread.data.post);
  forgetPosts(["1"]);
  for (const page of [snapshot.data, snapshot.pending])
    assert.deepEqual(page.posts, [{ id: "2", quote: null }]);
  assert.equal(view.resources.has("/posts/1"), false);
  function expectMarked(post) {
    assert.equal(post.bookmarked, true);
  }
});

test("切换一级导航时复用阅读位置，退出账号后清空", (t) => {
  const history = browser(t, {});
  const router = {
    push(href) {
      history.state = {};
      location.pathname = href;
      location.search = "";
      enterView();
    },
    replace(href) {
      this.push(href);
    },
  };
  enterView();
  switchSection(router, "/authors");
  const authors = enterView();
  authors.y = 372;
  authors.fields.set("query", "writer");
  switchSection(router, "/search");
  switchSection(router, "/authors");
  assert.equal(enterView().y, 372);
  assert.equal(enterView().fields.get("query"), "writer");
  clearReadingHistory();
  assert.equal(enterView().y, 0);
  assert.equal(enterView().fields.size, 0);
});
