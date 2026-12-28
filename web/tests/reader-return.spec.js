import { expect, test } from "@playwright/test";

const post = (id) => ({
  id: String(id),
  eventId: String(500 + id),
  author: { id: String(id), name: "海边 " + id, handle: "author" + id },
  text: "记录 " + id + (id === 11 ? " 很长的正文".repeat(140) : ""),
  kind: "original",
  createdAt: "2026-01-10T10:00:00Z",
  media: [],
});
const original = Array.from({ length: 20 }, (_, i) => post(20 - i));
const row = (page, id) => page.locator('article[data-post-id="' + id + '"]');
const y = (page) => page.evaluate(() => window.scrollY);

async function archive(page) {
  const state = { posts: original, fail: false, reads: 0, replies: original };
  await page.route("**/api/**", async (route) => {
    const { pathname, searchParams } = new URL(route.request().url());
    const ok = (json) => route.fulfill({ json });
    if (pathname === "/api/feed") {
      if (searchParams.has("owner")) return ok({ posts: [] });
      if (searchParams.has("cursor")) return ok({ posts: [post(80)] });
      state.reads++;
      if (state.fail) return route.fulfill({ status: 503, json: {} });
      return ok({
        posts: state.posts,
        nextCursor: "opaque",
        total: state.posts.length + 1,
      });
    }
    if (pathname === "/api/accounts") return ok({ accounts: [] });
    if (pathname.startsWith("/api/accounts/"))
      return ok({ account: post(11).author });
    if (pathname.endsWith("/marks")) return ok({ ok: true });
    if (pathname.startsWith("/api/posts/"))
      return ok({ post: post(90), replies: state.replies, versions: [] });
    return ok({ posts: 30, accounts: 5, targets: [], jobs: [] });
  });
  return state;
}

for (const width of [390, 1280]) {
  test(
    width + " 返回时保留已展开的原帖、页尾和阅读位置，点击头像条才显示新帖",
    async ({ page }) => {
      await page.setViewportSize({ width, height: 720 });
      const state = await archive(page);
      await page.goto("/");
      await page.getByRole("button", { name: "加载更多" }).click();
      const card = row(page, 11);
      await card.getByRole("button", { name: "显示更多" }).click();
      const link = card.getByRole("link", { name: "查看作者主页" });
      await link.evaluate((el) => el.scrollIntoView({ block: "center" }));
      const before = await y(page);
      await link.click();
      await expect(page).toHaveURL(/authors\/11$/);
      state.posts = [post(23), post(22), post(21), ...original];
      await page.goBack();
      const pill = page.getByRole("button", { name: "显示 3 条帖子" });
      await expect(pill).toBeVisible();
      await expect(pill.locator("[data-new-author]")).toHaveCount(3);
      await expect(pill).toBeInViewport();
      await expect(card.getByRole("button", { name: "收起" })).toBeVisible();
      await expect(row(page, 80)).toHaveCount(1);
      await expect(row(page, 23)).toHaveCount(0);
      await expect.poll(() => y(page)).toBe(before);
      expect(
        await page.evaluate(() => JSON.stringify(history.state)),
      ).not.toContain("opaque");
      await pill.click();
      await expect(row(page, 23)).toBeInViewport();
      await expect(pill).toHaveCount(0);
      await expect.poll(() => y(page)).toBe(0);
      await expect(row(page, 20)).toHaveCount(1);
    },
  );
}

test("恢复到首批帖子末尾不会自动请求下一页，真正滚动后才续读", async ({
  page,
}) => {
  await archive(page);
  let nextPages = 0;
  page.on("request", (req) => {
    if (new URL(req.url()).searchParams.has("cursor")) nextPages++;
  });
  await page.goto("/search?q=feed");
  const link = row(page, 1).getByRole("link", { name: "查看作者主页" });
  await link.evaluate((el) => el.scrollIntoView({ block: "center" }));
  await link.click();
  await expect(page).toHaveURL(/authors\/1$/);
  await page.goBack();
  await expect(link).toBeInViewport();
  // The UA may emit the restoration scroll after React attached the pager.
  await page.evaluate(() => window.dispatchEvent(new Event("scroll")));
  await page.waitForTimeout(350);
  expect(nextPages).toBe(0);
  await page.mouse.move(550, 400);
  await page.mouse.wheel(0, -50);
  await expect(row(page, 80)).toHaveCount(1);
});

test("后台读取失败仍可原位阅读，重新聚焦后发现新帖不跳动", async ({ page }) => {
  const state = await archive(page);
  await page.goto("/search?q=test");
  const link = row(page, 11).getByRole("link", { name: "查看作者主页" });
  await link.evaluate((el) => el.scrollIntoView({ block: "center" }));
  const before = await y(page);
  await link.click();
  await expect(page).toHaveURL(/authors\/11$/);
  state.fail = true;
  await page.getByRole("link", { name: "返回时间线" }).click();
  await expect.poll(() => state.reads).toBeGreaterThanOrEqual(2);
  await expect(link).toBeInViewport();
  state.fail = false;
  state.posts = [post(21), ...original];
  await page.evaluate(() => window.dispatchEvent(new Event("focus")));
  await expect(
    page.getByRole("button", { name: "显示 1 条帖子" }),
  ).toBeVisible();
  await expect.poll(() => y(page)).toBe(before);
});

