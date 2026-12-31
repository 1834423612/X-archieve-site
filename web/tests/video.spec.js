import { expect, test } from "./reader-fixture";
import { serveClip } from "./clip";

async function feed(page, withPhoto = false, carousel = false) {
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
  if (carousel) {
    posts[0].media.push({
      ...posts[0].media[0],
      id: "301",
      url: "/api/media/301",
      alt: "第 2 个片段",
    });
  }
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
    if (path.startsWith("/api/media/")) return serveClip(route);
    return route.fulfill({
      json: { accounts: 1, posts: posts.length, targets: [], jobs: [] },
    });
  });
  await page.goto("/");
  return page.getByRole("group", { name: "视频播放器" });
}

test("自动预览只在左下角显示剩余时间，鼠标和键盘唤出底栏后隐藏角标", async ({
  page,
}) => {
  const players = await feed(page);
  const player = players.first();
  const video = player.locator("video");
  const controls = player.locator("[data-controls]");
  await expect(video).toHaveJSProperty("paused", false);
  await expect(video).toHaveJSProperty("readyState", 4);
  await expect(controls).toHaveCSS("opacity", "0", { timeout: 900 });
  await expect(controls).toHaveCSS("pointer-events", "none");
  const badge = player.locator("[data-preview-time]");
  await expect(badge).toHaveText(/^0:1\d$/);
  await expect(badge).toHaveCSS("pointer-events", "none");
  const frame = await player.boundingBox();
  const bounds = await badge.boundingBox();
  expect(bounds.x - frame.x).toBeCloseTo(12, 0);
  expect(frame.y + frame.height - bounds.y - bounds.height).toBeCloseTo(12, 0);
  await expect(badge).toHaveCSS("border-radius", "6px");
  await expect(player.locator("[data-preview-mute]")).toBeHidden();
  await player.hover();
  await expect(controls).toHaveCSS("opacity", "1");
  await expect(badge).toBeHidden();
  await page.mouse.move(1, 1);
  await expect(controls).toHaveCSS("opacity", "0");
  await expect(badge).toBeVisible();
  await players.last().scrollIntoViewIfNeeded();
  await expect(video).toHaveJSProperty("paused", true);
  await expect(badge).toBeHidden();
  await player.scrollIntoViewIfNeeded();
  await expect(video).toHaveJSProperty("paused", false);
  await expect(controls).toHaveCSS("opacity", "0", { timeout: 900 });
  await expect(badge).toBeVisible();
  await player.press("k");
  await expect(video).toHaveJSProperty("paused", true);
  await expect(controls).toHaveCSS("opacity", "1");
  await expect(badge).toBeHidden();
  await expect(
    player.getByRole("button", { name: "播放视频", exact: true }),
  ).toHaveCount(0);
});

test("连续跨过两次真实片尾，剩余时间重置且不弹出重播键", async ({ page }) => {
  const player = (await feed(page)).first();
  const video = player.locator("video");
  const badge = player.locator("[data-preview-time]");
  await expect(video).toHaveJSProperty("duration", 15);
  await expect(video).toHaveJSProperty("loop", true);
  // Let both laps run naturally. Seeking past the last frame of a 1 fps
  // clip can cause the decoder to wrap immediately.
  await video.evaluate((v) => {
    v.playbackRate = 4;
  });
  const watch = { intervals: [100], timeout: 6500 };
  for (let pass = 0; pass < 2; pass++) {
    await expect.poll(() => badge.textContent(), watch).toMatch(/^0:0[1-5]$/);
    await expect
      .poll(() => video.evaluate((v) => v.currentTime), watch)
      .toBeLessThan(3);
    await expect(badge).toHaveText(/^0:1[2345]$/);
    await expect(video).toHaveJSProperty("paused", false);
    await expect(video).toHaveJSProperty("muted", true);
    await expect(player.locator("[data-controls]")).toHaveCSS("opacity", "0");
    await expect(player.getByRole("button", { name: "重新播放" })).toHaveCount(
      0,
    );
  }
});

