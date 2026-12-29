import { test, expect } from "./reader-fixture";
import { clip } from "./clip";

// Exercise the geometry of desktop dialogs with a real scrollbar gutter.
test.use({ launchOptions: { ignoreDefaultArgs: ["--hide-scrollbars"] } });

async function library(page) {
  const posts = [1, 2, 3, 4, 5, 6].map((n) => ({
    id: String(n),
    kind: "original",
    createdAt: "2024-02-01T13:00:00Z",
    text: "片段 " + n,
    author: { id: String(n), handle: "reader" + n, name: "读者" + n },
    media: [
      {
        id: String(100 + n),
        kind: n === 2 ? "image" : "video",
        width: 400,
        height: n === 2 ? 500 : 225,
        alt: "画面" + n,
        url: n === 3 ? null : "/api/media/" + (100 + n),
      },
    ],
  }));
  posts[4].media.push(
    { ...posts[1].media[0], id: "108", alt: "附图" },
    { ...posts[0].media[0], id: "109", url: "/api/media/109" },
  );
  const marks = [],
    cursors = [];
  await page.route("**/api/**", (route) => {
    const { pathname, searchParams } = new URL(route.request().url());
    if (pathname === "/api/feed") {
      const cursor = searchParams.get("cursor");
      if (cursor) cursors.push(cursor);
      return route.fulfill({
        json: {
          posts: cursor
            ? posts.slice(4)
            : [...posts.slice(0, 4), { ...posts[0], eventId: "duplicate" }],
          nextCursor: cursor ? null : "next",
        },
      });
    }
    if (pathname === "/api/media/102")
      return route.fulfill({
        contentType: "image/svg+xml",
        body: '<svg xmlns="http://www.w3.org/2000/svg" width="400" height="500"><rect width="400" height="500" fill="teal"/></svg>',
      });
    if (pathname.startsWith("/api/media/"))
      return route.fulfill({ contentType: "video/webm", body: clip });
    if (pathname.endsWith("/marks")) marks.push(pathname);
    if (pathname === "/api/accounts")
      return route.fulfill({ json: { accounts: [] } });
    return route.fulfill({
      json: {
        posts: posts.length,
        accounts: 1,
        targets: [],
        jobs: [],
        replies: [],
        versions: [],
      },
    });
  });
  await page.goto("/");
  return {
    marks,
    cursors,
    viewer: page.getByRole("dialog", { name: "媒体查看器" }),
  };
}
async function flick(page, from, to, cancel = false) {
  const cdp = await page.context().newCDPSession(page);
  try {
    for (let i = 0; i <= 6; i++)
      await cdp.send("Input.dispatchTouchEvent", {
        type: i ? "touchMove" : "touchStart",
        touchPoints: [{ x: 154, y: from + ((to - from) * i) / 6, id: 1 }],
      });
    await cdp.send("Input.dispatchTouchEvent", {
      type: cancel ? "touchCancel" : "touchEnd",
      touchPoints: [],
    });
  } finally {
    await cdp.detach();
  }
}
test.describe("竖屏媒体", () => {
  test.use({
    hasTouch: true,
    isMobile: true,
    viewport: { width: 390, height: 844 },
  });
  test("小屏减少动态时滑动切换、边界回弹，首条下拉关闭", async ({ page }) => {
    await page.setViewportSize({ width: 320, height: 640 });
    await page.emulateMedia({ reducedMotion: "reduce" });
    const { viewer } = await library(page);
    await page
      .getByRole("button", { name: "播放视频", exact: true })
      .first()
      .tap();
    await page.getByRole("button", { name: "展开视频" }).first().tap();
    await expect(viewer).toBeVisible();
    expect(await viewer.evaluate((el) => el.scrollWidth)).toBe(320);
    await flick(page, 365, 346);
    await expect(page).toHaveURL(/#media-1-1$/);
    await flick(page, 430, 158);
    await expect(page).toHaveURL(/#media-4-1$/);
    await flick(page, 158, 435);
    await expect(page).toHaveURL(/#media-1-1$/);
    await flick(page, 158, 435);
    await expect(viewer).toBeHidden();
  });
  test("上下滑动跳过图片和未保存项目，跨页且回退只关闭一层", async ({
    page,
  }) => {
    const { viewer, marks, cursors } = await library(page);
    const inline = page.locator("article video").first();
    await expect.poll(() => inline.evaluate((v) => v.paused)).toBe(false);
    await inline.tap();
    await expect(page).toHaveURL(/#media-1-1$/);
    const y = await page.evaluate(() => scrollY);
    await flick(page, 490, 224, true);
    await expect(page).toHaveURL(/#media-1-1$/);
    await flick(page, 490, 224);
    await expect(page).toHaveURL(/#media-4-1$/);
    await expect(viewer.locator("video")).toHaveAttribute(
      "src",
      "/api/media/104?viewer=1",
    );
    await expect
      .poll(() => viewer.locator("video").evaluate((v) => v.paused))
      .toBe(false);
    await expect
      .poll(() =>
        page
          .locator("video")
          .evaluateAll((v) => v.filter((el) => !el.paused).length),
      )
      .toBe(1);
    await viewer.getByRole("button", { name: "喜欢这条帖子" }).tap();
    await expect.poll(() => marks).toEqual(["/api/posts/4/marks"]);
    await flick(page, 490, 224);
    await expect(page).toHaveURL(/#media-5-1$/);
    expect(cursors).toEqual(["next"]);
    await flick(page, 490, 224);
    await expect(page).toHaveURL(/#media-5-3$/);
    await flick(page, 215, 498);
    await expect(page).toHaveURL(/#media-5-1$/);
    await page.goBack();
    await expect(viewer).toBeHidden();
    await expect(page).toHaveURL(/\/$/);
    await expect.poll(() => page.evaluate(() => scrollY)).toBe(y);
  });

  test("滑动中作者、正文、互动和进度与画面同位移，取消后一起复位", async ({
    page,
  }) => {
    const { viewer } = await library(page);
    await page.locator("article video").first().tap();
    const cdp = await page.context().newCDPSession(page);
    const parts = [
      viewer.locator("video"),
      viewer.getByText("@reader1", { exact: true }),
      viewer.getByText("片段 1", { exact: true }),
      viewer.getByRole("group", { name: "帖子操作" }),
      viewer.getByRole("slider", { name: "播放进度" }),
    ];
    await expect(parts[3]).toBeVisible();
    const positions = async () =>
      Promise.all(
        parts.map(async (part) => Math.round((await part.boundingBox()).y)),
      );
    const original = await positions();
    try {
      for (const [start, dy] of [
        [350, -116],
        [340, 82],
        [original[1] + 3, -104],
      ]) {
        for (let step = 0; step <= 4; step++) {
          await cdp.send("Input.dispatchTouchEvent", {
            type: step ? "touchMove" : "touchStart",
            touchPoints: [{ x: 110, y: start + (dy * step) / 4, id: 1 }],
          });
        }
        await expect.poll(positions).toEqual(original.map((y) => y + dy));
        await cdp.send("Input.dispatchTouchEvent", {
          type: "touchCancel",
          touchPoints: [],
        });
        await expect.poll(positions).toEqual(original);
        await expect(page).toHaveURL(/#media-1-1$/);
      }
    } finally {
      await cdp.detach();
    }
    await flick(page, 485, 200);
    await expect(viewer.getByText("@reader4", { exact: true })).toBeVisible();
    await expect(viewer.getByText("片段 4", { exact: true })).toBeVisible();
    await expect(parts[4]).toBeVisible();
    await expect(viewer.getByRole("group", { name: "帖子操作" })).toHaveCount(
      1,
    );
  });
  test("单图以全屏中点居中，轻触收起和唤回工具，双击局部放大", async ({
    page,
  }) => {
    const { viewer } = await library(page);
    await page.getByRole("button", { name: "查看图片 1" }).first().tap();
    const close = viewer.getByRole("button", { name: "关闭媒体" });
    const img = viewer.getByRole("img", { name: "画面2" });
    await expect(img).toBeVisible();
    expect((await img.boundingBox()).height).toBe(844);
    await page.touchscreen.tap(160, 333);
    await expect(close).toHaveCount(0);
    await page.waitForTimeout(330);
    await page.touchscreen.tap(160, 333);
    await expect(close).toBeVisible();
    await viewer.getByRole("button", { name: "更多媒体操作" }).tap();
    await expect(
      viewer.getByRole("link", { name: "下载当前媒体" }),
    ).toBeVisible();
    await viewer.getByRole("button", { name: "更多媒体操作" }).tap();
    await page.touchscreen.tap(95, 284);
    await page.touchscreen.tap(95, 284);
    await expect.poll(async () => (await img.boundingBox()).width).toBe(780);
    await expect
      .poll(async () => (await img.boundingBox()).x)
      .toBeCloseTo(-95, 0);
    await close.tap();
    await expect(viewer).toBeHidden();
  });
});
test("键盘切换视频时右栏、链接和返回记录跟随当前帖子", async ({ page }) => {
  const { viewer } = await library(page);
  const first = page.locator("article video").first();
  await first.hover();
  await page.getByRole("button", { name: "展开视频" }).first().click();
  await expect(viewer).toBeVisible();
  await page.keyboard.press("ArrowDown");
  await expect(page).toHaveURL(/#media-4-1$/);
  const side = viewer.getByRole("complementary");
  await expect(side.getByRole("link", { name: "打开帖子" })).toHaveAttribute(
    "href",
    "/posts/4",
  );
  await viewer.getByRole("button", { name: "上一个视频" }).click();
  await expect(page).toHaveURL(/#media-1-1$/);
  await viewer.locator("video").hover();
  await page.mouse.wheel(0, 95);
  await page.mouse.wheel(0, 80);
  await expect(page).toHaveURL(/#media-4-1$/);
  await viewer.getByRole("button", { name: "上一个视频" }).click();
  await expect(page).toHaveURL(/#media-1-1$/);
  await page.keyboard.press("Escape");
  await expect(viewer).toBeHidden();
});

test("桌面滚轮换帖时面板保持原位，加载中的回复由当前帖的回复替换", async ({
  page,
}) => {
  const { viewer } = await library(page);
  const reply = (id) => ({
    id: String(100 + id),
    author: { id: "73", name: "山野", handle: "hills" },
    kind: "reply",
    text: "回复 " + id,
    media: [],
  });
  const pending = Promise.withResolvers();
  await page.route("**/api/posts/1", (route) =>
    route.fulfill({
      json: { replies: Array.from({ length: 24 }, (_, i) => reply(i)) },
    }),
  );
  await page.route("**/api/posts/4", async (route) => {
    await pending.promise;
    await route.fulfill({ json: { replies: [reply(42)] } });
  });
  await page.locator("article video").first().hover();
  await page.getByRole("button", { name: "展开视频" }).first().click();
  const side = viewer.getByRole("complementary", { name: "帖子和回复" });
  await expect(side.getByText("回复 23")).toBeAttached();
  await side.evaluate(async (el) => {
    await Promise.all(el.getAnimations().map((a) => a.finished));
    el.scrollTop = 300;
  });
  await expect(side).toHaveJSProperty("scrollTop", 300);
  const initial = await side.boundingBox();
  const original = await side.elementHandle();
  try {
    await viewer.locator("video").hover();
    await page.mouse.wheel(0, 100);
    await expect(page).toHaveURL(/#media-4-1$/);
    expect(await original.evaluate((el) => el.isConnected)).toBe(true);
    expect(await side.boundingBox()).toEqual(initial);
    await expect(side).toHaveJSProperty("scrollTop", 0);
    await expect(side.getByText("片段 4")).toBeVisible();
    await expect(side.getByText("回复 23")).toHaveCount(0);
    await expect(
      side.getByRole("status", { name: "正在读取回复" }),
    ).toBeVisible();
  } finally {
    pending.resolve();
  }
  await expect(side.getByText("回复 42")).toBeVisible();
  await expect(side.getByRole("status", { name: "正在读取回复" })).toHaveCount(
    0,
  );
  expect(await side.boundingBox()).toEqual(initial);
  const author = side.getByRole("link", { name: "查看作者主页" });
  await expect(author).toHaveAttribute("href", "/authors/73");
  await expect(side.getByText("回复 42")).toHaveAttribute("href", "/posts/142");
  await side.getByText("山野", { exact: true }).click();
  await expect(page).toHaveURL(/\/authors\/73$/);
  await expect(viewer).toBeHidden();
});

for (const kind of ["视频", "图片"]) {
  test("桌面单击" + kind + "只切换媒体工具，右栏继续可用", async ({ page }) => {
    const { viewer } = await library(page);
    if (kind === "视频") {
      await page.locator("article video").first().hover();
      await page.getByRole("button", { name: "展开视频" }).first().click();
    } else {
      await page.getByRole("button", { name: "查看图片 1" }).first().click();
    }
    const side = viewer.getByRole("complementary", { name: "帖子和回复" });
    const media =
      kind === "视频"
        ? viewer.locator("video")
        : viewer.getByRole("img", { name: "画面2" });
    const close = viewer.getByRole("button", { name: "关闭媒体" });
    await expect(close).toBeVisible();
    await side.evaluate((el) =>
      Promise.all(el.getAnimations().map((a) => a.finished)),
    );
    const initial = await side.boundingBox();
    const frame = await media.boundingBox();
    await media.click();
    await expect(close).toBeHidden();
    await expect(side).toBeVisible();
    expect(await side.boundingBox()).toEqual(initial);
    expect(await media.boundingBox()).toEqual(frame);
    await side.getByRole("button", { name: "分享帖子" }).click();
    await expect(page.getByRole("dialog", { name: "分享帖子" })).toBeVisible();
    await page.keyboard.press("Escape");
    await expect(viewer).toBeVisible();
    await media.click();
    await expect(close).toBeVisible();
    expect(await side.boundingBox()).toEqual(initial);
    expect(await media.boundingBox()).toEqual(frame);
    if (kind === "图片") {
      await media.dblclick();
      await expect(
        viewer.getByRole("button", { name: "还原图片" }),
      ).toBeVisible();
      expect((await media.boundingBox()).width).toBe(frame.width * 2);
    }
  });
}

test("桌面分享和更多菜单贴近按钮边缘，弹出和关闭都不改变页面宽度", async ({
  page,
}) => {
  await library(page);
  const article = page.getByRole("article").first();
  for (const [label, name] of [
    ["分享帖子", "分享帖子"],
    ["更多帖子操作", "帖子操作"],
  ]) {
    const button = article.getByRole("button", { name: label });
    await button.scrollIntoViewIfNeeded();
    const before = await article.boundingBox();
    const anchor = await button.boundingBox();
    await button.click();
    const dialog = page.getByRole("dialog", { name, exact: true });
    await expect(dialog).toBeVisible();
    const box = await dialog.boundingBox();
    expect(await article.boundingBox()).toEqual(before);
    expect(Math.abs(box.x + box.width - anchor.x - anchor.width)).toBeLessThan(
      2,
    );
    const gap = Math.max(
      box.y - anchor.y - anchor.height,
      anchor.y - box.y - box.height,
    );
    expect(gap).toBeGreaterThanOrEqual(0);
    expect(gap).toBeLessThanOrEqual(8);
    await page.keyboard.press("Escape");
    await expect(button).toBeFocused();
    expect(await article.boundingBox()).toEqual(before);
  }
});
