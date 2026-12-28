import { expect, test } from "./reader-fixture";

const authors = Array.from({ length: 39 }, (_, i) => ({
  id: String(i + 1),
  handle: "author" + i,
  name: (i % 2 ? "海边" : "山里") + i,
  count: 40,
}));
const author = authors[0];
const post = (i) => ({
  id: String(i + 100),
  author,
  kind: "original",
  text: "存档记录 " + i,
  createdAt: "2024-08-12T09:00:00Z",
  media: [],
});
const posts = Array.from({ length: 40 }, (_, i) => post(i));
const back = (page) => page.getByRole("link", { name: "返回时间线" });
const primary = (page, name) =>
  page.getByRole("navigation", { name: "主导航" }).getByRole("link", { name });
const top = (page) => page.evaluate(() => window.scrollY);

test("搜索联想支持上下键、退出和触控清空", async ({ page }) => {
  await page.setViewportSize({ width: 390, height: 680 });
  await page.goto("/search");
  const form = page.getByRole("search");
  const input = form.getByRole("searchbox");
  await input.fill("author");
  const profile = form.locator('a[href="/authors/1"]');
  await expect(profile).toBeVisible();
  await input.press("ArrowDown");
  await expect(form.getByRole("link").first()).toBeFocused();
  await page.keyboard.press("ArrowDown");
  await expect(profile).toBeFocused();
  await page.keyboard.press("Escape");
  await expect(input).toBeFocused();
  await expect(profile).not.toBeVisible();
  await expect(input).toHaveValue("author");
  await form.getByRole("button", { name: "清空搜索" }).click();
  await expect(input).toBeFocused();
  await expect(input).toHaveValue("");
  await input.fill("author");
  await input.press("ArrowUp");
  await expect(form.getByRole("link").last()).toBeFocused();
  await page.keyboard.press("Enter");
  await expect(page).toHaveURL(/\/authors\/3$/);
});

test.beforeEach(async ({ page }) => {
  await page.route("**/api/**", (route) => {
    const { pathname, searchParams } = new URL(route.request().url());
    const ok = (json) => route.fulfill({ json });
    if (pathname === "/api/feed")
      return ok(
        searchParams.has("cursor")
          ? { posts: posts.slice(20) }
          : { posts: posts.slice(0, 20), nextCursor: "more" },
      );
    if (pathname === "/api/accounts") return ok({ accounts: authors });
    if (pathname.startsWith("/api/accounts/"))
      return ok({ account: authors[Number(pathname.split("/").at(-1)) - 1] });
    if (pathname.startsWith("/api/posts/"))
      return ok({ post: posts[29], replies: posts.slice(0, 20), versions: [] });
    if (pathname === "/api/crawl") {
      const page = Number(searchParams.get("page"));
      return ok({
        page,
        pages: 3,
        counts: { all: 90, active: 0, paused: 0, done: 90 },
        jobs: Array.from({ length: 30 }, (_, i) => ({
          id: String(page * 100 + i),
          mode: "timeline",
          state: "succeeded",
          target: authors[i].handle,
          author: authors[i],
          provider: "fxembed",
          updatedAt: "2026-01-10T16:00:00Z",
        })),
        targets: [],
        interval: 1,
        pageBudget: 25,
        syncSeconds: 3600,
      });
    }
    return ok({ posts: 40, accounts: 39, targets: [], jobs: [] });
  });
});

test("从队列翻页后切换页面，恢复分类、页码与独立的前进后退记录", async ({
  page,
}) => {
  await page.goto("/crawl");
  const main = page.getByRole("main");
  const done = main.getByRole("button", { name: "已完成", exact: true });
  await done.click();
  await main.getByRole("button", { name: "下一页" }).click();
  await expect(main.getByText("2 / 3")).toBeVisible();
  await page.evaluate(() => scrollTo(0, 960));
  await primary(page, "归档作者").click();
  await expect(main.getByLabel("查找作者")).toBeVisible();
  await primary(page, "抓取管理").click();
  await expect(done).toHaveAttribute("aria-pressed", "true");
  await expect(main.getByText("2 / 3")).toBeVisible();
  await main.getByRole("button", { name: "账号", exact: true }).click();
  await page.goBack();
  await expect(main.getByLabel("查找作者")).toBeVisible();
  await page.goBack();
  await expect(done).toHaveAttribute("aria-pressed", "true");
  await expect(main.getByText("2 / 3")).toBeVisible();
  await expect.poll(() => top(page)).toBe(960);
  await page.goForward();
  await expect(main.getByLabel("查找作者")).toBeVisible();
  await page.goForward();
  await expect(
    main.getByRole("button", { name: "账号", exact: true }),
  ).toHaveAttribute("aria-pressed", "true");
});

