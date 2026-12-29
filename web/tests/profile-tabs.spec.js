import { expect, test } from "./reader-fixture";
import { serveClip } from "./clip";

const author = { id: "31", name: "河岸", handle: "river", count: 120 };
const position = (page) => page.evaluate(() => window.scrollY);
const timeline = (page) => page.getByRole("navigation", { name: "作者时间线" });
const tab = (page, name) =>
  timeline(page).getByRole("link", { name, exact: true });
const row = (page, id) => page.locator('article[data-post-id="' + id + '"]');

async function archive(page) {
  const state = {
    latest: false,
    pages: 0,
    profiles: 0,
    navigations: 0,
    clip: false,
  };
  const post = (id) => ({
    id: String(id),
    eventId: String(id + 1000),
    kind: "original",
    author,
    text: "阅读标记 " + id,
    createdAt: "2025-01-01T10:00:00Z",
    media:
      state.clip && id === 210
        ? [
            {
              id: "83",
              kind: "video",
              width: 320,
              height: 180,
              url: "/api/media/83",
            },
          ]
        : [],
  });
  await page.route("**/api/**", (route) => {
    const { pathname, searchParams } = new URL(route.request().url());
    const ok = (json) => route.fulfill({ json });
    if (pathname === "/api/media/83") return serveClip(route);
    if (pathname === "/api/accounts/31") {
      state.profiles++;
      return ok({ account: author });
    }
    if (pathname === "/api/accounts") return ok({ accounts: [author] });
    if (pathname === "/api/feed") {
      const kind = searchParams.get("kind");
      const offset = { original: 100, reply: 200, repost: 300 }[kind];
      if (!offset) return ok({ posts: [] });
      if (searchParams.has("cursor")) {
        state.pages++;
        return ok({
          posts: Array.from({ length: 15 }, (_, i) => post(offset + 20 + i)),
        });
      }
      const posts = Array.from({ length: 20 }, (_, i) => post(offset + i));
      if (kind === "reply" && state.latest) posts.unshift(post(299));
      return ok({ posts, nextCursor: "private-cursor" });
    }
    if (pathname === "/api/posts/227")
      return ok({ post: post(227), replies: [], versions: [] });
    return ok({ posts: 120, accounts: 1, targets: [], jobs: [] });
  });
  await page.goto("/authors/31");
  await expect(row(page, 100)).toBeVisible();
  page.on("request", (request) => {
    const url = new URL(request.url());
    if (url.pathname === "/authors/31" && request.headers().rsc)
      state.navigations++;
  });
  return state;
}

test("切换多个资料标签后视频保持暂停位置和倍速，前进后退仍只留一层", async ({
  page,
}) => {
  const state = await archive(page);
  state.clip = true;
  const length = await page.evaluate(() => history.length);
  await tab(page, "回复").click();
  const video = row(page, 210).locator("video");
  await video.evaluate((el) => el.scrollIntoView({ block: "center" }));
  await expect(video).toHaveJSProperty("duration", 15);
  await expect(video).toHaveJSProperty("paused", false);
  await video.evaluate((el) => {
    el.pause();
    el.currentTime = 7;
    el.playbackRate = 1.5;
  });
  await tab(page, "转帖").click();
  await expect(row(page, 300)).toBeInViewport();
  await tab(page, "回复").click();
  await expect(video).toBeInViewport();
  await expect(video).toHaveJSProperty("currentTime", 7);
  await expect(video).toHaveJSProperty("playbackRate", 1.5);
  await expect(video).toHaveJSProperty("paused", true);
  await page.goBack();
  await expect(tab(page, "帖子")).toHaveAttribute("aria-current", "page");
  await page.goForward();
  await expect(video).toBeInViewport();
  await expect(video).toHaveJSProperty("currentTime", 7);
  expect(await page.evaluate(() => history.length)).toBe(length + 1);
});

test("资料页更新提示浮在顶部，点击前不改变可见帖子和滚动位置", async ({
  page,
}) => {
  const state = await archive(page);
  await tab(page, "回复").click();
  await expect(row(page, 200)).toBeVisible();
  state.latest = true;
  await page.evaluate(() => window.dispatchEvent(new Event("focus")));
  const notice = page.getByRole("button", { name: "显示 1 条帖子" });
  await expect(notice).toBeInViewport();
  expect((await notice.boundingBox()).y).toBeLessThan(150);
  await expect(row(page, 299)).toHaveCount(0);
  expect(await position(page)).toBe(0);
  await notice.click();
  await expect(row(page, 299)).toBeInViewport();
});

