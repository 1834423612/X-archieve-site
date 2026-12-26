import { expect, test } from "@playwright/test";

// In-memory PyAV fixture, 15 silent grey frames at 1 fps. Exercise the real media element.
const clip = Buffer.from(
  "GkXfo59ChoEBQveBAULygQRC84EIQoKEd2VibUKHgQJChYECGFOAZwEAAAAAAANgEU2bdLpNu4tTq4QVSalmU6yBoU27i1OrhBZUrmtTrIHGTbuMU6uEElTDZ1OsggEYTbuMU6uEHFO7a1OsggMm7AEAAAAAAABZAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAVSalmoCrXsYMPQkBNgIRMYXZmV0GETGF2ZkSJiEDNTAAAAAAAFlSua82uAQAAAAAAAETXgQFzxYgAAAAAAAAAAZyBACK1nIN1bmSIgQCGhVZfVlA4g4EBI+ODhDuaygDghrCBILqBElXugQDsAQAAAAAAAAIAABJUw2e1c3OyY8CLY8WIAAAAAAAAAAFnyKFFo4hEVVJBVElPTkSHkzAwOjAwOjE1LjAwMDAwMDAwMAAfQ7Z1QLvngQCjo4EAAIAwAgCdASogABIAAEcIhYWImYSIAgIAB5DzycD++sGAo5mBA+gA0QEABRCsABgAHlf0DAAPmAD+6MQAo5qBB9AA0QEABRCsABgAKlf0DAAEsAD+6DNFgKOagQu4ANEBAAUQrAAYACpX9AwABLAA/ueFjACjmYEPoADRAQAFEKwAGAAeV/QMAA+YAP7ndQCjo4ETiIAwAgCdASogABIAAEcIhYWImYSIAgIAB5DzycD++TOgH0O2dUCx54IXcKOZgQAAANEBAAUQrAAYAB5X9AwAD5gA/uXdAKOZgQPoANEBAAUQrAAYAB5X9AwAD5gA/uTqAKOagQfQANEBAAUQrAAYACpX9AwABLAA/uP3nACjmYELuADRAQAFEKwAGAAeV/QMAA+YAP7j3gCjo4EPoIAwAgCdASogABIAAEcIhYWImYSIAgIAB5DzycD+9rkAo5mBE4gA0QEABRCsABgAHlf0DAAPmAD+4aQAH0O2ddfngi7go5mBAAAA0QEABRCsABgAHlf0DAAPmAD+4JQAo5qBA+gA0QEABRCsABgAKlf0DAAEsAD+33UcAKOagQfQANEBAAUQrAAYACpX9AwABLAA/t4D2gAcU7trtbuPs4EAt4r3gQHxggFS8IEDu5CzghOIt4r3gQHxggFS8IGWu5CzgicQt4r3gQHxggIT8IFx",
  "base64",
);

async function feed(page, withPhoto = false, autoplay = true) {
  if (autoplay) {
    await page.context().addCookies([
      {
        name: "archive_autoplay",
        value: "1",
        url: new URL("/", test.info().project.use.baseURL).href,
      },
    ]);
  }
  const author = { id: "7", handle: "reader", name: "读书人" };
  const posts = Array.from({ length: 8 }, (_, i) => ({
    author,
    id: String(101 + i),
    text: "阅读记录 " + i,
    createdAt: "2024-04-01T13:05:00Z",
    kind: "original",
    media: [
      {
        id: String(201 + i),
        kind: "video",
        alt: "片段 " + i,
        url: "/api/media/" + (201 + i),
        width: 32,
        height: 18,
      },
    ],
  }));
  if (withPhoto) {
    posts[1].media = [
      {
        id: "photo",
        kind: "image",
        url: "/api/media/photo",
        width: 4,
        height: 1,
      },
    ];
  }
  await page.route("**/api/**", (route) => {
    const path = new URL(route.request().url()).pathname;
    if (path === "/api/feed")
      return route.fulfill({
        json: { posts, nextCursor: null, total: posts.length },
      });
    if (path === "/api/accounts")
      return route.fulfill({ json: { accounts: [author] } });
    if (path === "/api/media/photo")
      return route.fulfill({
        contentType: "image/png",
        body: Buffer.from(
          "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO+j+RkAAAAASUVORK5CYII=",
          "base64",
        ),
      });
    if (path.startsWith("/api/media/")) {
      const range = route.request().headers().range;
      const from = Number(range?.match(/bytes=(\d+)/)?.[1] || 0);
      return route.fulfill({
        status: range ? 206 : 200,
        contentType: "video/webm",
        headers: {
          "Accept-Ranges": "bytes",
          ...(range
            ? {
                "Content-Range":
                  "bytes " + from + "-" + (clip.length - 1) + "/" + clip.length,
              }
            : {}),
        },
        body: clip.subarray(from),
      });
    }
    return route.fulfill({
      json: { accounts: 1, posts: posts.length, targets: [], jobs: [] },
    });
  });
  await page.goto("/");
  return page.getByRole("group", { name: "视频播放器" });
}

