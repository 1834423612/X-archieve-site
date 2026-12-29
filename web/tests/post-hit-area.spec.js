import { test, expect } from "./reader-fixture";

const author = { id: "7", name: "林清", handle: "forest", count: 20 };
const image = (id) => ({ id, kind: "image", url: "/api/media/" + id, width: 360, height: 160 });
const posts = Array.from({ length: 20 }, (_, index) => ({
  id: String(100 + index),
  author, kind: "original", text: "林间漫步 " + index + " @bird #鸟",
  media: index === 8 ? [image("1"), image("2")] : [],
}));
posts[8].poll = {
  final: true,
  choices: [{ label: "春天", image: "/api/media/3" }, { label: "夏天" }],
};

test.beforeEach(async ({ page }) => {
  await page.route("**/api/**", (route) => {
    const path = new URL(route.request().url()).pathname;
    if (path.startsWith("/api/media/"))
      return route.fulfill({
        contentType: "image/svg+xml",
        body: '<svg xmlns="http://www.w3.org/2000/svg" width="360" height="160"><rect width="360" height="160" fill="teal"/></svg>',
      });
    const data = {
      "/api/accounts/7": { account: author },
      "/api/accounts": { accounts: [author] },
      "/api/feed": { posts, nextCursor: null },
      "/api/status": { posts: posts.length, accounts: 1, jobs: [], targets: [] },
      "/api/posts/107": { post: posts[7], replies: [], versions: [] },
      "/api/posts/108": { post: posts[8], replies: [], versions: [] },
    };
    return route.fulfill({ json: data[path] || {} });
  });
});

const row = (page) => page.locator('article[data-post-id="108"]');

async function center(page, path) {
  await page.goto(path);
  await row(page).evaluate((el) => el.scrollIntoView({ block: "center" }));
  await expect(row(page)).toBeInViewport();
}

for (const mobile of [false, true]) {
  test.describe(mobile ? "手机触屏" : "桌面鼠标", () => {
    test.use({ hasTouch: mobile, viewport: { width: mobile ? 390 : 1340, height: 880 } });
    for (const path of ["/", "/authors/7"]) {
      test(path + " 多图左侧空白和头像下方首次点击及返回后均可打开同一帖", async ({ page }) => {
        await center(page, path);
        const card = row(page);
        const rail = card.getByRole("group", { name: "帖子媒体" });
        const box = await card.boundingBox();
        const media = await rail.boundingBox();
        for (const [x, y] of [
          [box.x + 35, media.y + 45],
          [box.x + 35, media.y + 45],
          [box.x + 8, media.y + 60],
          [box.x + 35, box.y + 82],
        ]) {
          if (mobile) await page.touchscreen.tap(x, y);
          else await page.mouse.click(x, y);
          await expect(page.locator('#focused-post[data-post-id="108"]')).toBeVisible();
          await page.goBack();
          await expect(rail).toBeInViewport();
          await expect.poll(async () => (await rail.boundingBox()).y).toBeCloseTo(media.y, 0);
        }
      });
    }

    test("纯文字帖左边缘返回后立即重开，多选模式点图侧空白只取消选择", async ({ page }) => {
      await center(page, "/");
      const text = page.locator('article[data-post-id="107"]');
      const rect = await text.boundingBox();
      const click = (x, y) => mobile ? page.touchscreen.tap(x, y) : page.mouse.click(x, y);
      for (const [x, y] of [[8, 28], [8, 28], [35, 57], [59, 28], [13, 30]]) {
        await click(rect.x + x, rect.y + y);
        await expect(page, x + "," + y).toHaveURL(/\/posts\/107$/);
        await expect(page.locator('#focused-post[data-post-id="107"]')).toBeVisible();
        await page.goBack();
        await expect(text).toBeInViewport();
        await expect.poll(async () => (await text.boundingBox()).y).toBeCloseTo(rect.y, 0);
      }
      const card = row(page);
      await card.getByRole("button", { name: "更多帖子操作" }).click();
      await page.getByRole("button", { name: "多选帖子", exact: true }).click();
      await expect(card).toHaveAttribute("data-selected", "true");
      const media = await card.getByRole("group", { name: "帖子媒体" }).boundingBox();
      await click(media.x + 32, media.y + 50);
      await expect(card).toHaveAttribute("data-selected", "false");
      await expect(page).toHaveURL(/\/$/);
    });

    test("媒体与投票缩略图、头像、名称及正文链接保留独立操作", async ({ page }) => {
      await center(page, "/");
      const card = row(page);
      const activate = (target) => mobile ? target.tap() : target.click();
      for (const name of ["查看图片 1", "查看投票配图，春天"]) {
        await activate(card.getByRole("button", { name, exact: true }));
        const viewer = page.getByRole("dialog", { name: "媒体查看器" });
        await expect(viewer).toBeVisible();
        await expect(page).toHaveURL((url) => url.pathname === "/" && url.hash.startsWith("#media-"));
        await activate(viewer.getByRole("button", { name: "关闭媒体" }));
        await expect(page).toHaveURL(/\/$/);
      }
      for (const name of ["查看作者主页", "林清", "@bird"]) {
        await activate(card.getByRole("link", { name, exact: true }));
        await expect(page).toHaveURL(name === "@bird" ? /\/search\?author=bird$/ : /\/authors\/7$/);
        await page.goBack();
        await expect(page).toHaveURL(/\/$/);
        await expect(card).toBeInViewport();
      }
    });
  });
}
