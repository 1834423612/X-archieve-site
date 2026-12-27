import { expect, test } from "@playwright/test";

test("抓取时的互动计数与本站喜欢互相独立", async ({ page }) => {
  const post = {
    id: "88",
    kind: "original",
    text: "原始快照",
    author: { id: "7", name: "作者", handle: "writer" },
    media: [],
    metrics: { replies: 2, reposts: 3, likes: 71, views: 4321, bookmarks: 0 },
  };
  await page.route("**/api/**", async (r) => {
    const url = new URL(r.request().url());
    if (url.pathname === "/api/feed")
      return r.fulfill({ json: { posts: [post], total: 1 } });
    if (url.pathname === "/api/accounts")
      return r.fulfill({ json: { accounts: [post.author] } });
    if (url.pathname === "/api/status")
      return r.fulfill({
        json: {
          posts: 1,
          accounts: 1,
          verifiedMedia: 0,
          discoveredMedia: 0,
          jobs: [],
          targets: [],
        },
      });
    if (url.pathname === "/api/posts/88/marks") {
      expect(r.request().postDataJSON()).toEqual({ liked: true });
      post.liked = true;
      return r.fulfill({ json: { ok: true } });
    }
    return r.fulfill({ status: 404, json: { error: "unknown" } });
  });
  await page.goto("/");
  const row = page.getByRole("article");
  await expect(row.getByText("71", { exact: true })).toBeVisible();
  await row.getByRole("button", { name: "喜欢这条帖子" }).click();
  await expect(row.getByRole("button", { name: "取消喜欢" })).toHaveAttribute(
    "aria-pressed",
    "true",
  );
  await expect(row.getByText("71", { exact: true })).toBeVisible();
  await expect(row.getByText("4,321", { exact: true })).toBeVisible();
  await page.setViewportSize({ width: 320, height: 780 });
  expect(await page.evaluate(() => document.documentElement.scrollWidth)).toBe(
    320,
  );
});

test("滚到末尾自动翻页，帖子菜单能再次排队并保留旧快照", async ({ page }) => {
  const posts = Array.from({ length: 32 }, (_, i) => ({
    id: String(5000 + i),
    eventId: String(i),
    kind: "original",
    text: "归档内容 " + i,
    author: { id: "27", name: "作者", handle: "writer" },
    media: [],
  }));
  const requests = [];
  const errors = [];
  page.on("pageerror", (e) => errors.push(e.message));
  await page.route("**/api/**", async (route) => {
    const u = new URL(route.request().url());
    if (u.pathname === "/api/feed") {
      const next = u.searchParams.get("cursor") === "tail";
      return route.fulfill({
        json: {
          posts: next ? posts.slice(30) : posts.slice(0, 30),
          total: 32,
          nextCursor: next ? null : "tail",
        },
      });
    }
    if (u.pathname === "/api/crawl") {
      requests.push(route.request().postDataJSON());
      return route.fulfill({
        status: 202,
        json: { queued: 1, added: 0, duplicates: 0, excluded: 0 },
      });
    }
    if (u.pathname === "/api/status")
      return route.fulfill({
        json: {
          posts: 32,
          accounts: 1,
          verifiedMedia: 0,
          discoveredMedia: 0,
          jobs: [],
          targets: [],
        },
      });
    return route.fulfill({ json: { accounts: [] } });
  });
  await page.goto("/");
  await expect(page.getByRole("article")).toHaveCount(30);
  await page.mouse.move(700, 603);
  await page.mouse.wheel(0, 4000);
  await expect(page.getByRole("article")).toHaveCount(32);
  const entry = page.getByRole("article").last();
  await entry.getByRole("button", { name: "更多帖子操作" }).click();
  const menu = page.getByRole("dialog", { name: "帖子操作" });
  await menu.getByRole("button", { name: "更新归档快照" }).click();
  await expect(menu.getByRole("status")).toContainText("已加入抓取队列");
  await page.keyboard.press("Escape");
  expect(requests).toEqual([
    { text: "https://x.com/i/web/status/5031", refresh: true },
  ]);
  await expect(entry).toContainText("归档内容 31");
  expect(errors).toEqual([]);
});
