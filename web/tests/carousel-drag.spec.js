import { expect, test } from "./reader-fixture";

async function album(
  page,
  media = [
    [1, 1],
    [1, 1],
    [1, 1],
  ],
) {
  const author = { id: "7", name: "读者", handle: "reader" };
  const post = {
    id: "42",
    author,
    kind: "original",
    text: "相册",
    createdAt: "2024-02-01T13:00:00Z",
    media: media.map(([width, height], i) => ({
      id: String(i + 1),
      kind: "image",
      width,
      height,
      url: "/api/media/" + (i + 1),
      alt: "照片" + (i + 1),
    })),
  };
  await page.route("**/api/**", (route) => {
    const { pathname } = new URL(route.request().url());
    if (pathname.startsWith("/api/media/"))
      return route.fulfill({
        contentType: "image/svg+xml",
        body: '<svg xmlns="http://www.w3.org/2000/svg" width="100" height="100"><rect width="100" height="100" fill="teal"/></svg>',
      });
    const data = {
      "/api/accounts": { accounts: [author] },
      "/api/status": { accounts: 1, posts: 1, targets: [], jobs: [] },
      "/api/feed": { posts: [post], nextCursor: null },
      "/api/posts/42": { post, replies: [], versions: [] },
    };
    return route.fulfill({ json: data[pathname] || { targets: [], jobs: [] } });
  });
  await page.goto("/");
  const first = page.getByRole("button", { name: "查看图片 1" }).first();
  await expect(first).toBeVisible();
  const rail = page.getByRole("group", { name: "帖子媒体" });
  const viewer = page.getByRole("dialog", { name: "媒体查看器" });
  const box = await first.boundingBox();
  const left = () => rail.evaluate((el) => el.scrollLeft);
  const start = (i) =>
    rail.evaluate(
      (el, n) =>
        Math.min(
          el.children[n].offsetLeft - el.children[0].offsetLeft,
          el.scrollWidth - el.clientWidth,
        ),
      i,
    );
  const x = Math.floor(box.x + box.width * 0.76);
  const y = Math.floor(box.y + box.height * 0.36);
  return { rail, viewer, first, box, left, start, x, y };
}

test("桌面拖动跟手，松手按实际图片宽度吸附，拖动不打开查看器", async ({
  page,
}) => {
  const { rail, viewer, left, start, x, y } = await album(page, [
    [3, 4],
    [1, 1],
    [2, 3],
  ]);
  await page.mouse.move(x, y);
  await page.mouse.down();
  await page.mouse.move(x - 119, y + 3, { steps: 6 });
  expect(await left()).toBeCloseTo(119, 0);
  await page.mouse.up();
  await expect.poll(left).toBe(await start(1));
  await expect(viewer).toBeHidden();
  const second = rail.getByRole("button", { name: "查看图片 2" });
  const point = await second.boundingBox();
  await page.mouse.move(point.x + 90, y);
  await page.mouse.down();
  await page.mouse.move(point.x + 290, y, { steps: 5 });
  await page.mouse.up();
  await expect.poll(left).toBe(0);
  await expect(viewer).toBeHidden();
  await expect(page).toHaveURL(/\/$/);
});

