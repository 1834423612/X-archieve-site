import { test, expect } from "./reader-fixture";
import { serveClip } from "./clip";

test.use({
  viewport: { width: 390, height: 844 },
  isMobile: true,
  hasTouch: true,
});

const author = {
  id: "42",
  name: "观景笔记",
  handle: "viewnotes",
  banner: "/api/media/9",
  avatar: "/api/media/8",
  bio: "城市、河岸和山间的风景。",
  count: 18750,
};
const media = (id, kind) => ({
  id: String(id),
  kind,
  width: 360,
  height: 480,
  alt: "风景 " + id,
  url: "/api/media/" + id,
});

async function archive(page, video = false) {
  const posts = Array.from({ length: 16 }, (_, index) => ({
    id: String(100 + index),
    kind: "original",
    author,
    text: "周末的城市漫步 " + index,
    createdAt: "2026-01-01T12:00:00Z",
    metrics: {
      replies: 29750128,
      reposts: 99827,
      likes: 947239,
      bookmarks: 5,
      views: 8200,
    },
    media: index
      ? []
      : video
        ? [media(5, "video")]
        : [media(1, "image"), media(2, "image")],
  }));
  await page.route("**/api/**", (route) => {
    const path = new URL(route.request().url()).pathname;
    if (path === "/api/media/5") return serveClip(route);
    if (path.startsWith("/api/media/"))
      return route.fulfill({
        contentType: "image/svg+xml",
        body: '<svg xmlns="http://www.w3.org/2000/svg" width="360" height="480"><rect width="100%" height="100%" fill="#245876"/><circle cx="170" cy="200" r="80" fill="#e8b170"/></svg>',
      });
    const data = {
      "/api/status": { accounts: 1, posts: 16, jobs: [], targets: [] },
      "/api/feed": { posts, nextCursor: null, total: posts.length },
      "/api/accounts": { accounts: [author] },
      "/api/accounts/42": { account: author },
      "/api/accounts/42/exports": { export: null },
      "/api/posts/100": { post: posts[0], replies: [], versions: [] },
      "/api/posts/100/marks": {},
    };
    return route.fulfill({ json: data[path] ?? {} });
  });
}

test("矮屏作者页的悬浮按钮让开筛选区域，滚过后仍能备份", async ({ page }) => {
  await page.setViewportSize({ width: 320, height: 540 });
  await archive(page);
  await page.goto("/authors/42");
  const filter = page.getByRole("button", { name: "筛选条件" });
  const capture = page.getByRole("button", { name: "备份帖子", exact: true });
  await expect(filter).toBeInViewport({ ratio: 1 });
  // Locator.tap() may scroll a covered target into the center on retry.
  const box = await filter.boundingBox();
  await page.touchscreen.tap(box.x + box.width / 2, box.y + box.height / 2);
  await expect(page.getByRole("dialog", { name: "筛选条件" })).toBeVisible();
  await page.getByRole("button", { name: "关闭筛选" }).tap();
  await page.evaluate(() => scrollTo(0, 180));
  await capture.tap();
  await expect(page.getByRole("dialog", { name: "备份帖子" })).toBeVisible();
});

test("作者封面滚动后收起为带名字和存档数的吸顶栏，标签不被遮挡", async ({
  page,
}) => {
  await archive(page);
  await page.goto("/authors/42");
  const bar = page.getByRole("banner", { name: "作者导航" });
  const tabs = page.getByRole("navigation", { name: "作者时间线" });
  const title = bar.getByText(author.name, { exact: true });
  await expect(page.getByRole("heading", { name: author.name })).toBeVisible();
  await expect(bar.getByRole("link", { name: "返回时间线" })).toBeVisible();
  await expect(title).toBeHidden();
  await expect(page.locator("[data-profile-cover]")).toHaveCSS(
    "width",
    "390px",
  );
  expect((await page.locator("[data-profile-cover]").boundingBox()).y).toBe(0);
  await page.evaluate(() => scrollTo(0, 580));
  await expect(title).toBeVisible();
  await expect(bar).toContainText("18,750 个帖子");
  await expect(
    bar.getByRole("button", { name: "加入同步 @viewnotes" }),
  ).toBeVisible();
  await expect(
    page.getByRole("button", { name: "加入同步 @viewnotes" }),
  ).toHaveCount(1);
  await expect.poll(async () => (await bar.boundingBox()).y).toBe(0);
  await expect
    .poll(async () => (await tabs.boundingBox()).y)
    .toBe((await bar.boundingBox()).height);
  await expect(tabs.getByRole("link", { name: "媒体" })).toHaveAttribute(
    "href",
    /kind=media/,
  );
  await page.evaluate(() => scrollTo(0, 0));
  await expect(title).toBeHidden();
  await expect(bar.getByRole("link", { name: "搜索归档" })).toHaveAttribute(
    "href",
    /author=viewnotes/,
  );
  await expect(bar.getByRole("button", { name: "打开导航" })).toBeVisible();
});