test("普通 HTTP 下从资料页返回作者列表，找回筛选和滚动位置", async ({
  page,
}) => {
  await page.addInitScript(() =>
    Object.defineProperty(window, "navigation", { value: undefined }),
  );
  await page.setViewportSize({ width: 360, height: 625 });
  await page.goto("/authors");
  const main = page.getByRole("main");
  const input = main.getByLabel("查找作者");
  await input.fill("海边");
  const link = main.locator('a[href="/authors/26"]').first();
  await link.evaluate((el) => el.scrollIntoView({ block: "center" }));
  const y = await top(page);
  expect(y).toBeGreaterThan(400);
  await link.click();
  await expect(main.getByRole("heading", { name: "海边25" })).toBeVisible();
  await back(page).click();
  await expect(page).toHaveURL("/authors");
  await expect(input).toHaveValue("海边");
  await expect.poll(() => top(page)).toBe(y);
  await expect(link).toBeInViewport();
});

test("搜索深页、作者回复深页、帖子与另一位作者之间逐层返回", async ({
  page,
}) => {
  await page.goto("/search?q=记录");
  const main = page.getByRole("main");
  const card = main.getByRole("article").nth(29);
  const more = main.getByRole("button", { name: "加载更多" });
  await more.click();
  await card.evaluate((el) => el.scrollIntoView({ block: "center" }));
  const y = await top(page);
  await card.getByRole("link", { name: "查看作者主页" }).click();
  await main
    .getByRole("navigation", { name: "作者时间线" })
    .getByRole("link", { name: "回复" })
    .click();
  await expect(page).toHaveURL(/kind=reply/);
  await more.click();
  await card.evaluate((el) => el.scrollIntoView({ block: "center" }));
  const profileY = await top(page);
  await card.click({ position: { x: 5, y: 20 } });
  await expect(page).toHaveURL(/posts\/129/);
  const reply = main.getByRole("article").nth(13);
  await reply.evaluate((el) => el.scrollIntoView({ block: "center" }));
  const postY = await top(page);
  await reply.getByRole("link", { name: "查看作者主页" }).click();
  await expect(page).toHaveURL(/authors\/1$/);
  await back(page).click();
  await expect(page).toHaveURL(/posts\/129/);
  await expect.poll(() => top(page)).toBe(postY);
  await back(page).click();
  await expect(page).toHaveURL(/kind=reply/);
  await expect(main.getByRole("article")).toHaveCount(40);
  await expect.poll(() => top(page)).toBe(profileY);
  await back(page).click();
  await expect(page).toHaveURL(/authors\/1$/);
  await back(page).click();
  await expect(page).toHaveURL(/search\?q=/);
  await expect(main.getByRole("article")).toHaveCount(40);
  await expect.poll(() => top(page)).toBe(y);
});

test("媒体列表显示方式在查看作者并返回后保持", async ({ page }) => {
  await page.goto("/media");
  const main = page.getByRole("main");
  await main.getByRole("button", { name: "切换到列表" }).click();
  const entry = main.getByRole("article").nth(14);
  await entry.evaluate((el) => el.scrollIntoView({ block: "center" }));
  const y = await top(page);
  await entry.getByRole("link", { name: "查看作者主页" }).click();
  await expect(page).toHaveURL(/authors\/1$/);
  await page.goBack();
  await expect(main.getByRole("button", { name: "切换到网格" })).toBeVisible();
  await expect.poll(() => top(page)).toBe(y);
});