test("首次打开默认暂停，设置里的自动播放开关跨刷新生效", async ({ page }) => {
  const player = (await feed(page, false, false)).first();
  const video = player.locator("video");
  await expect(video).toHaveJSProperty("duration", 15);
  await expect(video).toHaveJSProperty("paused", true);
  await expect(player.getByRole("button", { name: "播放视频" })).toBeVisible();
  await page.keyboard.press("Shift+?");
  const pref = page.getByRole("switch", { name: "静音自动播放视频" });
  await expect(pref).not.toBeChecked();
  await pref.click();
  await page.keyboard.press("Escape");
  await expect(video).toHaveJSProperty("paused", false);
  await page.reload();
  await expect(video).toHaveJSProperty("paused", false);
  await expect(video).toHaveJSProperty("muted", true);
});

test("单个可见视频静音自动播放，手动暂停和键盘操作不会打开帖子", async ({
  page,
}) => {
  const players = await feed(page);
  const player = players.first();
  const video = player.locator("video");
  await expect(video).toHaveJSProperty("duration", 15);
  await expect(video).toHaveJSProperty("paused", false);
  await expect(video).toHaveJSProperty("muted", true);
  const playing = () =>
    page
      .locator("article video")
      .evaluateAll((videos) =>
        videos.filter((v) => !v.paused).map((v) => v.muted),
      );
  await expect.poll(playing).toEqual([true]);
  await player.hover();
  await player.getByRole("button", { name: "暂停", exact: true }).click();
  await expect(video).toHaveJSProperty("paused", true);
  await player.press("m");
  await expect(video).toHaveJSProperty("muted", false);
  await player.press("ArrowRight");
  await expect
    .poll(() => video.evaluate((v) => v.currentTime))
    .toBeGreaterThanOrEqual(5);
  const seek = player.getByRole("slider", { name: "播放进度" });
  await seek.hover();
  await expect(player.getByRole("tooltip")).toHaveText("0:07");
  await seek.click();
  await expect
    .poll(() => video.evaluate((v) => v.currentTime))
    .toBeCloseTo(7.5, 0);
  await player.getByRole("button", { name: "播放设置" }).click();
  await player.getByRole("button", { name: "1.5 倍速" }).click();
  await expect(video).toHaveJSProperty("playbackRate", 1.5);
  if (await page.evaluate(() => document.fullscreenEnabled)) {
    const fullscreen = player.getByRole("button", {
      name: "全屏",
      exact: true,
    });
    await fullscreen.click();
    await expect(
      player.getByRole("button", { name: "退出全屏" }),
    ).toBeVisible();
    await player.press("f");
    await expect(fullscreen).toBeVisible();
  }
  await player.press("Space");
  await expect(video).toHaveJSProperty("paused", false);
  await players.last().scrollIntoViewIfNeeded();
  await expect(video).toHaveJSProperty("paused", true);
  await expect.poll(playing).toEqual([true]);
  await expect(page).toHaveURL(/\/$/);
});

