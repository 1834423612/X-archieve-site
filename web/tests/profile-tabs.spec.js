import { expect, test } from "./reader-fixture";
import { serveClip } from "./clip";

const author = { id: "31", name: "河岸", handle: "river", count: 120 };
const position = (page) => page.evaluate(() => window.scrollY);
const timeline = (page) => page.getByRole("navigation", { name: "作者时间线" });
const tab = (page, name) =>
  timeline(page).getByRole("link", { name, exact: true });
const row = (page, id) => page.locator('article[data-post-id="' + id + '"]');


test("资料与首屏并行，按需续页，不额外预取作者排行", async ({ page }) => {
  const gate = Promise.withResolvers();
  const reads = [];
  const posts = Array.from({ length: 58 }, (_, n) => ({
    id: String(n + 1), eventId: String(500 + n), author, kind: "original",
    text: "时间线 " + n, createdAt: "2026-01-01T12:00:00Z", media: [],
  }));
  await page.route("**/api/**", async (route) => {
    const { pathname, searchParams: params } = new URL(route.request().url());
    const ok = (json) => route.fulfill({ json });
    if (pathname === "/api/accounts/31") {
      reads.push("profile");
      await gate.promise;
      return ok({ account: author });
    }
    if (pathname === "/api/accounts") reads.push("directory");
    if (pathname === "/api/feed") {
      const start = Number(params.get("cursor") || 0);
      const limit = Number(params.get("limit") || 40);
      reads.push([params.get("owner"), start, limit, params.get("includeTotal")]);
      return ok({
        posts: posts.slice(start, start + limit),
        nextCursor: start + limit < posts.length ? String(start + limit) : null,
        total: start ? null : posts.length,
      });
    }
    return ok({ accounts: [], posts: 0, targets: [], jobs: [] });
  });
  await page.goto("/authors/31");
  try {
    await expect.poll(() => reads).toContainEqual(["31", 0, 12, null]);
    expect(reads).toContain("profile");
    expect(reads).not.toContain("directory");
    await expect(row(page, 1)).toHaveCount(0);
  } finally {
    gate.resolve();
  }
  const main = page.getByRole("main");
  const more = main.getByRole("button", { name: "加载更多" });
  await expect(row(page, 12)).toBeVisible();
  await expect(row(page, 13)).toHaveCount(0);
  await expect(main.locator("#profile-filters").getByText("58 条结果")).toBeVisible();
  await more.click();
  await expect(row(page, 52)).toBeVisible();
  await more.click();
  await expect(row(page, 58)).toBeVisible();
  await expect(more).toHaveCount(0);
  await expect(main.locator("#profile-filters").getByText("58 条结果")).toBeVisible();
  expect(reads.filter(Array.isArray)).toEqual([
    ["31", 0, 12, null], ["31", 12, 40, "0"], ["31", 52, 40, "0"],
  ]);
  expect(reads).toHaveLength(4);
  expect(await main.locator("article[data-post-id]").evaluateAll(
    (items) => items.map((item) => item.dataset.postId),
  )).toEqual(posts.map((post) => post.id));
});

test("时间线头像打开资料和回复不依赖服务端路由，返回仍然是首页", async ({ page }) => {
  await archive(page);
  await page.goto("/?collection=all");
  await expect(row(page, 100)).toBeVisible();
  const gate = Promise.withResolvers();
  await page.route(/\/authors\/31\?.*_rsc=/, async (route) => {
    await gate.promise;
    return route.continue();
  });
  try {
    await row(page, 100).getByRole("link", { name: "查看作者主页" }).click();
    await expect(timeline(page)).toBeVisible({ timeout: 2500 });
    await tab(page, "回复").click();
    await expect(row(page, 200)).toBeVisible();
    await tab(page, "转帖").click();
    await expect(row(page, 300)).toBeVisible();
    await page.goBack();
    await expect(timeline(page)).toBeVisible();
    await expect(row(page, 100)).toBeVisible();
    await page.goBack();
    await expect(page).toHaveURL(/\/\?collection=all$/);
    await expect(timeline(page)).toHaveCount(0);
    await expect(row(page, 100)).toBeVisible();
  } finally {
    gate.resolve();
  }
});

test("手机隐藏统计侧栏，前后台切换时只刷新当前作者的抓取设置", async ({ page }) => {
  await page.setViewportSize({ width: 390, height: 780 });
  const checks = [];
  await page.route("**/api/**", (route) => {
    const { pathname, searchParams } = new URL(route.request().url());
    if (pathname === "/api/status") checks.push([searchParams.get("summary"), searchParams.get("owner")]);
    return route.fulfill({ json: {
      account: author, accounts: [author], posts: [],
      targets: [{ handle: author.handle, author, state: "waiting" }],
    } });
  });
  await page.goto("/?collection=all");
  const nav = page.getByRole("navigation", { name: "底部导航" });
  await nav.getByRole("link", { name: "归档作者", exact: true }).click();
  await page.locator('[data-reading-item="author-31"] a[href="/authors/31"]').click();
  await expect(page.getByRole("button", { name: "暂停同步" }).first()).toBeVisible();
  expect(checks).toEqual([["target", "31"]]);
  await page.evaluate(() => document.dispatchEvent(new Event("visibilitychange")));
  await expect.poll(() => checks).toEqual([["target", "31"], ["target", "31"]]);
  await nav.getByRole("link", { name: "主页", exact: true }).click();
  await expect(nav.getByRole("link", { name: "主页", exact: true })).toHaveAttribute("aria-current", "page");
  await page.setViewportSize({ width: 1360, height: 780 });
  await expect.poll(() => checks.at(-1)).toEqual(["sidebar", null]);
  expect(checks).toHaveLength(3);
});