test("同页切换不让整个资料栏一起闪烁", async ({ page }) => {
  await archive(page);
  const layer = page.locator("[data-reading-layer]");
  await layer.evaluate((el) => {
    window.profileHeader = el.querySelector("[data-profile-cover]");
    window.profileOpacity = [];
    function sample() {
      window.profileOpacity.push(Number(getComputedStyle(el).opacity));
      window.profileFrame = requestAnimationFrame(sample);
    }
    sample();
  });
  await tab(page, "回复").click();
  await expect(row(page, 200)).toBeVisible();
  const result = await layer.evaluate(async (el) => {
    await new Promise(requestAnimationFrame);
    cancelAnimationFrame(window.profileFrame);
    return {
      retained: el.contains(window.profileHeader),
      opacity: Math.min(...window.profileOpacity),
    };
  });
  expect(result).toEqual({ retained: true, opacity: 1 });
});

for (const width of [390, 1280]) {
  test(
    width + " 资料页局部切换五个标签，短列表也保留封面折叠位置",
    async ({ page }) => {
      await page.setViewportSize({ width, height: 760 });
      const state = await archive(page);
      await page.evaluate(() => window.scrollTo(0, 142));
      const length = await page.evaluate(() => history.length);
      const before = (await timeline(page).boundingBox()).y;
      const active = tab(page, "帖子");
      const line = active.locator(".tab-line");
      await expect(line).toHaveCSS("height", width < 680 ? "3px" : "4px");
      if (width >= 680) {
        await expect(line).toHaveCSS("background-color", "rgb(29, 155, 240)");
        const label = active.getByText("帖子", { exact: true }).last();
        await expect
          .poll(async () => (await line.boundingBox()).width)
          .toBeCloseTo((await label.boundingBox()).width, 0);
      }
      for (const name of ["回复", "转帖", "文章", "媒体", "帖子"]) {
        await tab(page, name).click();
        await expect(tab(page, name)).toHaveAttribute("aria-current", "page");
        await expect(page.getByText("读取中…", { exact: true })).toHaveCount(0);
        await expect.poll(() => position(page)).toBe(142);
        const tabs = await timeline(page).boundingBox();
        expect(tabs.y).toBeCloseTo(before);
        const filter = await page
          .getByRole("button", { name: "筛选条件" })
          .boundingBox();
        const sort = await page
          .getByRole("combobox", { name: "排列顺序" })
          .boundingBox();
        expect(tabs.x + tabs.width - filter.x - filter.width).toBeCloseTo(8);
        expect(filter.x - sort.x - sort.width).toBeCloseTo(12);
        expect(filter.y + filter.height / 2).toBeCloseTo(
          sort.y + sort.height / 2,
          0,
        );
      }
      expect(await page.evaluate(() => history.length)).toBe(length + 1);
      expect(state.navigations).toBe(0);
      expect(state.profiles).toBe(1);
    },
  );

  test(
    width + " 吸顶切换复用深页，保留游标和位置，点新帖提示才换内容",
    async ({ page }) => {
      await page.setViewportSize({ width, height: 760 });
      const state = await archive(page);
      const center = (id) =>
        row(page, id).evaluate((el) => el.scrollIntoView({ block: "center" }));
      await center(114);
      const original = await position(page);
      await expect(timeline(page)).toBeInViewport();
      const dock = (await timeline(page).boundingBox()).y;
      await tab(page, "回复").click();
      await expect(row(page, 200)).toBeInViewport();
      expect((await timeline(page).boundingBox()).y).toBeCloseTo(dock);
      await page.getByRole("button", { name: "加载更多" }).click();
      await center(227);
      const replies = await position(page);
      await tab(page, "文章").click();
      await expect(tab(page, "文章")).toHaveAttribute("aria-current", "page");
      await expect(row(page, 227)).toHaveCount(0);
      expect((await timeline(page).boundingBox()).y).toBeCloseTo(dock);
      state.latest = true;
      await tab(page, "回复").click();
      await expect(row(page, 227)).toBeInViewport();
      await expect.poll(() => position(page)).toBe(replies);
      const notice = page.getByRole("button", { name: "显示 1 条帖子" });
      await expect(notice).toBeInViewport();
      await expect(row(page, 299)).toHaveCount(0);
      await row(page, 227).click({ position: { x: 7, y: 12 } });
      await expect(page).toHaveURL(/posts\/227$/);
      await page.goBack();
      await expect(tab(page, "回复")).toHaveAttribute("aria-current", "page");
      await expect.poll(() => position(page)).toBe(replies);
      await expect(notice).toBeInViewport();
      expect(state.profiles).toBe(1);
      expect(state.pages).toBe(1);
      expect(
        await page.evaluate(() => JSON.stringify(history.state)),
      ).not.toContain("private-cursor");
      await notice.click();
      await expect(row(page, 299)).toBeInViewport();
      await expect(notice).toHaveCount(0);
      await page.goBack();
      await expect(tab(page, "帖子")).toHaveAttribute("aria-current", "page");
      await expect.poll(() => position(page)).toBe(original);
      await expect(row(page, 114)).toBeInViewport();
    },
  );
}
