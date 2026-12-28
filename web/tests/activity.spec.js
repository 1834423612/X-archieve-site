import { expect, test } from "./reader-fixture";

const author = { id: "5", name: "松林", handle: "forest", count: 75 };
const post = (id) => ({
  id: String(id),
  author,
  kind: "original",
  text: "阅读轨迹 " + id,
  createdAt: "2024-08-12T09:00:00Z",
  media: [],
});

test.beforeEach(async ({ page }) => {
  await page.route("**/api/**", (route) => {
    const { pathname } = new URL(route.request().url());
    const ok = (json) => route.fulfill({ json });
    if (pathname === "/api/feed")
      return ok({ posts: Array.from({ length: 32 }, (_, i) => post(i + 1)) });
    if (pathname === "/api/accounts/5") return ok({ account: author });
    if (pathname === "/api/accounts") return ok({ accounts: [author] });
    if (pathname.startsWith("/api/posts/"))
      return ok({ post: post(18), replies: [], versions: [] });
    if (pathname === "/api/exports") return ok({ exports: [], counts: {} });
    if (pathname === "/api/crawl")
      return ok({
        page: 1,
        pages: 1,
        counts: { all: 0, active: 0, paused: 0, done: 0 },
        jobs: [],
        targets: [],
        interval: 1,
        pageBudget: 25,
        syncSeconds: 3600,
      });
    return ok({ posts: 30, accounts: 1, targets: [], jobs: [] });
  });
});

for (const width of [390, 1280]) {
  test(
    width + " 资料页主栏→转帖→回复→帖子，逐层退出跳过转帖，保留主栏位置",
    async ({ page }) => {
      await page.setViewportSize({ width, height: 720 });
      await page.goto("/authors");
      await page.locator('main a[href="/authors/5"]').first().click();
      const tabs = page.getByRole("navigation", { name: "作者时间线" });
      const tab = (name) => tabs.getByRole("link", { name, exact: true });
      const back = page.getByRole("link", { name: "返回时间线" });
      await expect(tab("帖子")).toHaveAttribute("aria-current", "page");
      const length = await page.evaluate(() => history.length);
      await tab("转帖").click();
      await expect(page).toHaveURL(/kind=repost/);
      await tab("回复").click();
      await expect(page).toHaveURL(/kind=reply/);
      expect(await page.evaluate(() => history.length)).toBe(length + 1);
      const row = page.locator('article[data-post-id="18"]');
      await row.evaluate((el) => el.scrollIntoView({ block: "center" }));
      const before = await page.evaluate(() => scrollY);
      await row.click({ position: { x: 6, y: 10 } });
      await expect(page).toHaveURL(/posts\/18$/);
      await back.click();
      await expect(tab("回复")).toHaveAttribute("aria-current", "page");
      await expect.poll(() => page.evaluate(() => scrollY)).toBe(before);
      await page.goBack();
      await expect(tab("帖子")).toHaveAttribute("aria-current", "page");
      await back.click();
      await expect(page).toHaveURL(/\/authors$/);
    },
  );
}

test("显式切回资料主栏消耗次级层，返回不会反弹到回复", async ({ page }) => {
  await page.goto("/authors");
  await page.locator('main a[href="/authors/5"]').first().click();
  const tabs = page.getByRole("navigation", { name: "作者时间线" });
  await tabs.getByRole("link", { name: "回复" }).click();
  await expect(page).toHaveURL(/kind=reply/);
  await tabs.getByRole("link", { name: "帖子" }).click();
  await expect(page).toHaveURL(/authors\/5(\?kind=original)?$/);
  await page.goBack();
  await expect(page).toHaveURL(/\/authors$/);
});

test("多次改变搜索条件只留一个结果层", async ({ page }) => {
  await page.setViewportSize({ width: 390, height: 720 });
  await page.goto("/search");
  const input = page.getByRole("searchbox").first();
  for (const term of ["a", "b", "c"]) {
    await input.fill(term);
    await input.press("Enter");
    await expect(page).toHaveURL(new RegExp("q=" + term));
  }
  await page.goBack();
  await expect(page).toHaveURL(/\/search$/);
});

test("抓取分类与离线包分类也只留一层，前进可重新看到最后一个分类", async ({
  page,
}) => {
  await page.goto("/crawl");
  const main = page.getByRole("main");
  const queueTab = (name) => main.getByRole("button", { name, exact: true });
  await queueTab("已完成").click();
  await queueTab("账号").click();
  await expect(queueTab("账号")).toHaveAttribute("aria-pressed", "true");
  await page.goBack();
  await expect(queueTab("全部")).toHaveAttribute("aria-pressed", "true");
  await page.goForward();
  await expect(queueTab("账号")).toHaveAttribute("aria-pressed", "true");
  await page.goto("/exports");
  const tabs = page
    .getByRole("navigation", { name: "离线包分类" })
    .getByRole("button");
  await tabs.nth(2).click();
  await tabs.nth(1).click();
  await page.goBack();
  await expect(tabs.first()).toHaveAttribute("aria-current", "page");
});

test("主页切换底栏入口，队列边缘手势先退到全部，再回原时间线", async ({
  page,
}) => {
  await page.setViewportSize({ width: 390, height: 780 });
  await page.goto("/");
  const nav = page.getByRole("navigation", { name: "底部导航" });
  await expect(page.locator("main article")).toHaveCount(32);
  await page.evaluate(() => scrollTo(0, 840));
  await expect.poll(() => page.evaluate(() => scrollY)).toBe(840);
  await nav.getByRole("link", { name: "归档作者" }).click();
  await expect(page).toHaveURL(/\/authors$/);
  await nav.getByRole("link", { name: "抓取管理" }).click();
  await expect(page).toHaveURL(/\/crawl$/);
  const queue = page.getByRole("group", { name: "筛选抓取任务" });
  await queue.getByRole("button", { name: "已完成" }).click();
  const layer = page.locator("[data-reading-layer]");
  async function slide() {
    await layer.evaluate((el) => {
      for (const [type, x] of [
        ["touchstart", 7],
        ["touchmove", 180],
        ["touchend", 180],
      ]) {
        const touch = new Touch({
          target: el,
          identifier: 1,
          clientX: x,
          clientY: 480,
        });
        el.dispatchEvent(
          new TouchEvent(type, {
            cancelable: true,
            bubbles: true,
            touches: type === "touchend" ? [] : [touch],
            changedTouches: [touch],
          }),
        );
      }
    });
  }
  await slide();
  await expect(queue.getByRole("button", { name: "全部" })).toHaveAttribute(
    "aria-pressed",
    "true",
  );
  await expect.poll(async () => (await layer.boundingBox()).x).toBe(0);
  await slide();
  await expect(page).toHaveURL(/\/\?collection=all$/);
  await expect.poll(() => page.evaluate(() => scrollY)).toBe(840);
});
