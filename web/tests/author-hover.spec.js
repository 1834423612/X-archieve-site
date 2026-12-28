import { expect, test } from "./reader-fixture";

const author = {
  id: "73",
  name: "山野日记",
  handle: "hills",
  avatar: "/api/media/1",
};
const reader = { id: "74", name: "旅人", handle: "traveler", protected: true };
const post = {
  id: "101",
  author,
  kind: "original",
  text: "山路上的风景",
  media: [
    { id: "3", url: "/api/media/3", width: 400, height: 160, kind: "image" },
  ],
};
const reply = {
  ...post,
  id: "102",
  author: reader,
  text: "路上见",
  kind: "reply",
  replyTo: post.id,
  media: [],
};
const card = (page) =>
  page.getByRole("dialog", { name: "作者资料", exact: true });

async function mock(page) {
  const requests = [];
  await page.route("**/api/**", (route) => {
    const { pathname } = new URL(route.request().url());
    if (pathname === "/api/status")
      return route.fulfill({
        json: { posts: 2, accounts: 2, jobs: [], targets: [] },
      });
    if (pathname === "/api/feed")
      return route.fulfill({
        json: { posts: [post], nextCursor: null, total: 1 },
      });
    if (pathname === "/api/posts/101")
      return route.fulfill({ json: { post, replies: [reply], versions: [] } });
    if (pathname === "/api/accounts")
      return route.fulfill({ json: { accounts: [author] } });
    if (pathname.startsWith("/api/accounts/")) {
      requests.push(pathname);
      if (pathname !== "/api/accounts/73")
        return route.fulfill({ status: 404, json: {} });
      return route.fulfill({
        json: {
          account: {
            ...author,
            bio: "徒步，观察，记录。\n下一站去看海。",
            banner: "/api/media/2",
            count: 37,
            unavailablePosts: 2,
          },
        },
      });
    }
    if (pathname.startsWith("/api/media/"))
      return route.fulfill({
        contentType: "image/svg+xml",
        body: '<svg xmlns="http://www.w3.org/2000/svg" width="400" height="160"><rect width="100%" height="100%" fill="#c4e0e3"/><circle cx="210" cy="55" r="31" fill="#fff0b8"/><path d="M0 160L130 38 309 160" fill="#559783"/><path d="M170 160L287 56 400 160" fill="#227277"/></svg>',
      });
    return route.fulfill({ status: 404, json: {} });
  });
  return requests;
}

test("头像停留才加载本地名片，允许移入和移出，不移动焦点", async ({ page }) => {
  const requests = await mock(page);
  await page.goto("/");
  const avatar = page
    .getByRole("article")
    .getByRole("link", { name: "查看作者主页" });
  await avatar.focus();
  await avatar.hover();
  await page.mouse.move(1, 1);
  await page.waitForTimeout(420);
  await expect(card(page)).toHaveCount(0);
  expect(requests).toEqual([]);
  await avatar.hover();
  await expect(card(page)).toBeVisible();
  await expect(card(page)).toContainText("下一站去看海");
  await expect(card(page)).toContainText("37");
  await expect(avatar).toBeFocused();
  const panel = await card(page).boundingBox();
  const anchor = await avatar.boundingBox();
  expect(panel.width).toBe(324);
  expect(
    Math.abs(panel.x + panel.width / 2 - anchor.x - anchor.width / 2),
  ).toBeLessThan(2);
  expect(panel.y).toBeGreaterThan(anchor.y + anchor.height);
  const cover = await card(page)
    .locator('img[src="/api/media/2?viewer=1"]')
    .boundingBox();
  const image = await card(page)
    .locator('img[src="/api/media/1?viewer=1"]')
    .boundingBox();
  expect(cover.height).toBe(128);
  expect(image.y).toBeLessThan(cover.y + cover.height);
  await card(page).getByRole("link", { name: "作者主页" }).hover();
  await page.waitForTimeout(320);
  await expect(card(page)).toBeVisible();
  expect(requests).toEqual(["/api/accounts/73"]);
  await page.mouse.move(2, 2);
  await expect(card(page)).toHaveCount(0);
  await expect(page).toHaveURL(/\/$/);
});

