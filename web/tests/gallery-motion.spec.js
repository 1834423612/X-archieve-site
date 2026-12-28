import { expect, test } from "./reader-fixture";

async function mount(page, path = "/") {
  const author = { id: "7", handle: "reader", name: "读者" };
  const post = {
    id: "42",
    kind: "original",
    author,
    text: "相册",
    createdAt: "2024-02-01T13:00:00Z",
    media: [1, 2].map((id) => ({
      id: String(id),
      kind: "image",
      alt: "照片" + id,
      url: "/api/media/" + id,
      width: 100,
      height: 100,
    })),
  };
  const replies = Array.from({ length: 24 }, (_, i) => ({
    ...post,
    id: String(100 + i),
    kind: "reply",
    text: "回复 " + i,
    media: [],
  }));
  const grid = path === "/media" || path.startsWith("/authors/");
  const posts = Array.from({ length: grid ? 42 : 1 }, (_, i) => ({
    ...post,
    id: String(42 + i),
    media: grid ? post.media.slice(0, 1) : post.media,
  }));
  await page.route("**/api/**", (route) => {
    const { pathname } = new URL(route.request().url());
    if (pathname.startsWith("/api/media/"))
      return route.fulfill({
        contentType: "image/svg+xml",
        body: '<svg xmlns="http://www.w3.org/2000/svg" width="100" height="100"><rect width="100" height="100" fill="teal"/></svg>',
      });
    const data = {
      "/api/accounts": { accounts: [author] },
      "/api/accounts/7": { account: author },
      "/api/status": {
        posts: posts.length,
        accounts: 1,
        jobs: [],
        targets: [],
      },
      "/api/feed": { posts, nextCursor: null },
      "/api/posts/42": { post, replies, versions: [] },
    };
    return route.fulfill({ json: data[pathname] || { targets: [], jobs: [] } });
  });
  await page.goto(path);
}

async function gallery(page) {
  await mount(page);
  await page.getByRole("button", { name: "查看图片 1" }).click();
  const viewer = page.getByRole("dialog", { name: "媒体查看器" });
  await expect(viewer).toBeVisible();
  return viewer;
}

