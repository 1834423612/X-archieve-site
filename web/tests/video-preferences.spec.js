import { expect, test } from "./reader-fixture";
import { clip } from "./clip";

async function feed(page) {
  const posts = [[201, 202], [203], [204]].map((ids, i) => ({
    id: String(i + 1),
    kind: "original",
    author: { id: String(i + 1), name: "作者 " + i, handle: "author" + i },
    text: "视频记录 " + i,
    createdAt: "2026-01-01T12:00:00Z",
    media: ids.map((id) => ({
      id: String(id),
      kind: "video",
      width: 400,
      height: 225,
      url: "/api/media/" + id,
    })),
  }));
  await page.route("**/api/**", (route) => {
    const { pathname } = new URL(route.request().url());
    if (pathname.startsWith("/api/media/"))
      return route.fulfill({ contentType: "video/webm", body: clip });
    if (pathname === "/api/feed")
      return route.fulfill({
        json: { posts, nextCursor: null, total: posts.length },
      });
    if (pathname === "/api/accounts")
      return route.fulfill({
        json: { accounts: posts.map((post) => post.author) },
      });
    if (pathname.startsWith("/api/posts/"))
      return route.fulfill({
        json: {
          post: posts.find((p) => pathname === "/api/posts/" + p.id),
          replies: [],
          versions: [],
        },
      });
    return route.fulfill({
      json: {
        posts: posts.length,
        accounts: posts.length,
        targets: [],
        jobs: [],
      },
    });
  });
  await page.goto("/");
  return page.getByRole("dialog", { name: "媒体查看器" });
}

// Verify the playing element, including any other player that was left running.
// The fixture has no audio track. Check both output settings on the real player.
async function playing(page, id, expanded, muted) {
  await expect
    .poll(() =>
      page.locator("video").evaluateAll((videos) =>
        videos
          .filter((video) => !video.paused && video.readyState >= 2)
          .map((video) => ({
            src: video.getAttribute("src"),
            expanded: !!video.closest("dialog"),
            muted: video.muted,
            soundEnabled: !video.muted && video.volume > 0,
          })),
      ),
    )
    .toEqual([
      { src: "/api/media/" + id + "?viewer=1", expanded, muted, soundEnabled: !muted },
    ]);
}

test("放大时开启声音后，同帖切换与跨作者切换沿用偏好，手动静音也覆盖已看过的视频", async ({
  page,
}) => {
  const viewer = await feed(page);
  const button = (name) => viewer.getByRole("button", { name, exact: true });
  await playing(page, 201, false, true);
  await page.locator("article video").first().hover();
  await page.getByRole("button", { name: "展开视频" }).first().click();
  await playing(page, 201, true, true);
  await viewer.locator("video").hover();
  await button("取消静音").click();
  await playing(page, 201, true, false);
  await button("下一个媒体").click();
  await playing(page, 202, true, false);
  await button("下一个视频").click();
  await playing(page, 203, true, false);
  await viewer.locator("video").hover();
  await button("静音").click();
  await playing(page, 203, true, true);
  await button("上一个视频").click();
  await playing(page, 202, true, true);
  await button("上一个媒体").click();
  await playing(page, 201, true, true);
});

test("浏览器阻止有声播放时只静音重播当前片段，下一条仍按偏好开声", async ({
  page,
}) => {
  const viewer = await feed(page);
  const button = (name) => viewer.getByRole("button", { name, exact: true });
  await playing(page, 201, false, true);
  await page.locator("article video").first().hover();
  await page.getByRole("button", { name: "展开视频" }).first().click();
  await viewer.locator("video").hover();
  await button("取消静音").click();
  await playing(page, 201, true, false);

  // Reject only the unmuted attempt on this slide. All actual playback,
  // including the muted retry, still goes through the native media element.
  const attempts = await page.evaluateHandle(() => {
    const play = HTMLMediaElement.prototype.play;
    const muted = [];
    HTMLMediaElement.prototype.play = function () {
      if (this.matches('dialog video[src="/api/media/202?viewer=1"]')) {
        muted.push(this.muted);
        if (!this.muted)
          return Promise.reject(
            new DOMException("Autoplay blocked", "NotAllowedError"),
          );
      }
      return play.call(this);
    };
    return muted;
  });
  await button("下一个媒体").click();
  await playing(page, 202, true, true);
  expect(await attempts.jsonValue()).toEqual([false, true]);
  await attempts.dispose();
  await button("下一个视频").click();
  await playing(page, 203, true, false);
});

