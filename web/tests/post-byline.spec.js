import { expect, test } from "@playwright/test";

const medium = "晴空下的飞鸟（野外笔记）";
const long = "城市历史与自然研究".repeat(12);
const author = { id: "17", name: medium, handle: "longreadernotes" };
const one = {
  id: "124", text: "作者名称测试", author, media: [], kind: "original",
  createdAt: "2025-04-01T13:05:00Z",
};
const two = {
  ...one,
  id: "125",
  author: {
    ...author, id: "18", name: long, protected: true,
    profile: { verification: { verified: true } },
  },
  metrics: { views: 12345678 },
};

async function archive(page, role) {
  await page.route("**/api/**", (route) => {
    const { pathname } = new URL(route.request().url());
    const ok = (json) => route.fulfill({ json });
    if (pathname === "/api/auth/session")
      return ok({ user: { id: 1, role, username: "keeper" } });
    if (pathname === "/api/accounts") return ok({ accounts: [author, two.author] });
    if (pathname === "/api/feed") return ok({ posts: [one, two], nextCursor: null });
    if (pathname.startsWith("/api/posts/"))
      return ok({
        post: pathname.endsWith("/124") ? one : two, replies: [], versions: [],
      });
    return ok({ accounts: 2, posts: 2, targets: [], jobs: [] });
  });
}

for (const role of ["admin", "user"]) {
  test("昵称随右侧实际按钮占位伸缩，保留认证和保护标识 " + role, async ({ page }) => {
    await archive(page, role);
    await page.setViewportSize({ width: 390, height: 810 });
    await page.goto("/posts/124");
    const detail = page.locator("#focused-post > header");
    const name = detail.getByRole("link", { name: medium });
    await expect(name).toBeVisible();
    expect(await name.evaluate((el) => el.scrollWidth <= el.clientWidth + 1)).toBe(true);

    for (const path of ["/posts/125", "/"]) {
      await page.goto(path);
      const row = page.locator('article[data-post-id="125"] header').first();
      const nickname = row.getByRole("link", { name: new RegExp(long) });
      const tools = row.getByRole("button", {
        name: role === "admin" ? "删除这条帖子" : "更多帖子操作",
      });
      await expect(nickname).toBeVisible();
      for (const width of [320, 390, 470, 1300]) {
        await page.setViewportSize({ width, height: 810 });
        await expect(row.getByRole("link", { name: "@" + author.handle })).toBeVisible();
        const box = await nickname.boundingBox();
        const right = box.x + box.width;
        const gap = (await tools.boundingBox()).x - right;
        expect(gap).toBeGreaterThanOrEqual(0);
        expect(gap).toBeLessThanOrEqual(12);
        for (const label of ["认证账号", "受保护账号"]) {
          const badge = await nickname.getByRole("img", { name: label }).boundingBox();
          expect(badge.x + badge.width).toBeLessThanOrEqual(right + 1);
        }
        expect(await page.evaluate(() => document.documentElement.scrollWidth)).toBe(width);
      }
    }
  });
}

test("主页只在底栏展示浏览量，缺少浏览量时保留五项，详情只显示一次", async ({ page }) => {
  await archive(page, "user");
  await page.goto("/");
  const row = page.locator('article[data-post-id="125"]');
  const chart = row.getByTitle("抓取时的浏览量", { exact: true });
  await expect(chart).toHaveCount(1);
  await expect(row.locator("footer").getByTitle("抓取时的浏览量")).toBeVisible();
  await page.setViewportSize({ width: 390, height: 810 });
  const count = chart.getByTitle("抓取时的浏览数 12,345,678");
  await expect(count).toBeVisible();
  expect(await count.evaluate((el) => el.scrollWidth <= el.clientWidth + 1)).toBe(true);
  const plain = page.locator('article[data-post-id="124"] footer');
  await expect(plain.locator("svg:visible")).toHaveCount(5);
  await expect(plain.getByTitle("抓取时的浏览量")).toHaveCount(0);
  await page.goto("/posts/125");
  const detail = page.locator("#focused-post");
  await expect(detail.getByTitle("抓取时的浏览量")).toHaveCount(1);
  await expect(detail.getByTitle("抓取时的浏览量")).toContainText("次查看");
  await expect(detail.locator("footer svg:visible")).toHaveCount(5);
});

test("列表操作栏与正文、下一帖分开，五项和六项都留足点击区域", async ({ page }) => {
  await archive(page, "user");
  await page.goto("/");
  for (const width of [320, 360, 375, 390, 430, 1280]) {
    await page.setViewportSize({ width, height: 850 });
    for (const id of ["124", "125"]) {
      const card = page.locator('article[data-post-id="' + id + '"]');
      await expect(card.locator("footer")).toBeVisible();
      const { gap, above, controls, icons } = await card.evaluate((post) => {
        const footer = post.querySelector("footer");
        const buttons = [...footer.children].filter(el => el.matches("button, a, span"));
        const controls = buttons.map(el => el.getBoundingClientRect().toJSON());
        const icons = buttons.map(el => el.querySelector("svg").getBoundingClientRect().toJSON());
        return {
          gap: post.getBoundingClientRect().bottom - icons[0].bottom,
          above: icons[0].top - footer.previousElementSibling.getBoundingClientRect().bottom,
          controls, icons,
        };
      });
      expect(gap).toBeGreaterThanOrEqual(14);
      expect(gap).toBeLessThanOrEqual(22);
      expect(above).toBeGreaterThanOrEqual(10);
      expect(Math.abs(above - gap)).toBeLessThanOrEqual(5);
      expect(controls).toHaveLength(id === "124" ? 5 : 6);
      const step = icons[1].x - icons[0].x;
      for (const [i, box] of controls.entries()) {
        const target = width <= 360 && id === "125" ? 40 : 44;
        expect(box.width).toBeGreaterThanOrEqual(target);
        expect(box.height).toBeGreaterThanOrEqual(44);
        expect(box.x).toBeGreaterThanOrEqual(0);
        expect(box.right).toBeLessThanOrEqual(width);
        if (i) {
          expect(box.left + 0.1).toBeGreaterThanOrEqual(controls[i - 1].right);
          const distance = icons[i].x - icons[i - 1].x;
          if (id === "125" && i === 5) expect(Math.abs(distance - target)).toBeLessThan(1);
          else expect(Math.abs(distance - step)).toBeLessThan(1);
        }
      }
    }
  }
});
