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