test("回复昵称和头像共用资料卡，读取失败只显示当前作者，键盘打开并关闭", async ({
  page,
}) => {
  const requests = await mock(page);
  await page.goto("/posts/101");
  const row = page.locator('article[data-post-id="102"]');
  const name = row.getByRole("button", { name: /旅人的作者资料/ });
  await name.hover();
  await expect(card(page)).toBeVisible();
  await expect.poll(() => requests).toContain("/api/accounts/74");
  await expect(card(page).getByRole("heading", { name: /旅人/ })).toBeVisible();
  await expect(card(page)).not.toContainText("山野日记");
  await expect(
    card(page).getByRole("link", { name: "作者主页" }),
  ).toHaveAttribute("href", "/authors/74");
  await page.keyboard.press("Escape");
  await expect(card(page)).toHaveCount(0);
  await name.focus();
  await name.press("Enter");
  await expect(card(page)).toBeVisible();
  await expect(card(page).locator(":focus")).toHaveCount(1);
  await page.keyboard.press("Escape");
  await expect(name).toBeFocused();
  await row.getByRole("link", { name: "查看作者主页" }).hover();
  await expect(card(page)).toContainText("@traveler");
  await card(page).getByRole("link", { name: "作者主页" }).click();
  await expect(page).toHaveURL(/\/authors\/74$/);
});

test("靠近底部和侧边时向上翻转并保持卡片在屏内", async ({ page }) => {
  await mock(page);
  await page.setViewportSize({ width: 700, height: 570 });
  await page.goto("/");
  const avatar = page
    .getByRole("article")
    .getByRole("link", { name: "查看作者主页" });
  await avatar.evaluate((el) =>
    Object.assign(el.style, {
      position: "fixed",
      right: "6px",
      bottom: "34px",
      zIndex: 20,
    }),
  );
  await avatar.hover();
  await expect(card(page)).toContainText("下一站去看海");
  const panel = await card(page).boundingBox();
  const anchor = await avatar.boundingBox();
  expect(panel.x + panel.width).toBeLessThanOrEqual(692);
  expect(panel.y).toBeGreaterThanOrEqual(8);
  expect(panel.y + panel.height).toBeLessThan(anchor.y);
});

test("媒体查看器内的回复同样可预览，Esc 只退出当前名片", async ({ page }) => {
  await mock(page);
  await page.goto("/");
  await page.getByRole("button", { name: "查看图片 1" }).click();
  const viewer = page.getByRole("dialog", { name: "媒体查看器" });
  const aside = viewer.getByRole("complementary", { name: "帖子和回复" });
  await aside.getByText("旅人", { exact: true }).hover();
  await expect(card(page)).toContainText("@traveler");
  await card(page).hover();
  await page.keyboard.press("Escape");
  await expect(card(page)).toHaveCount(0);
  await expect(viewer).toBeVisible();
  await aside.getByText("山野日记", { exact: true }).hover();
  await expect(card(page)).toContainText("下一站去看海");
  await card(page).getByRole("link", { name: "作者主页" }).click();
  await expect(page).toHaveURL(/\/authors\/73$/);
  await expect(viewer).toHaveCount(0);
});

test("短屏用户名可悬停，头像键盘打开后焦点在主页入口", async ({ page }) => {
  await mock(page);
  await page.setViewportSize({ width: 840, height: 365 });
  await page.goto("/");
  const row = page.getByRole("article");
  await row.getByText("@hills", { exact: true }).hover();
  await expect(card(page)).toContainText("下一站去看海");
  const panel = await card(page).boundingBox();
  expect(panel.y + panel.height).toBeLessThanOrEqual(358);
  const search = card(page).getByRole("link", { name: "搜索此作者" });
  await search.scrollIntoViewIfNeeded();
  await expect(search).toBeInViewport();
  await page.keyboard.press("Escape");
  const avatar = row.getByRole("link", { name: "查看作者主页" });
  await avatar.focus();
  await avatar.press("ArrowDown");
  await expect(
    card(page).getByRole("link", { name: "作者主页" }),
  ).toBeFocused();
  await page.keyboard.press("Escape");
  await expect(avatar).toBeFocused();
});

test.describe("触屏", () => {
  test.use({
    hasTouch: true,
    isMobile: true,
    viewport: { width: 390, height: 844 },
  });
  test("轻触昵称打开原有底部面板，轻触头像直接前往资料", async ({ page }) => {
    await mock(page);
    await page.goto("/");
    const row = page.getByRole("article");
    await row.getByRole("button", { name: "山野日记的作者资料" }).tap();
    await expect(card(page)).toBeVisible();
    await card(page).getByRole("button", { name: "关闭作者资料" }).tap();
    await expect(card(page)).toHaveCount(0);
    await row.getByRole("link", { name: "查看作者主页" }).tap();
    await expect(page).toHaveURL(/\/authors\/73$/);
    await expect(card(page)).toHaveCount(0);
  });
});