test.describe("手机视频", () => {
  test.use({
    viewport: { width: 360, height: 760 },
    hasTouch: true,
    reducedMotion: "reduce",
  });
  test("减少动态效果时手动播放，可触摸切换声音并展开视频", async ({ page }) => {
    const player = (await feed(page)).first();
    const video = player.locator("video");
    await expect(video).toHaveJSProperty("duration", 15);
    await expect(video).toHaveJSProperty("paused", true);
    await player.getByRole("button", { name: "播放视频", exact: true }).tap();
    await expect(video).toHaveJSProperty("paused", false);
    await player.getByRole("button", { name: "取消静音" }).tap();
    await expect(video).toHaveJSProperty("muted", false);
    await player.getByRole("button", { name: "展开视频" }).tap();
    const viewer = page.getByRole("dialog", { name: "媒体查看器" });
    const expanded = viewer.locator("video");
    await expect(expanded).toHaveJSProperty("paused", false);
    await expect(expanded).toHaveJSProperty("muted", false);
    await expect(page.locator("article video").first()).toHaveJSProperty(
      "paused",
      true,
    );
    await viewer.getByRole("button", { name: "关闭媒体" }).tap();
    await expect(video).toHaveJSProperty("paused", false);
    await expect(video).toHaveJSProperty("muted", false);
    expect(
      await page.evaluate(() => document.documentElement.scrollWidth),
    ).toBeLessThanOrEqual(360);
  });
});

test("暂停后展开，时间、静音、音量和播放速度双向同步", async ({ page }) => {
  const inline = (await feed(page)).first();
  const video = inline.locator("video");
  await expect(video).toHaveJSProperty("paused", false);
  await expect(video).toHaveJSProperty("duration", 15);
  await inline.press("Space");
  await expect(video).toHaveJSProperty("paused", true);
  await video.evaluate((v) => {
    v.currentTime = 10;
  });
  await inline.press("ArrowDown");
  await inline.getByRole("button", { name: "播放设置" }).click();
  await inline.getByRole("button", { name: "1.5 倍速" }).click();
  await inline.getByRole("button", { name: "展开视频" }).click();
  const viewer = page.getByRole("dialog", { name: "媒体查看器" });
  const full = viewer.getByRole("group", { name: "视频播放器" });
  const large = full.locator("video");
  await expect(large).toHaveJSProperty("duration", 15);
  await expect(large).toHaveJSProperty("currentTime", 10);
  await expect(large).toHaveJSProperty("paused", true);
  await expect(large).toHaveJSProperty("playbackRate", 1.5);
  await expect(large).toHaveJSProperty("volume", 0.9);
  await expect(large).toHaveJSProperty("muted", false);
  await full.press("ArrowLeft");
  await full.press("ArrowDown");
  await full.press("m");
  await full.getByRole("button", { name: "播放设置" }).click();
  await full.getByRole("button", { name: "0.75 倍速" }).click();
  await viewer.getByRole("button", { name: "关闭媒体" }).click();
  await expect(video).toHaveJSProperty("currentTime", 5);
  await expect(video).toHaveJSProperty("paused", true);
  await expect(video).toHaveJSProperty("muted", true);
  await expect(video).toHaveJSProperty("volume", 0.8);
  await expect(video).toHaveJSProperty("playbackRate", 0.75);
});

test("打开图片查看器时暂停后台视频，离开后自动播放保持静音", async ({
  page,
}) => {
  const player = (await feed(page, true)).first();
  const video = player.locator("video");
  await expect(video).toHaveJSProperty("paused", false);
  await player.press("m");
  await expect(video).toHaveJSProperty("muted", false);
  await page.getByRole("button", { name: "查看图片 1" }).click();
  const viewer = page.getByRole("dialog", { name: "媒体查看器" });
  await expect(viewer).toBeVisible();
  await expect(page.locator("article video").first()).toHaveJSProperty(
    "paused",
    true,
  );
  await viewer.getByRole("button", { name: "关闭媒体" }).click();
  await expect(video).toHaveJSProperty("paused", false);
  await expect(video).toHaveJSProperty("muted", true);
});