test("从回复作者返回不再次跳到回复区开头", async ({ page }) => {
  const state = await archive(page);
  await page.goto("/posts/90#replies");
  const link = row(page, 8).getByRole("link", { name: "查看作者主页" });
  await link.evaluate((el) => el.scrollIntoView({ block: "center" }));
  const before = await y(page);
  await link.click();
  await expect(page).toHaveURL(/authors\/8$/);
  state.replies = [post(31), ...original];
  await page.goBack();
  await expect(
    page.getByRole("button", { name: "显示 1 条回复" }),
  ).toBeVisible();
  await expect(link).toBeInViewport();
  await expect.poll(() => y(page)).toBe(before);
  await expect(row(page, 31)).toHaveCount(0);
});

test("手机书签反馈只在保存成功后出现且不挤动正在阅读的帖子", async ({
  page,
}) => {
  await page.setViewportSize({ width: 390, height: 740 });
  await archive(page);
  await page.goto("/");
  const card = row(page, 15);
  await card.evaluate((el) => el.scrollIntoView({ block: "center" }));
  const before = await y(page);
  await card.getByRole("button", { name: "加入书签" }).click();
  await expect(page.getByText("帖子已添加到你的书签")).toBeInViewport();
  await expect(page.getByRole("link", { name: "查看书签" })).toHaveAttribute(
    "href",
    "/bookmarks",
  );
  await card.getByRole("button", { name: "移除书签" }).click();
  await expect(page.getByText("帖子已从你的书签中移除")).toBeInViewport();
  await expect.poll(() => y(page)).toBe(before);
});

test("从帖子返回时多图预览仍停在刚才的图", async ({ page }) => {
  await page.setViewportSize({ width: 390, height: 740 });
  const state = await archive(page);
  state.posts = [
    {
      ...post(20),
      media: [1, 2, 3].map((id) => ({
        id: String(id),
        kind: "image",
        width: 600,
        height: 650,
        status: "unavailable",
      })),
    },
  ];
  await page.goto("/");
  const rail = page.getByRole("group", { name: "帖子媒体" });
  const offset = () => rail.evaluate((el) => el.scrollLeft);
  await rail.evaluate((el) =>
    el.scrollTo({ left: el.scrollWidth, behavior: "instant" }),
  );
  await expect.poll(offset).toBeGreaterThan(180);
  const left = await offset();
  await row(page, 20).click({ position: { x: 6, y: 15 } });
  await expect(page).toHaveURL(/posts\/20$/);
  await page.goBack();
  await expect.poll(offset).toBe(left);
});

test.describe("移动端返回", () => {
  test.use({ viewport: { width: 390, height: 720 }, hasTouch: true });
  for (const motion of ["reduce", "no-preference"]) {
    test(motion + " 左边缘跟手返回，短拖、多指及竖滑取消", async ({ page }) => {
      await page.emulateMedia({ reducedMotion: motion });
      await archive(page);
      await page.goto("/search?q=test");
      const link = row(page, 11).getByRole("link", { name: "查看作者主页" });
      await link.evaluate((el) => el.scrollIntoView({ block: "center" }));
      const before = await y(page);
      await link.click();
      await expect(page).toHaveURL(/authors\/11$/);
      const layer = page.locator("[data-reading-layer]");
      await expect(layer).toBeVisible();
      const cdp = await page.context().newCDPSession(page);
      const touch = (type, ...points) =>
        cdp.send("Input.dispatchTouchEvent", {
          type,
          touchPoints: points.map(([x, y = 315], id) => ({ x, y, id })),
        });
      const x = async () => (await layer.boundingBox()).x;
      await expect.poll(x).toBe(0);
      await touch("touchStart", [9]);
      await touch("touchMove", [54]);
      if (motion === "reduce") expect(await x()).toBe(0);
      else await expect.poll(x).toBeGreaterThan(20);
      await touch("touchEnd");
      await expect.poll(x).toBe(0);
      await touch("touchStart", [9]);
      await touch("touchMove", [230]);
      await touch("touchStart", [230], [274]);
      await touch("touchEnd");
      await expect.poll(x).toBe(0);
      await touch("touchStart", [8]);
      await touch("touchMove", [19, 235]);
      await touch("touchMove", [257, 310]);
      await touch("touchEnd");
      await expect(page).toHaveURL(/authors\/11$/);
      await touch("touchStart", [8]);
      await touch("touchMove", [184]);
      await touch("touchEnd");
      await expect(page).toHaveURL(/search\?q=test$/);
      await expect.poll(() => y(page)).toBe(before);
      await expect(link).toBeInViewport();
    });
  }
});