test("取消拖动恢复原位，短距离点按仍打开当前图片", async ({ page }) => {
  const { rail, viewer, left, x, y } = await album(page);
  for (const reason of ["escape", "pointercancel", "blur"]) {
    await page.mouse.move(x, y);
    await page.mouse.down();
    await page.mouse.move(x - 185, y, { steps: 5 });
    expect(await left()).toBeCloseTo(185, 0);
    if (reason === "escape") await page.keyboard.press("Escape");
    else if (reason === "blur")
      await page.evaluate(() => window.dispatchEvent(new Event("blur")));
    else
      await rail.dispatchEvent("pointercancel", {
        pointerId: 1,
        pointerType: "mouse",
        isPrimary: true,
      });
    await page.mouse.up();
    await expect.poll(left, { message: reason }).toBe(0);
    await expect(viewer).toBeHidden();
  }
  await page.mouse.move(x, y);
  await page.mouse.down();
  await page.mouse.move(x + 2, y + 1);
  await page.mouse.up();
  await expect(viewer).toBeVisible();
  await expect(page).toHaveURL(/#media-42-1$/);
});

test("关闭大图后回到最后浏览的图片，减少动态效果时也能拖动", async ({
  page,
}) => {
  await page.emulateMedia({ reducedMotion: "reduce" });
  const { viewer, first, left, start, x, y } = await album(page);
  const target = await start(2);
  await first.click();
  await expect(viewer).toBeVisible();
  await page.keyboard.press("ArrowRight");
  await page.keyboard.press("ArrowRight");
  await expect(page).toHaveURL(/#media-42-3$/);
  await page.keyboard.press("Escape");
  await expect(viewer).toBeHidden();
  await expect.poll(left).toBe(target);
  await page.mouse.move(x - 220, y);
  await page.mouse.down();
  await page.mouse.move(x, y, { steps: 5 });
  await page.mouse.up();
  await expect.poll(left).toBe(await start(1));
  await expect(viewer).toBeHidden();
});

test("单张竖图保持比例且最高 510px", async ({ page }) => {
  const { box } = await album(page, [[2, 3]]);
  expect(box.height).toBeCloseTo(510, 0);
  expect(box.width).toBeCloseTo(340, 0);
});

test.describe("触屏轮播", () => {
  test.use({ hasTouch: true, viewport: { width: 390, height: 844 } });
  test("保留浏览器原生横向滚动和点按", async ({ page }) => {
    const { rail, viewer, left, x, y } = await album(page);
    const session = await page.context().newCDPSession(page);
    for (const dx of [0, 48, 100, 155, 200]) {
      await session.send("Input.dispatchTouchEvent", {
        type: dx ? "touchMove" : "touchStart",
        touchPoints: [{ x: x - dx, y, id: 1 }],
      });
    }
    await session.send("Input.dispatchTouchEvent", {
      type: "touchEnd",
      touchPoints: [],
    });
    await expect.poll(left).toBeGreaterThan(180);
    await expect(viewer).toBeHidden();
    await expect(rail).toHaveCSS("scroll-snap-type", "x mandatory");
    await expect(rail).toHaveCSS("touch-action", "auto");
  });
});


test("多图进度随拖动、大图关闭和指示条跳转更新，首屏露出下一张", async ({ page }) => {
  await page.setViewportSize({ width: 390, height: 844 });
  const { rail, viewer, first, box, left, start } = await album(page);
  const dots = page.getByRole("group", { name: "图片位置" });
  const dot = (n) => dots.getByRole("button", { name: "定位到图片 " + n });
  await expect(dot(1)).toHaveAttribute("aria-current", "true", { timeout: 1800 });
  const bounds = await rail.boundingBox();
  expect(box.x - bounds.x).toBeCloseTo(64, 0);
  expect(box.width).toBeLessThan(245);
  expect(box.width).toBeGreaterThan(185);
  const noMenu = (img) => img.evaluate((el) =>
    !el.dispatchEvent(new MouseEvent("contextmenu", { cancelable: true, bubbles: true })));
  expect(await noMenu(first.locator("img"))).toBe(true);
  await dot(2).click();
  await expect.poll(left).toBe(await start(1));
  await expect(dot(2)).toHaveAttribute("aria-current", "true");
  expect((await dot(2).boundingBox()).width).toBeGreaterThan((await dot(3).boundingBox()).width);
  await rail.getByRole("button", { name: "查看图片 2" }).click();
  await expect(viewer).toBeVisible();
  expect(await noMenu(viewer.locator("img").first())).toBe(true);
  await page.keyboard.press("ArrowRight");
  await page.keyboard.press("Escape");
  await expect(viewer).toBeHidden();
  await expect(dot(3)).toHaveAttribute("aria-current", "true");
  await expect.poll(left).toBe(await start(2));
  await dot(1).click();
  await expect.poll(left).toBe(0);
  await expect(first).toBeInViewport();
});