test.describe("触屏预览的声音偏好", () => {
  test.use({
    hasTouch: true,
    isMobile: true,
    viewport: { width: 390, height: 844 },
  });

  test("列表音量跟随本标签内的最后一次操作，换帖、返回和重新加载", async ({ page }) => {
    // Ensure the last clip can become the only fully visible row.
    await page.setViewportSize({ width: 390, height: 570 });
    const viewer = await feed(page);
    const first = page.locator("article").first();
    const last = page.locator("article").last();
    const move = (row) => row.evaluate((el) => el.scrollIntoView({ block: "center" }));
    await playing(page, 201, false, true);
    await first.locator("[data-preview-mute]").tap();
    await playing(page, 201, false, false);
    await move(last);
    await playing(page, 204, false, false);
    await last.locator("[data-preview-mute]").tap();
    await playing(page, 204, false, true);
    await move(first);
    await playing(page, 201, false, true);
    await first.locator("[data-preview-mute]").tap();
    await playing(page, 201, false, false);
    await first.locator("video").first().tap();
    await playing(page, 201, true, false);
    await viewer.getByRole("button", { name: "静音", exact: true }).tap();
    await playing(page, 201, true, true);
    await viewer.getByRole("button", { name: "关闭媒体" }).tap();
    await playing(page, 201, false, false);
    await page.reload();
    await playing(page, 201, false, true);
  });

  test("浏览器限制自动播放只静音被阻止的列表片段", async ({ page }) => {
    // Ensure the last clip can become the only fully visible row.
    await page.setViewportSize({ width: 390, height: 570 });
    await feed(page);
    await playing(page, 201, false, true);
    await page.locator("[data-preview-mute]").first().tap();
    await playing(page, 201, false, false);
    const calls = await page.evaluateHandle(() => {
      const play = HTMLMediaElement.prototype.play;
      const recordings = [];
      HTMLMediaElement.prototype.play = function () {
        if (this.getAttribute("src") === "/api/media/204?viewer=1") {
          recordings.push(this.muted);
          if (!this.muted)
            return Promise.reject(new DOMException("Blocked", "NotAllowedError"));
        }
        return play.call(this);
      };
      return recordings;
    });
    await page.locator("article").last().evaluate((el) => el.scrollIntoView({ block:"center" }));
    await playing(page, 204, false, true);
    expect(await calls.jsonValue()).toEqual([false, true]);
    await calls.dispose();
    await page.evaluate(() => scrollTo(0,0));
    await playing(page, 201, false, false);
  });

  test("快进快退随输入独立保存，返回、点遮罩和刷新不丢失", async ({ page }) => {
    const viewer = await feed(page);
    const settings = () => viewer.getByRole("button", { name: "更多媒体操作" }).tap();
    const back = page.getByRole("spinbutton", { name: "双击左侧快退秒数" });
    const forward = page.getByRole("spinbutton", { name: "双击右侧快进秒数" });
    await page.locator("article video").first().tap();
    await settings();
    await back.fill("6");
    await forward.fill("");
    await page.keyboard.press("Escape");
    await settings();
    await expect(back).toHaveValue("6");
    await expect(forward).toHaveValue("10");
    await forward.fill("17");
    await back.fill("0");
    await page.touchscreen.tap(150, 40);
    await expect(back).toBeHidden();
    await settings();
    await expect(back).toHaveValue("6");
    await expect(forward).toHaveValue("17");
    await back.fill("9");
    await page.reload();
    if (!(await viewer.isVisible())) await page.locator("article video").first().tap();
    await settings();
    await expect(back).toHaveValue("9");
    await expect(forward).toHaveValue("17");
  });

  test("放大预览主动选择的倍速在切片和刷新后保留", async ({page}) => {
    const viewer = await feed(page);
    await page.locator("article video").first().tap();
    await viewer.getByRole("button", { name: "更多媒体操作" }).tap();
    await viewer.getByRole("button", { name: "1.5 倍速", exact: true }).tap();
    await expect(viewer.locator("video")).toHaveJSProperty("playbackRate",1.5);
    await viewer.getByRole("button", { name: "下一个媒体" }).click();
    await playing(page, 202, true, true);
    await expect(viewer.locator("video")).toHaveJSProperty("playbackRate",1.5);
    await viewer.getByRole("button", { name: "关闭媒体" }).tap();
    await page.reload();
    await page.locator("article video").first().tap();
    await expect(viewer.locator("video")).toHaveJSProperty("playbackRate",1.5);
  });

  test("退出、重新进入和刷新保留用户上次的开关，信息流仍静音自动播放", async ({
    page,
  }) => {
    const viewer = await feed(page);
    async function open(muted) {
      await playing(page, 201, false, true);
      await page.locator("article video").first().tap();
      await playing(page, 201, true, muted);
    }
    async function close() {
      await viewer.getByRole("button", { name: "关闭媒体" }).tap();
      await expect(page).toHaveURL(/\/$/);
      await playing(page, 201, false, true);
    }
    await open(true);
    for (const muted of [false, true]) {
      const controls = viewer.locator("[data-controls]");
      if (
        await controls.evaluate(
          (el) => getComputedStyle(el).pointerEvents === "none",
        )
      )
        await viewer.locator("video").tap();
      await viewer
        .getByRole("button", { name: muted ? "静音" : "取消静音", exact: true })
        .tap();
      await playing(page, 201, true, muted);
      await close();
      await open(muted);
      await close();
      await page.reload();
      await open(muted);
    }
    await close();
  });
});