test.describe("触屏自动播放", () => {
  test.use({
    viewport: { width: 390, height: 844 },
    hasTouch: true,
    isMobile: true,
  });

  test("触屏拖动进度只预览，取消时还原，松手定位不切换媒体", async ({
    page,
  }) => {
    const inline = (await feed(page, false, true)).first();
    await expect(inline.locator("video")).toHaveJSProperty("paused", false);
    await inline.press("k");
    await inline.getByRole("button", { name: "展开视频" }).tap();
    const viewer = page.getByRole("dialog", { name: "媒体查看器" });
    const video = viewer.locator("video");
    await expect(video).toHaveJSProperty("duration", 15);
    await expect(video).toHaveJSProperty("paused", true);
    await video.evaluate((v) => (v.currentTime = 4));
    const slider = viewer.getByRole("slider", { name: "播放进度" });
    await expect(slider).toHaveValue("4");
    const rect = await slider.boundingBox();
    const cdp = await page.context().newCDPSession(page);
    const touch = (type, ratio) =>
      cdp.send("Input.dispatchTouchEvent", {
        type,
        touchPoints:
          ratio == null
            ? []
            : [
                {
                  x: rect.x + rect.width * ratio,
                  y: rect.y + rect.height / 2,
                },
              ],
      });
    for (const end of ["touchCancel", "touchEnd"]) {
      await touch("touchStart", 0.12);
      await touch("touchMove", 0.82);
      await expect(viewer.getByRole("tooltip")).toHaveText("0:12 / 0:15");
      await expect(viewer.locator("[data-post-dock]")).toHaveCSS("visibility", "hidden");
      await expect(viewer.locator("[data-scrubbing]")).toHaveCount(1);
      await expect(slider).toHaveAttribute("aria-valuetext", /0:12 \/ 0+:15/);
      await expect(video).toHaveJSProperty("currentTime", 4);
      await touch(end);
      await expect(viewer.getByRole("tooltip")).toBeHidden();
      await expect(video).toHaveAttribute("src", "/api/media/201?viewer=1");
      await expect(video).toHaveJSProperty("paused", true);
      await expect
        .poll(() => video.evaluate((v) => v.currentTime))
        .toBeCloseTo(end === "touchCancel" ? 4 : 12.3, 1);
    }
    await cdp.detach();
  });

  test("预览音量快键独立操作，拖动不展开，轻触进入大屏后单击切换控件", async ({
    page,
  }) => {
    const player = (await feed(page)).first();
    const video = player.locator("video");
    const controls = player.locator("[data-controls]");
    await expect(video).toHaveJSProperty("paused", false);
    await expect(controls).toHaveCSS("opacity", "0", { timeout: 900 });
    const badge = player.locator("[data-preview-time]");
    await expect(badge).toBeVisible();
    const sound = player.locator("[data-preview-mute]");
    const target = await sound.boundingBox();
    expect(target.width).toBeGreaterThanOrEqual(44);
    const circle = await sound.locator("span").boundingBox();
    expect(circle.width).toBe(24);
    const frame = await player.boundingBox();
    expect(frame.x + frame.width - circle.x - circle.width).toBeCloseTo(12, 0);
    expect(frame.y + frame.height - circle.y - circle.height).toBeCloseTo(
      12,
      0,
    );
    // Retrying locator.tap during the pressed animation can scroll the
    // button behind the sticky header. Tap the same visible point twice.
    const point = {
      x: circle.x + circle.width / 2,
      y: circle.y + circle.height / 2,
    };
    const scroll = await page.evaluate(() => window.scrollY);
    for (const muted of [false, true]) {
      await expect(badge).toBeVisible();
      expect(
        await sound.evaluate(
          (button, { x, y }) =>
            button.contains(document.elementFromPoint(x, y)),
          point,
        ),
      ).toBe(true);
      await page.touchscreen.tap(point.x, point.y);
      await expect(video).toHaveJSProperty("muted", muted);
      expect(await page.evaluate(() => window.scrollY)).toBe(scroll);
    }
    await video.dispatchEvent("pointerdown", {
      pointerType: "touch",
      pointerId: 5,
    });
    await video.dispatchEvent("pointermove", {
      pointerType: "touch",
      pointerId: 5,
      clientY: 120,
    });
    await video.dispatchEvent("pointercancel", {
      pointerType: "touch",
      pointerId: 5,
    });
    await expect(controls).toHaveCSS("pointer-events", "none");
    const viewer = page.getByRole("dialog", { name: "媒体查看器" });
    await expect(viewer).toBeHidden();
    await video.tap({ position: { x: 100, y: 40 } });
    const full = viewer.getByRole("group", { name: "视频播放器" });
    const clip = full.locator("video");
    const bar = full.locator("[data-controls]");
    await expect(video).toHaveJSProperty("paused", true);
    await expect(clip).toHaveJSProperty("paused", false);
    await expect(clip).toHaveJSProperty("muted", true);
    await expect(bar).toHaveCSS("opacity", "1");
    await expect(clip).toHaveJSProperty("paused", false);
    await clip.tap();
    await expect(bar).toHaveCSS("opacity", "0", { timeout: 1000 });
    await expect(clip).toHaveJSProperty("paused", false);
    await clip.tap();
    await full.getByRole("button", { name: "暂停", exact: true }).tap();
    await expect(clip).toHaveJSProperty("paused", true);
    await full.getByRole("button", { name: "播放", exact: true }).tap();
    await expect(clip).toHaveJSProperty("paused", false);
    // Neither playback nor the inline preview's inactivity timer hides it.
    await page.waitForTimeout(2800);
    await expect(bar).toHaveCSS("opacity", "1");
    await viewer.getByRole("button", { name: "关闭媒体" }).tap();
    await expect(page).toHaveURL(/\/$/);
  });
});

