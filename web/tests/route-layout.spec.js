import { expect, test } from "@playwright/test";

const author = {
  id: "42",
  name: "Notebook".repeat(6),
  handle: "verylong_handle",
  bio: "归档作者 " + "daily".repeat(18),
  count: 42,
};
const post = {
  id: "100",
  text: "夏日记录",
  author,
  createdAt: "2024-08-12T09:00:00Z",
  kind: "original",
  liked: true,
  bookmarked: true,
  media: [
    { kind: "image", id: "img", url: "/api/media/img", width: 90, height: 90 },
  ],
};
const target = {
  author,
  handle: author.handle,
  state: "waiting",
  source: "fxembed",
};
const job = {
  id: "1234567890123456789",
  author,
  target: author.handle,
  mode: "timeline",
  state: "dead_letter",
  error: "http_404",
  provider: "fxembed",
  endpoint: "fxembed-v2-profile-replies",
  pages: 1,
  attempts: 3,
  maxAttempts: 3,
};
const queue = {
  jobs: [job],
  targets: [target],
  counts: { all: 1, paused: 1, active: 0, done: 0 },
  page: 1,
  pages: 1,
  syncSeconds: 3600,
  interval: 6,
  pageBudget: 25,
};

test.beforeEach(async ({ page }) => {
  await page.route("**/api/**", (route) => {
    const path = new URL(route.request().url()).pathname;
    if (path === "/api/media/img")
      return route.fulfill({
        contentType: "image/svg+xml",
        body: '<svg xmlns="http://www.w3.org/2000/svg" width="90" height="90"/>',
      });
    const responses = {
      "/api/status": {
        accounts: 1,
        posts: 1,
        verifiedMedia: 1,
        discoveredMedia: 1,
        targets: [target],
        jobs: [],
      },
      "/api/accounts": { accounts: [author] },
      "/api/accounts/42": { account: author },
      "/api/accounts/42/exports": { export: null },
      "/api/feed": { total: 1, posts: [post] },
      "/api/posts/100": { post, replies: [], versions: [] },
      "/api/crawl": queue,
      "/api/organize": { rules: [], exclusions: [], duplicates: [] },
    };
    return route.fulfill({
      json: responses[path] || {},
      status: responses[path] ? 200 : 404,
    });
  });
});

for (const width of [320, 390, 680, 1070, 1440]) {
  test(width + "px 下的路由布局、导航断点与设置弹窗", async ({ page }) => {
    await page.setViewportSize({ width, height: 720 });
    const errors = [];
    page.on("pageerror", (e) => errors.push(e.message));
    const main = page.getByRole("main");
    const nav = page.getByRole("navigation", {
      name: width < 680 ? "底部导航" : "主导航",
    });
    const sidebar = page.getByRole("complementary", { name: "发现更多" });
    for (const path of [
      "/",
      "/?following=1",
      "/authors",
      "/authors/42",
      "/authors/42?kind=media",
      "/search",
      "/search?q=book&author=verylong_handle",
      "/crawl",
      "/manage",
      "/posts/100",
      "/bookmarks",
      "/likes",
      "/media",
    ]) {
      await test.step(path, async () => {
        await page.goto(path);
        const ready =
          path === "/authors"
            ? main.getByRole("textbox")
            : path === "/crawl"
              ? main.getByRole("listitem")
              : path === "/manage"
                ? main.getByRole("heading", { name: "账号来源" })
                : main.getByRole("article");
        await expect(ready.first()).toBeVisible();
        await expect(nav).toBeVisible();
        await expect(sidebar).toBeVisible({ visible: width >= 1070 });
        expect
          .soft(
            await page.evaluate(() => document.documentElement.scrollWidth),
            path,
          )
          .toBeLessThanOrEqual(width);
        const box = await main.boundingBox();
        expect
          .soft(box.width, path)
          .toBeGreaterThanOrEqual(Math.min(598, width - 2));
        expect.soft(box.x + box.width, path).toBeLessThanOrEqual(width);
        if (path === "/") {
          await page
            .getByRole("button", { name: "设置", exact: true })
            .first()
            .click();
          const settings = page.getByRole("dialog", { name: "设置" });
          await expect(settings).toBeVisible();
          expect
            .soft(
              await settings.evaluate((el) => el.scrollWidth - el.clientWidth),
            )
            .toBe(0);
          await page.keyboard.press("Escape");
          await expect(settings).toBeHidden();
        }
      });
    }
    expect(errors).toEqual([]);
  });
}
