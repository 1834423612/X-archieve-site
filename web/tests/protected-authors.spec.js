import { expect, test } from "./reader-fixture";
import { join } from "node:path";

const author = {
  id: "10",
  name: "青山与白云".repeat(5),
  handle: "mountain",
  protected: true,
  remoteState: "protected",
  count: 1,
};
const publicAuthor = {
  id: "20",
  name: "公开账号",
  handle: "open",
  protected: false,
  remoteState: "login_required",
};
const quoted = {
  author,
  id: "11",
  kind: "original",
  text: "归档的引用",
  media: [],
  createdAt: "2025-07-01T12:00:00Z",
};
const repost = {
  ...quoted,
  id: "22",
  text: "原作者",
  author: publicAuthor,
  owner: author,
  kind: "repost",
  quoteId: "11",
  quote: quoted,
};
const locks = '[role="img"][aria-label="受保护账号"]';

test("离线读本的作者和转帖人沿用同一受保护标记", async ({ page }) => {
  await page.setContent(`
    <h1 id="title"></h1>
    <input id="query"/><select id="collection"></select>
    <div id="feed"></div><span id="count"></span><a id="back"></a><button id="more"></button>
  `);
  await page.evaluate(
    (rows) => {
      window.archiveEvents = rows;
      window.archiveTitle = "离线作者";
    },
    [quoted, repost],
  );
  await page.addScriptTag({
    path: join(__dirname, "../offline/reader.js"),
  });
  await expect(
    page.locator("article header").first().locator(locks),
  ).toHaveCount(1);
  await expect(
    page.locator("article header").nth(1).locator(locks),
  ).toHaveCount(0);
  await expect(page.locator("article").nth(1).locator(locks)).toHaveCount(1);
});

test.beforeEach(async ({ page }) => {
  await page.route("**/api/**", (route) => {
    const path = new URL(route.request().url()).pathname;
    const result = {
      "/api/status": {
        targets: [],
        jobs: [],
        posts: 2,
        accounts: 2,
        verifiedMedia: 0,
        discoveredMedia: 0,
      },
      "/api/accounts": { accounts: [author, publicAuthor] },
      "/api/accounts/10": { account: author },
      "/api/accounts/10/exports": { export: null },
      "/api/feed": { posts: [quoted, repost], nextCursor: null, total: 2 },
      "/api/posts/11": { post: quoted, replies: [], versions: [] },
    }[path];
    return route.fulfill(result ? { json: result } : { status: 404 });
  });
});

for (const width of [360, 1440]) {
  test(
    "姓名旁显示受保护标记，普通账号没有标记，宽度 " + width,
    async ({ page }) => {
      await page.setViewportSize({ width, height: 820 });
      await page.goto("/authors");
      const main = page.getByRole("main");
      const locked = main.locator('a[href="/authors/10"]').first();
      await expect(locked.locator(locks)).toBeVisible();
      const open = main.locator('a[href="/authors/20"]').first();
      await expect(open).toBeVisible();
      await expect(open.locator(locks)).toHaveCount(0);
      await expect(main.getByText("原账号已设为私密")).toHaveCount(0);
      await page.goto("/authors/10");
      await expect(main.locator("h1").locator(locks)).toBeVisible();
      const original = main.locator("article").first();
      const button = original.getByRole("button", { name: /作者资料/ });
      await expect(button).toHaveAccessibleName(/受保护账号/);
      const icon = button.locator(locks);
      await expect(icon.locator("svg")).toBeVisible();
      const bounds = await button.boundingBox();
      const badge = await icon.boundingBox();
      expect(badge.x + badge.width).toBeLessThanOrEqual(
        bounds.x + bounds.width + 1,
      );
      const reposted = main.locator("article").nth(1);
      await expect(
        reposted.locator('a[href="/authors/10"]').locator(locks),
      ).toBeVisible();
      await expect(
        reposted.getByLabel("查看引用的帖子").locator(locks),
      ).toBeVisible();
      await expect(
        reposted.getByRole("button", { name: /作者资料/ }).locator(locks),
      ).toHaveCount(0);
      await button.click();
      await expect(
        page.getByRole("dialog").locator("h3").locator(locks),
      ).toBeVisible();
      expect(
        await page.evaluate(() => document.documentElement.scrollWidth),
      ).toBeLessThanOrEqual(width);
    },
  );
}