test("已展开第二页后，重新核对资料被拒绝时清掉已缓存的作者和续页", async ({ page }) => {
  const state = await archive(page);
  await page.getByRole("button", { name: "加载更多", exact: true }).first().click();
  await expect(row(page, 125)).toBeVisible();
  await tab(page, "回复").click();
  await expect(row(page, 200)).toBeVisible();
  let rejected = 0;
  await page.route("**/api/accounts/31", async (route) => {
    rejected++;
    await route.fulfill({ status: 404, json: { error: "无可见资料" } });
  });
  await page.evaluate(() => window.dispatchEvent(new CustomEvent("archive-captured", {
    detail: { section: "profile", authorId: "31" },
  })));
  await expect.poll(() => rejected).toBeGreaterThan(0);
  await expect(page.getByText("暂无可查看的资料")).toBeVisible({ timeout: 2000 });
  await expect(row(page, 200)).toHaveCount(0);
  await page.goBack();
  await expect(page.getByText("暂无可查看的资料")).toBeVisible();
  await expect(row(page, 125)).toHaveCount(0);
  expect(state.pages).toBe(1);
});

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


test("资料回复成对呈现，翻页不漏上下文，点开有证据的删除提示", async ({ page }) => {
  const profile = { id: "31", name: "河岸", handle: "river", count: 2 };
  const friend = { id: "42", name: "山间", handle: "mountain" };
  const source = { id: "303", eventId: "8303", kind: "reply", replyTo: "200", parentAuthor: profile,
    author: friend, text: "@river 一起读书吧", media: [], createdAt: "2026-12-12T03:00:00Z" };
  const posts = ["303", "304", "305"].map((replyTo, index) => ({
    id: String(401 + index), eventId: String(501 + index), kind: "reply", author: profile, media: [],
    replyTo, parentAuthor: index === 0 ? friend : null, createdAt: "2026-12-12T05:00:00Z",
    text: ["@mountain 已经看完啦", "这是第二条回复", "没有上文"][index],
  }));
  const details = [];
  const reads = [];
  await page.route("**/api/**", (route) => {
    const { pathname, searchParams: params } = new URL(route.request().url());
    const ok = (json) => route.fulfill({ json });
    if (pathname === "/api/accounts/31") return ok({ account: profile });
    if (pathname === "/api/feed" && params.get("kind") === "reply") {
      reads.push(params.get("includeParents"));
      const next = !!params.get("cursor");
      return ok({
        posts: next ? posts.slice(1) : posts.slice(0, 1),
        parents: next ? { 304: { id: "304", unavailable: "suspended" } } : { 303: source },
        total: next ? null : 3, nextCursor: next ? null : "next",
      });
    }
    if (pathname.startsWith("/api/posts/")) {
      details.push(pathname);
      return ok({ post: source, parent: null, parentUnavailable: "deleted",
        versions: [], replies: [posts[0]] });
    }
    return ok({ accounts: [], posts: [], total: 0, targets: [], jobs: [] });
  });
  await page.goto("/authors/31");
  await tab(page, "回复").click();
  await expect(row(page, 303)).toBeVisible();
  await expect(row(page, 303)).toContainText("回复给 @river");
  await expect(row(page, 401).getByText("已经看完啦", { exact: true })).toBeVisible();
  const more = page.getByRole("button", { name: "加载更多" });
  if (await more.isVisible()) await more.click();
  await expect(row(page, 402)).toBeVisible();
  await expect(page.getByRole("note").filter({ hasText: "已停用" })).toBeVisible();
  await expect(page.getByText("上文未归档", { exact: true })).toHaveCount(1);
  expect(reads).toEqual(["1", "1"]);
  expect(details).toEqual([]);
  await row(page, 303).getByText("一起读书吧", { exact: true }).click();
  await expect(page).toHaveURL(/\/posts\/303$/);
  await expect(page.getByRole("note").filter({ hasText: "已被其作者删除" })).toBeInViewport();
  await expect(page.getByText("上文未归档", { exact: true })).toHaveCount(0);
  expect(details).toEqual(["/api/posts/303"]);
  await page.goBack();
  await expect(row(page, 402)).toBeVisible();
  await expect(tab(page, "回复")).toHaveAttribute("aria-current", "page");
});