test("照片预览保留作者、正文和底部操作，边缘返回不翻图", async ({ page }) => {
  await archive(page);
  await page.goto("/");
  await page.getByRole("button", { name: "查看图片 1" }).first().tap();
  const viewer = page.getByRole("dialog", { name: "媒体查看器" });
  const bar = viewer.getByRole("group", { name: "帖子操作" });
  await expect(viewer.getByText("@viewnotes")).toBeVisible();
  await expect(viewer.getByText("周末的城市漫步 0")).toBeVisible();
  await expect(bar.getByRole("button", { name: "加入书签" })).toBeVisible();
  await expect(bar.getByRole("link", { name: "查看已归档回复" })).toBeVisible();
  await expect(viewer.getByRole("button", { name: "关闭媒体" })).toHaveCSS(
    "width",
    "40px",
  );
  await expect(page).toHaveURL(/#media-100-1$/);
  const cdp = await page.context().newCDPSession(page);
  async function swipe(a, b) {
    for (let i = 0; i <= 5; i++)
      await cdp.send("Input.dispatchTouchEvent", {
        type: i ? "touchMove" : "touchStart",
        touchPoints: [{ x: a + ((b - a) * i) / 5, y: 320 }],
      });
    await cdp.send("Input.dispatchTouchEvent", {
      type: "touchEnd",
      touchPoints: [],
    });
  }
  await swipe(300, 120);
  await expect(page).toHaveURL(/#media-100-2$/);
  await swipe(5, 180);
  await expect(page).toHaveURL(/#media-100-2$/);
  await cdp.detach();
  await page.goBack();
  await expect(viewer).toBeHidden();
  await expect(page).toHaveURL(/\/$/);
});

test("预览进入作者页再返回，只恢复先前的阅读位置", async ({ page }) => {
  await archive(page);
  await page.goto("/");
  const photo = page.getByRole("button", { name: "查看图片 1" }).first();
  await expect(photo).toBeVisible();
  await page.evaluate(() => scrollTo(0, 95));
  const before = await page.evaluate(() => ({
    key: history.state.archiveView,
    y: scrollY,
    length: history.length,
  }));
  await photo.tap();
  const viewer = page.getByRole("dialog", { name: "媒体查看器" });
  await expect(viewer).toBeVisible();
  expect(await page.evaluate(() => history.state.archiveView)).toBe(before.key);
  await viewer.getByText("@viewnotes").tap();
  await expect(page).toHaveURL(/\/authors\/42$/);
  await expect(page.getByRole("banner", { name: "作者导航" })).toBeVisible();
  expect(await page.evaluate(() => history.length)).toBe(before.length + 1);
  await expect
    .poll(() => page.evaluate(() => history.state.archiveView))
    .not.toBe(before.key);
  expect(await page.evaluate(() => history.state.archiveMedia)).toBeUndefined();
  await page.goBack();
  await expect(page).toHaveURL(/\/$/);
  await expect(viewer).toBeHidden();
  await expect.poll(() => page.evaluate(() => scrollY)).toBe(before.y);
  expect(await page.evaluate(() => history.state.archiveView)).toBe(before.key);
});

test("作者主页预览里再次点击同一作者时只收起照片", async ({ page }) => {
  await archive(page);
  await page.goto("/authors/42");
  const photo = page.getByRole("button", { name: "查看图片 1" }).first();
  await expect(photo).toBeVisible();
  await page.evaluate(() => scrollTo(0, 360));
  const reading = () =>
    page.evaluate(() => ({
      key: history.state.archiveView,
      viewer: !!history.state.archiveMedia,
      y: scrollY,
    }));
  const before = await reading();
  await photo.tap();
  const viewer = page.getByRole("dialog", { name: "媒体查看器" });
  await viewer.getByText("@viewnotes").tap();
  await expect(viewer).toBeHidden();
  await expect(page).toHaveURL(/\/authors\/42$/);
  await expect.poll(reading).toEqual(before);
});

test("窄屏深色预览不截断互动数字，控件保留触摸范围", async ({
  page,
  baseURL,
}) => {
  await page.setViewportSize({ width: 320, height: 640 });
  await page.emulateMedia({ reducedMotion: "reduce" });
  await page
    .context()
    .addCookies([{ name: "archive_theme", value: "dark", url: baseURL }]);
  await archive(page);
  await page.goto("/");
  await page.getByRole("button", { name: "查看图片 1" }).first().tap();
  const viewer = page.getByRole("dialog", { name: "媒体查看器" });
  await expect(page.locator("html")).toHaveAttribute("data-theme", "dark");
  const group = viewer.getByRole("group", { name: "帖子操作" });
  const counts = group.locator(
    'span[title$="29,750,128"], span[title$="99,827"], span[title$="947,239"]',
  );
  await expect(counts).toHaveCount(3);
  expect(
    await counts.evaluateAll((els) =>
      els.every((el) => el.scrollWidth <= el.clientWidth),
    ),
  ).toBe(true);
  const triggers = group.locator("a:visible, button:visible");
  await expect(triggers).toHaveCount(4);
  for (const trigger of await triggers.all()) {
    const box = await trigger.boundingBox();
    expect(Math.min(box.width, box.height)).toBeGreaterThanOrEqual(40);
    expect(box.x + box.width).toBeLessThanOrEqual(320);
  }
});

test("竖屏视频全屏居中，播放进度与操作区互不遮挡", async ({ page }) => {
  await archive(page, true);
  await page.goto("/");
  const inline = page.locator("article video").first();
  await expect(inline).toHaveJSProperty("paused", false);
  await inline.tap();
  const viewer = page.getByRole("dialog", { name: "媒体查看器" });
  const video = viewer.locator("video");
  await expect(video).toHaveJSProperty("paused", false);
  await expect(viewer.getByText("@viewnotes")).toBeVisible();
  expect((await video.boundingBox()).height).toBe(844);
  const controls = viewer.locator("[data-controls]");
  await expect(controls).toHaveCSS("opacity", "1");
  const actions = viewer.getByRole("group", { name: "帖子操作" });
  const row = await actions.boundingBox();
  const progress = await viewer
    .getByRole("slider", { name: "播放进度" })
    .boundingBox();
  expect(row.y + row.height).toBeLessThanOrEqual(progress.y);
  expect(844 - (progress.y + progress.height / 2)).toBeCloseTo(54, 0);
  await expect(controls).toHaveCSS("background-image", "none");
  await expect(controls.locator("[data-seek-thumb]")).toHaveCSS("opacity", "0");
  await viewer.getByRole("button", { name: "播放设置" }).tap();
  await viewer.getByRole("button", { name: "1.5 倍速", exact: true }).tap();
  await expect(video).toHaveJSProperty("playbackRate", 1.5);
  await page.setViewportSize({ width: 320, height: 640 });
  await expect
    .poll(() => viewer.evaluate((node) => node.scrollWidth))
    .toBe(320);
});

test("单击收起整套界面，左右双击仅跳转且保留暂停和沉浸状态", async ({
  page,
}) => {
  await archive(page, true);
  await page.goto("/");
  await page.locator("article video").first().tap();
  const viewer = page.getByRole("dialog", { name: "媒体查看器" });
  const video = viewer.locator("video");
  await viewer.getByRole("button", { name: "暂停", exact: true }).tap();
  await video.evaluate((v) => {
    v.currentTime = 3;
  });
  await expect(video).toHaveJSProperty("currentTime", 3);
  const bar = viewer.locator("[data-controls]");
  const close = viewer.getByRole("button", { name: "关闭媒体" });
  const actions = viewer.getByRole("group", { name: "帖子操作" });
  const twice = async (x) => {
    await page.touchscreen.tap(x, 382);
    await page.touchscreen.tap(x, 382);
  };
  await twice(302);
  await expect(viewer.getByText("+10秒")).toBeVisible();
  await expect(video).toHaveJSProperty("currentTime", 13);
  await expect(bar).toHaveCSS("opacity", "1");
  await video.tap();
  await expect(bar).toHaveCSS("opacity", "0");
  await expect(close).toBeHidden();
  await expect(actions).toBeHidden();
  await twice(74);
  await expect(viewer.getByText("−10秒")).toBeVisible();
  await expect(video).toHaveJSProperty("currentTime", 3);
  await twice(74);
  await expect(video).toHaveJSProperty("currentTime", 0);
  await expect(viewer.getByText("−10秒")).toBeHidden();
  await expect(bar).toHaveCSS("opacity", "0");
  await expect(video).toHaveJSProperty("paused", true);
  await video.tap();
  await expect(close).toBeVisible();
  await expect(actions).toBeVisible();
  await expect(bar).toHaveCSS("opacity", "1");
});

test("从更多操作和倍速打开同一设置，快退和快进独立保留到下次访问", async ({
  page,
}) => {
  await archive(page, true);
  await page.goto("/");
  const viewer = page.getByRole("dialog", { name: "媒体查看器" });
  const open = () => page.locator("article video").first().tap();
  await open();
  await viewer.getByRole("button", { name: "更多媒体操作" }).tap();
  const back = page.getByRole("spinbutton", { name: "双击左侧快退秒数" });
  const forward = page.getByRole("spinbutton", { name: "双击右侧快进秒数" });
  await expect(back).toHaveValue("10");
  await back.fill("4");
  await forward.fill("7");
  await page.getByRole("button", { name: "完成", exact: true }).tap();
  await viewer.getByRole("button", { name: "关闭媒体" }).tap();
  await page.reload();
  await open();
  await viewer.getByRole("button", { name: "暂停", exact: true }).tap();
  await viewer.getByRole("button", { name: "播放设置" }).tap();
  await expect(back).toHaveValue("4");
  await expect(forward).toHaveValue("7");
  await forward.fill("0");
  await expect(
    page.getByRole("button", { name: "完成", exact: true }),
  ).toBeDisabled();
  await page.keyboard.press("Escape");
  const video = viewer.locator("video");
  await video.evaluate((v) => {
    v.currentTime = 5;
  });
  await expect(video).toHaveJSProperty("currentTime", 5);
  for (const [x, result] of [
    [280, 12],
    [80, 8],
    [280, 15],
  ]) {
    await page.touchscreen.tap(x, 385);
    await page.touchscreen.tap(x, 385);
    await expect(video).toHaveJSProperty("currentTime", result);
  }
});