test("首次打开静音自动播放，手动关闭跨刷新保留，允许重新开启", async ({
  page,
}) => {
  const player = (await feed(page)).first();
  const video = player.locator("video");
  await expect(video).toHaveJSProperty("paused", false);
  await expect(video).toHaveJSProperty("muted", true);
  await page.keyboard.press("Shift+?");
  await page.getByRole("dialog", { name: "设置" }).getByRole("button", {name:"视频播放"}).click();
  const pref = page.getByRole("switch", { name: "静音自动播放视频" });
  await expect(pref).toBeChecked();
  await pref.click();
  await page.keyboard.press("Escape");
  await expect(video).toHaveJSProperty("paused", true);
  await page.reload();
  await expect(video).toHaveJSProperty("duration", 15);
  await expect(video).toHaveJSProperty("paused", true);
  await expect(player.getByRole("button", { name: "播放视频" })).toBeVisible();
  await page.keyboard.press("Shift+?");
  await expect(pref).not.toBeChecked();
  await pref.click();
  await page.keyboard.press("Escape");
  await expect(video).toHaveJSProperty("paused", false);
  await expect(video).toHaveJSProperty("muted", true);
});

test("系统减少动态效果实时生效，保留手动播放和暂停", async ({ page }) => {
  const player = (await feed(page)).first();
  const video = player.locator("video");
  await expect(video).toHaveJSProperty("paused", false);
  await page.emulateMedia({ reducedMotion: "reduce" });
  await expect(video).toHaveJSProperty("paused", true);
  await player.press("k");
  await expect(video).toHaveJSProperty("paused", false);
  await expect(video).toHaveJSProperty("loop", false);
  await player.press("k");
  await page.emulateMedia({ reducedMotion: "no-preference" });
  await expect(video).toHaveJSProperty("paused", true);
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
  const pause = player.getByRole("button", { name: "暂停", exact: true });
  await expect(pause.locator("svg rect").first()).toHaveCSS(
    "fill",
    "rgb(255, 255, 255)",
  );
  const frame = await player.boundingBox();
  const button = await pause.boundingBox();
  const bar = await player
    .getByRole("slider", { name: "播放进度" })
    .boundingBox();
  expect(button.width).toBe(36);
  expect(button.height).toBe(36);
  expect(button.x - frame.x + button.width / 2).toBeCloseTo(26, 0);
  expect(frame.y + frame.height - button.y - button.height / 2).toBeCloseTo(
    28,
    0,
  );
  expect(frame.y + frame.height - bar.y - bar.height / 2).toBeCloseTo(60, 0);
  expect(bar.x - frame.x).toBeCloseTo(8, 0);
  expect(bar.width).toBeCloseTo(frame.width - 16, 0);
  await expect(player.locator("[data-clock]:visible")).toHaveText(
    /^00:\d\d \/ 00:15$/,
  );
  const right = player.locator("[data-controls]").getByRole("button");
  const centers = await right.evaluateAll(
    (buttons, edge) =>
      buttons
        .slice(1)
        .reverse()
        .map((button) => {
          const box = button.getBoundingClientRect();
          return Math.round(edge - box.x - box.width / 2);
        }),
    frame.x + frame.width,
  );
  expect(centers).toEqual([26, 62, 98, 134].slice(0, centers.length));
  await pause.click();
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
  await expect.poll(playing).toEqual([false]);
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
    const play = player.getByRole("button", { name: "播放视频", exact: true });
    await expect(play).toHaveCSS("width", "48px");
    await expect(play.locator("svg path")).toHaveCSS(
      "fill",
      "rgb(255, 255, 255)",
    );
    await play.tap();
    await expect(video).toHaveJSProperty("paused", false);
    await expect(player.locator("[data-clock]:visible")).toHaveText(
      /^00:\d\d$/,
    );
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

test("大屏来回切换时保留本次播放记录，未看过的相邻片段正常自动预览", async ({
  page,
}) => {
  const inline = (await feed(page, false, true)).first();
  const first = inline.locator("video");
  await expect(first).toHaveJSProperty("duration", 15);
  await inline.press("k");
  await first.evaluate((video) => {
    video.currentTime = 7;
    video.playbackRate = 1.5;
    video.muted = false;
  });
  await inline.getByRole("button", { name: "展开视频" }).click();
  const viewer = page.getByRole("dialog", { name: "媒体查看器" });
  const original = viewer.locator('video[src="/api/media/201?viewer=1"]');
  await expect(original).toHaveJSProperty("currentTime", 7);
  await expect(original).toHaveJSProperty("paused", true);
  await viewer.getByRole("button", { name: "下一个媒体" }).click();
  const next = viewer.locator('video[src="/api/media/301?viewer=1"]');
  await expect(next).toHaveJSProperty("paused", false);
  await expect(next).toHaveJSProperty("muted", true);
  await expect(next).toHaveJSProperty("playbackRate", 1);
  await viewer.getByRole("button", { name: "上一个媒体" }).click();
  await expect(original).toHaveJSProperty("currentTime", 7);
  await expect(original).toHaveJSProperty("paused", true);
  await expect(original).toHaveJSProperty("muted", false);
  await expect(original).toHaveJSProperty("playbackRate", 1.5);
  await viewer.getByRole("button", { name: "关闭媒体" }).click();
  await expect(first).toHaveJSProperty("currentTime", 7);
  await expect(first).toHaveJSProperty("paused", true);
});

test("信息流全屏和媒体查看器共用声音设置，退出全屏恢复静音预览", async ({
  page,
}) => {
  test.skip(!(await page.evaluate(() => document.fullscreenEnabled)));
  const player = (await feed(page)).first();
  const video = player.locator("video");
  await expect(video).toHaveJSProperty("paused", false);
  await player.press("f");
  await expect(player.getByRole("button", { name: "退出全屏" })).toBeVisible();
  await player.press("m");
  await expect(video).toHaveJSProperty("muted", false);
  await player.press("f");
  await expect(
    player.getByRole("button", { name: "全屏", exact: true }),
  ).toBeVisible();
  await expect(video).toHaveJSProperty("muted", true);
  await page.evaluate(() => scrollTo(0, 0));
  await video.hover();
  await player.getByRole("button", { name: "展开视频" }).click();
  const viewer = page.getByRole("dialog", { name: "媒体查看器" });
  await expect(viewer.locator("video")).toHaveJSProperty("muted", false);
  await viewer.getByRole("button", { name: "静音", exact: true }).click();
  await viewer.getByRole("button", { name: "关闭媒体" }).click();
  await player.press("f");
  await expect(player.getByRole("button", { name: "退出全屏" })).toBeVisible();
  await expect(video).toHaveJSProperty("muted", true);
});

test("桌面视频单击只收起控件并保留暂停，双击以播放器中心为界，切片取消待定单击", async ({
  page,
}) => {
  const inline = (await feed(page)).first();
  await inline.locator("video").hover();
  await inline.getByRole("button", { name: "展开视频" }).click();
  const viewer = page.getByRole("dialog", { name: "媒体查看器" });
  const panel = viewer.locator("aside");
  const video = viewer.locator("video");
  const controls = viewer.locator("[data-controls]");
  await viewer.getByRole("button", { name: "暂停", exact: true }).click();
  await video.evaluate((v) => {
    v.currentTime = 2;
  });
  const rect = await video.boundingBox();
  const position = { x: Math.round(rect.width / 2 + 56), y: 220 };
  await video.dblclick({ position });
  await expect(video).toHaveJSProperty("currentTime", 12);
  await expect(panel).toBeVisible();
  await video.click({ position });
  await expect(controls).toHaveCSS("opacity", "0");
  await expect(panel).toBeVisible();
  expect(await video.boundingBox()).toEqual(rect);
  await video.hover();
  await video.dblclick({ position: { x: 90, y: 210 } });
  await expect(video).toHaveJSProperty("currentTime", 2);
  await expect(video).toHaveJSProperty("paused", true);
  await expect(controls).toHaveCSS("opacity", "0");
  await video.click();
  await expect(controls).toHaveCSS("opacity", "1");
  await expect(panel).toBeVisible();
  await video.click();
  await viewer.getByRole("button", { name: "下一个视频" }).click();
  await expect(video).toHaveAttribute("src", "/api/media/202?viewer=1");
  await page.waitForTimeout(350);
  await expect(panel).toBeVisible();
  await expect(controls).toHaveCSS("opacity", "1");
});

test("浏览器原生倍速和暂停操作同步到控制栏，离开视野后不强制重播", async ({
  page,
}) => {
  await page.setViewportSize({ width: 1280, height: 540 });
  const players = await feed(page);
  const player = players.first();
  const video = player.locator("video");
  await expect(video).toHaveJSProperty("paused", false);
  await video.evaluate((v) => {
    v.playbackRate = 1.75;
    v.pause();
  });
  await player.hover();
  await player.getByRole("button", { name: "播放设置" }).click();
  await expect(
    player.getByRole("button", { name: "1.75 倍速" }),
  ).toHaveAttribute("aria-pressed", "true");
  await player.press("Escape");
  const other = players.nth(4).locator("video");
  await other.scrollIntoViewIfNeeded();
  await expect(other).toHaveJSProperty("paused", false);
  await player.scrollIntoViewIfNeeded();
  await expect(other).toHaveJSProperty("paused", true);
  await expect(video).toHaveJSProperty("paused", true);
  await video.evaluate((v) => v.play());
  await expect(player.getByRole("button", { name: "暂停" })).toBeVisible();
});

test("打开图片查看器时暂停后台视频，离开后沿用列表手动开启的声音", async ({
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
  await expect(video).toHaveJSProperty("muted", false);
});

test("短暂等待后标明缓冲状态，进度条可以用键盘定位", async ({ page }) => {
  const player = (await feed(page)).first();
  const video = player.locator("video");
  await expect(video).toHaveJSProperty("readyState", 4);
  const loading = player.getByRole("status", { name: "正在缓冲" });
  await video.dispatchEvent("waiting");
  await expect(loading).toBeVisible();
  await video.dispatchEvent("playing");
  await expect(loading).toBeHidden();
  await player.press("k");
  const seek = player.getByRole("slider", { name: "播放进度" });
  await seek.press("Home");
  await seek.press("ArrowRight");
  await expect(video).toHaveJSProperty("currentTime", 5);
  await seek.press("ArrowLeft");
  await expect(video).toHaveJSProperty("currentTime", 0);
});

test("鼠标拖动离开进度条仍可预览和定位，松开只触发一次跳转", async ({
  page,
}) => {
  const player = (await feed(page)).first();
  const video = player.locator("video");
  await expect(video).toHaveJSProperty("paused", false);
  await player.press("k");
  await expect(video).toHaveJSProperty("paused", true);
  const slider = player.getByRole("slider", { name: "播放进度" });
  await slider.press("Home");
  await expect(video).toHaveJSProperty("currentTime", 0);
  await expect(video).toHaveJSProperty("seeking", false);
  await video.evaluate((v) => {
    v.addEventListener("seeking", () => {
      v.dataset.seeks = String(Number(v.dataset.seeks || 0) + 1);
    });
  });
  const rect = await slider.boundingBox();
  await page.mouse.move(rect.x + rect.width * 0.25, rect.y + rect.height / 2);
  await page.mouse.down();
  await page.mouse.move(rect.x + rect.width * 0.82, rect.y - 45, { steps: 6 });
  await expect(player.getByRole("tooltip")).toHaveText(/0:12/);
  await expect(video).toHaveJSProperty("currentTime", 0);
  await page.mouse.up();
  await expect
    .poll(() => video.evaluate((v) => v.currentTime))
    .toBeCloseTo(12.3, 1);
  await expect(video).toHaveAttribute("data-seeks", "1");
  await expect(video).toHaveJSProperty("paused", true);
  await expect(player.getByRole("tooltip")).toBeHidden();
});

test("多视频轮播适应窄屏，单次播放一个视频，切换后可以展开", async ({
  page,
}) => {
  await page.setViewportSize({ width: 320, height: 720 });
  await feed(page, false, true);
  const post = page.getByRole("article").first();
  const clips = post.getByRole("group", { name: "视频播放器" });
  await expect(clips).toHaveCount(2);
  const first = clips.first().locator("video");
  const second = clips.last().locator("video");
  await expect(first).toHaveJSProperty("paused", false);
  await post.getByRole("button", { name: "向右滚动媒体" }).click();
  await expect(second).toHaveJSProperty("paused", false);
  await expect(first).toHaveJSProperty("paused", true);
  await expect(second).toHaveJSProperty("loop", true);
  await expect(clips.first().locator("[data-preview-time]")).toBeHidden();
  await expect(second).toHaveJSProperty("muted", true);
  await clips.last().hover();
  const expand = clips.last().getByRole("button", { name: "展开视频" });
  await expect(expand).toBeInViewport();
  await expand.click();
  const viewer = page.getByRole("dialog", { name: "媒体查看器" });
  await expect(viewer.locator("video")).toHaveAttribute(
    "src",
    "/api/media/301?viewer=1",
  );
  await expect(page.locator("article video").first()).toHaveJSProperty(
    "paused",
    true,
  );
  expect(
    await page.evaluate(() => document.documentElement.scrollWidth),
  ).toBeLessThanOrEqual(320);
});


test.describe("手机预览视频手势", () => {
  test.use({ viewport: { width: 390, height: 844 }, isMobile: true, hasTouch: true });
  async function open(page) {
    const inline = (await feed(page)).first();
    await expect(inline.locator("video")).toHaveJSProperty("paused", false);
    await inline.locator("video").tap();
    const viewer = page.getByRole("dialog", { name: "媒体查看器" });
    const video = viewer.locator("video");
    await expect(video).toHaveJSProperty("paused", false);
    const cdp = await page.context().newCDPSession(page);
    const finger = (type, y, x = 160) => cdp.send("Input.dispatchTouchEvent", {
      type, touchPoints: y == null ? [] : [{ x, y }],
    });
    return { inline, viewer, video, cdp, finger };
  }

  test("浏览器产生的右键菜单只在媒体上被取消，暂停时同样有效", async ({ page }) => {
    const clip = (await feed(page)).first().locator("video");
    await expect(clip).toHaveJSProperty("paused", false);
    await page.evaluate(() => {
      window.menuChecks = [];
      // Inspect the trusted native event after the full dispatch, including React capture.
      document.addEventListener("contextmenu", (e) => {
        setTimeout(() => window.menuChecks.push([e.isTrusted, e.defaultPrevented]), 0);
      }, true);
    });
    const check = async (target, count, blocked) => {
      await target.click({ button: "right" });
      await expect.poll(() => page.evaluate(() => window.menuChecks.length)).toBe(count);
      expect(await page.evaluate(() => window.menuChecks.at(-1))).toEqual([true, blocked]);
    };
    await check(clip, 1, true);
    await clip.evaluate((v) => v.pause());
    await check(clip, 2, true);
    await check(page.getByText("阅读记录 0", { exact: true }), 3, false);
  });

  test("预览和全屏从按下前就拦截原生下载菜单，不影响正文和普通点击", async ({ page }) => {
    const inline = (await feed(page)).first();
    const clip = inline.locator("video");
    const allowed = (target, type = "contextmenu") => target.evaluate((el, eventName) =>
      el.dispatchEvent(new MouseEvent(eventName, { bubbles: true, cancelable: true, button: 2 })), type);
    await expect(clip).toHaveJSProperty("paused", false);
    expect(await allowed(clip)).toBe(false);
    expect(await allowed(clip, "dragstart")).toBe(false);
    expect(await allowed(page.locator("article").first())).toBe(true);
    await clip.tap();
    const viewer = page.getByRole("dialog", { name: "媒体查看器" });
    const video = viewer.locator("video");
    await expect(video).toHaveJSProperty("paused", false);
    await expect(video).toHaveAttribute("controlslist", /nodownload/);
    expect(await allowed(video)).toBe(false);
    const cdp = await page.context().newCDPSession(page);
    const send = (type) => cdp.send("Input.dispatchTouchEvent", {
      type, touchPoints: type === "touchStart" ? [{ x: 160, y: 290 }] : [],
    });
    await send("touchStart");
    expect(await allowed(video)).toBe(false);
    await expect(viewer.getByText("向下滑动锁定")).toBeVisible();
    expect(await allowed(video)).toBe(false);
    await send("touchEnd");
    await expect(video).toHaveJSProperty("playbackRate", 1);
    await expect(video).toHaveJSProperty("paused", false);
    await video.evaluate((v) => v.pause());
    expect(await allowed(video)).toBe(false);
    await cdp.detach();
  });

  test("长按临时加速，下滑锁定和解锁，取消不翻片也不覆盖原倍速", async ({ page }) => {
    const { viewer, video, cdp, finger } = await open(page);
    const actions = viewer.getByRole("group", { name: "帖子操作" });
    const comments = await actions.getByLabel("查看已归档回复").boundingBox();
    const history = await actions.getByLabel("查看帖子历史").boundingBox();
    expect(Math.abs(comments.width - history.width)).toBeLessThan(1);
    await video.evaluate((v) => { v.playbackRate = 1.25; });
    const hold = async (unlock = false) => {
      await finger("touchStart", 290);
      await expect(viewer.getByText(unlock ? "向下滑动解锁" : "向下滑动锁定")).toBeVisible({ timeout: 1600 });
      await expect(video).toHaveJSProperty("playbackRate", 2);
    };
    await hold();
    await finger("touchEnd");
    await expect(video).toHaveJSProperty("playbackRate", 1.25);
    await hold();
    await finger("touchMove", 330);
    const ring = viewer.locator("[data-hold-ring]");
    await expect(ring).toHaveAttribute("stroke-width", /^(1\.[6-9]|2|3)/);
    const arc = Number(await ring.getAttribute("stroke-dashoffset"));
    expect(arc).toBeGreaterThan(0);
    expect(arc).toBeLessThan(1);
    await finger("touchCancel");
    await expect(video).toHaveJSProperty("playbackRate", 1.25);
    await hold();
    await finger("touchMove", 405);
    await finger("touchEnd");
    await expect(viewer.getByRole("button", { name: "解除 2 倍速锁定" })).toBeVisible();
    await expect(video).toHaveJSProperty("playbackRate", 2);
    await hold(true);
    await finger("touchMove", 408);
    await finger("touchEnd");
    await expect(video).toHaveJSProperty("playbackRate", 1.25);
    await expect(viewer.getByRole("button", { name: "解除 2 倍速锁定" })).toHaveCount(0);
    await expect(page).toHaveURL(/#media-101-1$/);
    await expect(viewer.locator("[data-video-controls]")).toHaveAttribute("data-video-controls", "open");
    await expect(video).toHaveJSProperty("paused", false);
    await cdp.detach();
  });

  test("从评论抽屉进入回复详情只需返回一次即可继续读时间线", async ({ page }) => {
    const { viewer, cdp } = await open(page);
    const reply = {
      id: "350", replyTo: "101", author: { id: "99", name: "北山", handle: "north" },
      media: [], kind: "reply", text: "@reader 一起看日落",
    };
    await page.route("**/api/posts/101*", (r) =>
      r.fulfill({ json: { post: { id: "101" }, replies: [reply] } }));
    await page.route("**/api/posts/350*", (r) =>
      r.fulfill({ json: { post: reply, parent: null, replies: [], versions: [] } }));
    await viewer.getByRole("link", { name: "查看已归档回复" }).first().tap();
    await viewer.getByRole("link", { name: "一起看日落" }).tap();
    await expect(page.locator("#focused-post")).toContainText("一起看日落");
    await expect(page).toHaveURL(/\/posts\/350$/);
    await page.goBack();
    await expect(page).toHaveURL(/\/$/);
    await expect(viewer).toBeHidden();
    await expect(page.getByText("阅读记录 0", { exact: true })).toBeVisible();
    await cdp.detach();
  });

  test("打开评论只缩小视频，独立滚动、下拉和系统返回都保留同一播放器", async ({ page }) => {
    const { viewer, video, cdp, finger } = await open(page);
    const before = await video.elementHandle();
    let requests = 0;
    await page.route("**/api/posts/101*", (r) => {
      requests++;
      return r.fulfill({ json: { post: { id: "101" }, replies: Array.from({ length: 16 }, (_, i) => ({
        id: String(1000 + i), replyTo: "101", author: { id: "5", name: "读者", handle: "book" },
        media: [], kind: "reply", text: "@reader 阅读反馈 " + i,
      })) } });
    });
    const button = viewer.getByRole("link", { name: "查看已归档回复" }).first();
    const comments = viewer.getByRole("complementary", { name: "帖子和回复" });
    expect(requests).toBe(0);
    await button.tap();
    await expect(comments).toBeVisible({ timeout: 2000 });
    await expect(comments.getByText("阅读反馈 0", { exact: true })).toBeVisible();
    const y = (await comments.boundingBox()).y;
    expect(y).toBeGreaterThan(180);
    expect(y).toBeLessThan(356);
    expect((await video.boundingBox()).height).toBeLessThanOrEqual(y);
    await comments.getByText("阅读反馈 14", { exact: true }).scrollIntoViewIfNeeded();
    await expect(video).toHaveJSProperty("paused", false);
    await viewer.getByRole("button", { name: "暂停", exact: true }).tap();
    await expect(video).toHaveJSProperty("paused", true);
    await viewer.getByRole("button", { name: "播放", exact: true }).tap();
    const handle = await comments.getByRole("button", { name: "关闭评论" }).boundingBox();
    await finger("touchStart", handle.y + 10);
    await finger("touchMove", handle.y + 125);
    await finger("touchEnd");
    await expect(comments).toBeHidden();
    await expect(viewer).toBeVisible();
    await button.tap();
    await expect(comments).toBeVisible();
    await page.goBack();
    await expect(comments).toBeHidden();
    await expect(viewer).toBeVisible();
    expect(requests).toBe(1);
    expect(await video.evaluate((v, old) => old === v, before)).toBe(true);
    await expect(video).toHaveJSProperty("paused", false);
    await page.goBack();
    await expect(viewer).toBeHidden();
    await expect(page).toHaveURL(/\/$/);
    await cdp.detach();
  });
});