test.describe("触屏画廊", () => {
  test.use({ hasTouch: true, viewport: { width: 390, height: 844 } });

  async function gestures(page) {
    const cdp = await page.context().newCDPSession(page);
    return (type, ...points) =>
      cdp.send("Input.dispatchTouchEvent", {
        type,
        touchPoints: points.map(([x, y = 350], id) => ({ x, y, id })),
      });
  }

  for (const path of ["/media", "/authors/7?kind=media", "/posts/42"]) {
    test(
      path + " 页面轻扫能滚动，预览下拉关闭后回到同一位置",
      async ({ page }) => {
        await mount(page, path);
        const detail = path === "/posts/42";
        const open = page
          .getByRole("button", { name: "查看图片 1" })
          .nth(detail ? 0 : 19);
        await expect(open).toBeAttached();
        const viewer = page.getByRole("dialog", { name: "媒体查看器" });
        const touch = await gestures(page);
        // Let the native fling finish before locating the tapped tile. A sample
        // taken mid-fling isn't the opening position we expect to restore.
        await page.evaluate(() => {
          window.scrollFinished = new Promise((resolve) => {
            window.addEventListener("scrollend", () => resolve(true), {
              once: true,
            });
          });
        });
        await touch("touchStart", [192, 435]);
        await touch("touchMove", [192, 370]);
        await touch("touchMove", [192, 310]);
        await touch("touchEnd");
        await page.evaluate(() => window.scrollFinished);
        await expect
          .poll(() => page.evaluate(() => scrollY))
          .toBeGreaterThan(30);
        await expect(viewer).toBeHidden();
        await open.evaluate((el, detail) => {
          el.scrollIntoView({ block: "center", behavior: "instant" });
          if (detail) window.scrollTo({ top: 85, behavior: "instant" });
        }, detail);
        const before = await page.evaluate(() => ({
          url: location.href,
          y: scrollY,
        }));
        expect(before.y).toBeGreaterThan(0);
        await open.tap();
        await expect(viewer).toBeVisible();
        await expect(page).toHaveURL(detail ? /#media-42-1$/ : /#media-61-1$/);
        await touch("touchStart", [190, 286]);
        await touch("touchMove", [190, 370]);
        await touch("touchMove", [195, 516]);
        const photo = viewer.getByRole("img", { name: "照片1" });
        await expect
          .poll(async () => (await photo.boundingBox())?.y)
          .toBeGreaterThan(150);
        await touch("touchEnd");
        await expect(viewer).toBeHidden();
        await expect(page).toHaveURL(before.url);
        await expect.poll(() => page.evaluate(() => scrollY)).toBe(before.y);
        await expect(open).toBeInViewport();
      },
    );
  }

  test("下拉不足、向上滑、横向改向、双指缩放和放大平移都不会关闭", async ({
    page,
  }) => {
    const viewer = await gallery(page);
    const touch = await gestures(page);
    const photo = viewer.getByRole("img", { name: "照片1" });
    const y = async () => (await photo.boundingBox())?.y;
    await touch("touchStart", [190, 310]);
    await touch("touchMove", [190, 354]);
    await expect.poll(y).toBeGreaterThan(20);
    await touch("touchEnd");
    await expect.poll(y).toBe(0);
    await touch("touchStart", [190, 270]);
    await touch("touchMove", [190, 510]);
    await expect.poll(y).toBeGreaterThan(160);
    await touch("touchCancel");
    await expect.poll(y).toBe(0);
    await expect(viewer).toHaveCSS("opacity", "1");
    await touch("touchStart", [190, 554]);
    await touch("touchMove", [190, 250]);
    await touch("touchEnd");
    await touch("touchStart", [190, 310]);
    await touch("touchMove", [190, 395]);
    await touch("touchMove", [35, 430]);
    await touch("touchEnd");
    await expect.poll(y).toBe(0);
    await touch("touchStart", [190, 260]);
    await touch("touchMove", [190, 470]);
    await touch("touchStart", [190, 470], [270, 470]);
    await touch("touchEnd");
    await expect.poll(y).toBe(0);
    await viewer.getByRole("button", { name: "放大图片" }).tap();
    await touch("touchStart", [190, 320]);
    await touch("touchMove", [190, 580]);
    await touch("touchEnd");
    await expect(
      viewer.getByRole("button", { name: "还原图片" }),
    ).toBeVisible();
    await expect(page).toHaveURL(/#media-42-1$/);
  });

  test("拖动时两张照片连续跟手，松开翻页，返回只关闭预览", async ({ page }) => {
    const viewer = await gallery(page);
    const touch = await gestures(page);
    await touch("touchStart", [300]);
    await touch("touchMove", [230]);
    await touch("touchMove", [170]);
    const current = viewer.getByRole("img", { name: "照片1" });
    await expect
      .poll(async () => (await current.boundingBox()).x)
      .toBeCloseTo(-130, 0);
    const next = viewer.locator('img[alt="照片2"]');
    await expect
      .poll(async () => (await next.boundingBox())?.x)
      .toBeCloseTo(260, 0);
    await expect(viewer.getByRole("img", { name: "照片2" })).toHaveCount(0);
    await expect(page).toHaveURL(/#media-42-1$/);
    await touch("touchEnd");
    await expect(page).toHaveURL(/#media-42-2$/);
    await expect
      .poll(async () => (await next.boundingBox()).x)
      .toBeCloseTo(0, 0);
    await page.goBack();
    await expect(viewer).toBeHidden();
    await expect(page).toHaveURL(/\/$/);
  });

  test("边界有阻力，短拖、取消和多指操作不会翻页或误关闭", async ({ page }) => {
    const viewer = await gallery(page);
    const touch = await gestures(page);
    const photo = viewer.getByRole("img", { name: "照片1" });
    const x = async () => (await photo.boundingBox())?.x;
    await touch("touchStart", [100, 150]);
    await touch("touchMove", [200, 150]);
    await touch("touchMove", [240, 150]);
    await expect.poll(x).toBeGreaterThan(0);
    expect(await x()).toBeLessThan(70);
    await touch("touchEnd");
    await expect.poll(x).toBe(0);
    await touch("touchStart", [200, 150]);
    await touch("touchMove", [175, 150]);
    await expect.poll(x).toBeLessThan(-10);
    await touch("touchEnd");
    await expect.poll(x).toBe(0);
    await touch("touchStart", [300]);
    await touch("touchMove", [150]);
    await expect.poll(x).toBeLessThan(-100);
    await touch("touchCancel");
    await expect.poll(x).toBe(0);
    await touch("touchStart", [300]);
    await touch("touchMove", [190, 360]);
    await touch("touchMove", [160, 610]);
    await touch("touchEnd");
    await expect.poll(x).toBe(0);
    await touch("touchStart", [300]);
    await touch("touchMove", [180]);
    await touch("touchStart", [180], [260]);
    await touch("touchEnd");
    await expect.poll(x).toBe(0);
    await expect(page).toHaveURL(/#media-42-1$/);
  });

  test("减弱动态下松手即可关闭，不播放退出动画", async ({ page }) => {
    await page.emulateMedia({ reducedMotion: "reduce" });
    const viewer = await gallery(page);
    const touch = await gestures(page);
    await touch("touchStart", [180, 240]);
    await touch("touchMove", [180, 550]);
    await touch("touchEnd");
    expect(await viewer.isVisible()).toBe(false);
    await expect(page).toHaveURL(/\/$/);
  });

  test("放大后保留平移，减弱动态时照常翻页但没有滑入动画", async ({ page }) => {
    await page.emulateMedia({ reducedMotion: "reduce" });
    const viewer = await gallery(page);
    const touch = await gestures(page);
    await viewer.getByRole("button", { name: "放大图片" }).tap();
    await touch("touchStart", [290]);
    await touch("touchMove", [100]);
    await touch("touchEnd");
    await expect(page).toHaveURL(/#media-42-1$/);
    await viewer.getByRole("button", { name: "还原图片" }).tap();
    await touch("touchStart", [290]);
    await touch("touchMove", [100]);
    await touch("touchEnd");
    await expect(page).toHaveURL(/#media-42-2$/);
    const next = viewer.getByRole("img", { name: "照片2" });
    expect((await next.boundingBox()).x).toBe(0);
    await page.touchscreen.tap(100, 135);
    await expect(viewer).toBeHidden();
  });
});

test("折叠再展开时保留回复栏滚动位置和当前照片", async ({ page }) => {
  const viewer = await gallery(page);
  const panel = viewer.getByRole("complementary", { name: "帖子和回复" });
  await expect(panel.getByText("回复 23")).toBeAttached();
  await panel.evaluate((el) => (el.scrollTop = 400));
  await viewer.getByRole("button", { name: "隐藏帖子" }).click();
  await expect(panel).toBeHidden();
  await page.keyboard.press("ArrowRight");
  await expect(page).toHaveURL(/#media-42-2$/);
  await viewer.getByRole("button", { name: "显示帖子" }).click();
  await expect(panel).toHaveJSProperty("scrollTop", 400);
  await expect(viewer.getByRole("img", { name: "照片2" })).toBeVisible();
  await page.keyboard.press("Escape");
  await expect(viewer).toBeHidden();
});
