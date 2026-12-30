import { expect, test } from "./reader-fixture";

const author = { id: "7", name: "林清", handle: "lin", count: 40 };
const posts = Array.from({ length: 24 }, (_, i) => ({
  id: String(100 + i),
  author,
  kind: "original",
  text: "夏日记录 " + i + "\n森林里，叶子漫天飞舞。",
  metrics: { likes: 123, replies: 2, bookmarks: 3, reposts: 12, views: 1912 },
  media: [],
}));
test.use({ hasTouch: true, viewport: { width: 390, height: 810 } });

test.beforeEach(async ({ page }) => {
  await page.route("**/api/**", (route) => {
    const path = new URL(route.request().url()).pathname;
    const data = {
      "/api/accounts/7": { account: author },
      "/api/accounts": { accounts: [author] },
      "/api/feed": { posts },
      "/api/status": {
        accounts: 1,
        posts: posts.length,
        jobs: [],
        targets: [],
      },
      "/api/posts/108": { post: posts[8], replies: [], versions: [] },
    };
    return route.fulfill({ json: data[path] || {} });
  });
  await page.goto("/authors/7");
  await page
    .locator('article[data-post-id="108"]')
    .evaluate((el) => el.scrollIntoView({ block: "center" }));
});

test("卡片中心展开，返回第一帧在同一个左侧位置可再次打开", async ({ page }) => {
  const row = page.locator('article[data-post-id="108"]');
  const box = await row.boundingBox();
  await page.evaluate(() => {
    const animate = Element.prototype.animate;
    window.framesSeen = [];
    Element.prototype.animate = function (keys, options) {
      const motion = animate.call(this, keys, options);
      if (this.matches("main,[data-reading-layer]")) {
        window.framesSeen.push(keys[0]);
        motion.pause();
        motion.currentTime = 0;
      }
      return motion;
    };
  });
  const open = () => page.touchscreen.tap(6, box.y + 27);
  await open();
  await expect(page.locator("#focused-post")).toBeAttached();
  const first = await page.evaluate(() => window.framesSeen.at(-1));
  expect(first.clipPath).toMatch(/^inset/);
  expect(first.transform).toBeUndefined();
  expect(first.opacity).toBeLessThan(1);
  await page.goBack();
  await expect(row).toBeInViewport();
  await expect
    .poll(async () => (await row.boundingBox()).y)
    .toBeCloseTo(box.y, 0);
  expect((await row.boundingBox()).x).toBe(0);
  await open();
  await expect(page).toHaveURL(/posts\/108$/);
});

test("点开已见帖子即刻显示正文，只为回复占位，短时间重开复用详情", async ({ page }) => {
  const row = page.locator('article[data-post-id="108"]');
  const detail = page.locator("#focused-post");
  const box = await row.boundingBox();
  let requests = 0;
  const navigations = [];
  page.on("request", (request) => {
    if (new URL(request.url()).pathname === "/posts/108" &&
        (request.isNavigationRequest() || request.headers().rsc))
      navigations.push(request.url());
  });
  let release;
  const wait = new Promise((resolve) => { release = resolve; });
  await page.route("**/api/posts/108", async (route) => {
    requests++;
    await wait;
    await route.fulfill({ json: {
      post: posts[8], versions: [],
      replies: [{ ...posts[3], replyTo: "108", text: "第一条归档回复" }],
    } });
  });
  try {
    await page.touchscreen.tap(8, box.y + 71);
    await expect(detail).toContainText(posts[8].text, { timeout: 1800 });
    await expect(page.locator('#replies[aria-busy="true"]')).toBeVisible();
    await expect(page.getByText("尚未归档回复。")).toHaveCount(0);
    await expect(page.locator("#versions")).toHaveCount(0);
    await expect.poll(() => requests).toBe(1);
    await detail.evaluate((el) => { window.originalPostNode = el; });
  } finally {
    release();
  }
  await expect(page.getByText("第一条归档回复")).toBeVisible();
  expect(await detail.evaluate((el) => window.originalPostNode === el)).toBe(true);
  await page.goBack();
  await expect(row).toBeInViewport();
  await row.locator("header time").click();
  await expect(page.getByText("第一条归档回复")).toBeVisible();
  expect(navigations).toEqual([]);
  expect(requests).toBe(1);
  expect(await page.evaluate(() => JSON.stringify(history.state))).not.toContain("夏日记录");
});

test("进入嵌套回复再逐级返回，拒绝访问后清除此前的详情副本", async ({ page }) => {
  let allowed = true;
  const post = page.locator("#focused-post");
  const open = () => page.locator('[data-post-id="108"] [data-post-body] p').first().click();
  await page.route("**/api/posts/108", (route) =>
    allowed
      ? route.fulfill({ json: {
          post: posts[8], replies: [{ ...posts[9], replyTo: "108", text: "一条回复" }], versions: [],
        } })
      : route.fulfill({ status: 403, json: { detail: "授权已取消" } }),
  );
  await page.route("**/api/posts/109", (route) =>
    route.fulfill({ json: { post: posts[9], replies: [], versions: [] } }),
  );
  await open();
  await expect(page.getByText("一条回复")).toBeVisible();
  await page.goBack();
  await open();
  await page.getByText("一条回复").click();
  await expect(post).toHaveAttribute("data-post-id", "109");
  allowed = false;
  await page.goBack();
  await expect(page.getByText("授权已取消")).toBeVisible();
  await expect(post).toHaveCount(0);
  await page.goBack();
  await expect(page).toHaveURL(/authors\/7$/);
  await open();
  await expect(page.getByText("授权已取消")).toBeVisible();
  await expect(page.getByText("一条回复")).toHaveCount(0);
});

test("等待回复时可先打开历史，离开作者页后只更新已改动的详情", async ({ page }) => {
  const exceptions = [];
  page.on("pageerror", (error) => exceptions.push(error.message));
  let release;
  const wait = new Promise((resolve) => { release = resolve; });
  let text = "原始内容";
  let reads = 0;
  await page.route("**/api/posts/108", async (route) => {
    reads++;
    await wait;
    await route.fulfill({ json: {
      post: { ...posts[8], text, metrics: {} }, replies: [], versions: [],
    } });
  });
  await page.route("**/api/feed**", (route) =>
    route.fulfill({ json: { posts: [{ ...posts[8], metrics: {} }] } }));
  await page.goto("/");
  await page.locator('[data-post-id="108"] [data-post-body] p').first().click();
  const detail = page.locator("#focused-post");
  try {
    await detail.getByRole("link", { name: "查看帖子历史" }).click();
    await expect(page).toHaveURL(/posts\/108#versions$/);
  } finally {
    release();
  }
  await expect(page.locator("#versions[open]")).toBeVisible();
  await expect(detail).toContainText(text);
  await detail.getByRole("link", { name: "查看作者主页" }).click();
  await expect(page).toHaveURL(/authors\/7$/);
  text = "正文已修订";
  await page.goBack();
  await expect(detail).toContainText(text);
  expect(reads).toBe(2);
  expect(exceptions).toEqual([]);
});

test("详情回复只省略开头的对应作者，打开该回复时仍显示归档原文", async ({ page }) => {
  const child = {
    ...posts[9], replyTo: "108", kind: "reply", parentAuthor: author,
    author: { id: "8", name: "小满", handle: "X_man" },
    text: "@LiN @guest 周末去哪里？ 再问 @lin",
  };
  const replies = [
    child,
    { ...posts[10], replyTo: "109", text: "@x_MAN：去海边" },
    { ...posts[11], replyTo: "108", text: "@lin_2 这位也来吗？" },
    { ...posts[14], replyTo: "108", parentAuthor: null, text: "@lin 还能看到这条吗？" },
    { ...posts[12], replyTo: "108", text: "@lin" },
    { ...posts[13], replyTo: "108", text: "@lin", media: [
      { id: "501", kind: "photo", url: "/img/test.jpg" },
    ] },
  ];
  await page.route("**/api/posts/108", (route) =>
    route.fulfill({ json: { post: posts[8], replies, versions: [] } }),
  );
  await page.route("**/api/posts/109", (route) =>
    route.fulfill({ json: { post: child, parent: posts[8], replies: [], versions: [] } }),
  );
  await page.locator('[data-post-id="108"] [data-post-body] p').first().click();
  const body = (id) => page.locator(`#replies [data-post-id="${id}"] [data-post-body]`);
  await expect(body(109).locator("p")).toHaveText("@guest 周末去哪里？ 再问 @lin");
  await expect(body(109).locator("p a")).toHaveText(["@guest", "@lin"]);
  await expect(body(110).locator("p")).toHaveText("去海边");
  await expect(body(111).locator("p")).toHaveText("@lin_2 这位也来吗？");
  await expect(body(114).locator("p")).toHaveText("还能看到这条吗？");
  await expect(body(112)).toContainText("回复了此帖");
  await expect(body(113).locator("p")).toHaveCount(0);
  await body(109).locator("p").click({ position: { x: 110, y: 10 } });
  await expect(page.locator("#focused-post")).toContainText(child.text);
  await page.goBack();
  await expect(body(109).locator("p")).toHaveText("@guest 周末去哪里？ 再问 @lin");
});

test("打开作者后立即返回也会重新核对当前详情", async ({ page }) => {
  let reads = 0;
  await page.route("**/api/posts/108", (route) => {
    reads++;
    return route.fulfill({ json: {
      post: { ...posts[8], text: "正文版本 " + reads }, replies: [], versions: [],
    } });
  });
  await page.locator('[data-post-id="108"] [data-post-body] p').first().click();
  const detail = page.locator("#focused-post");
  await expect(detail).toContainText("正文版本 1");
  const client = await page.context().newCDPSession(page);
  await client.send("Emulation.setCPUThrottlingRate", { rate: 8 });
  await detail.getByRole("link", { name: "查看作者主页" }).evaluate((el) => {
    el.click();
    if (location.pathname !== "/authors/7") throw new Error("wrong profile URL");
    history.back();
  });
  await expect(page).toHaveURL(/posts\/108$/);
  await expect(detail).toContainText("正文版本 2", { timeout: 4000 });
  await client.detach();
  expect(reads).toBe(2);
});

test("资料流的浏览量排在喜欢和书签之间，六个图标同排且计数可见", async ({ page }) => {
  const post = page.locator('article[data-post-id="108"]');
  const footer = post.locator("footer");
  const views = footer.getByTitle("抓取时的浏览量", { exact: true });
  await expect(views).toBeVisible();
  await expect(post.locator("header").getByTitle("抓取时的浏览量")).toHaveCount(0);
  for (const width of [320, 390, 1280]) {
    await page.setViewportSize({ width, height: 800 });
    const icons = await footer.locator("svg:visible").evaluateAll((nodes) =>
      nodes.map((el) => {
        const { x, y, width, height } = el.getBoundingClientRect();
        return { x: x + width / 2, y: y + height / 2 };
      }),
    );
    expect(icons).toHaveLength(6);
    const chart = await views.locator("svg").boundingBox();
    expect(chart.x + chart.width / 2).toBeCloseTo(icons[3].x);
    for (const icon of icons) expect(icon.y).toBeCloseTo(icons[0].y);
    const gaps = icons.slice(1).map(({ x }, i) => x - icons[i].x);
    // Keep the four metrics on one rhythm. The two uncounted actions
    // at the right edge are one touch target apart, also on desktop.
    const equal = gaps.slice(0, 4);
    expect(Math.max(...equal) - Math.min(...equal)).toBeLessThan(1);
    expect(Math.min(...equal)).toBeGreaterThanOrEqual(44);
    expect(gaps[4]).toBeCloseTo(width === 320 ? 40 : 44, 0);
    const count = views.getByTitle("抓取时的浏览数 1,912");
    await expect(count).toBeVisible();
    expect(await count.evaluate((el) => el.scrollWidth <= el.clientWidth + 1)).toBe(true);
  }
});

test("横滑切换资料标签，方向与点击一致，竖滑·短拖·多指都不换页", async ({
  page,
}) => {
  const tabs = page.getByRole("navigation", { name: "作者时间线" });
  const selected = (name) =>
    expect(tabs.getByRole("link", { name, exact: true })).toHaveAttribute(
      "aria-current",
      "page",
    );
  const cdp = await page.context().newCDPSession(page);
  const touch = (type, ...points) =>
    cdp.send("Input.dispatchTouchEvent", {
      type,
      touchPoints: points.map(([x, y = 405], id) => ({ x, y, id })),
    });
  const swipe = async (from, to, y) => {
    await touch("touchStart", [from, y]);
    await touch("touchMove", [to, y]);
    await touch("touchEnd");
  };
  await page.evaluate(() => {
    const animate = Element.prototype.animate;
    window.slides = [];
    Element.prototype.animate = function (keys, options) {
      if (this.matches("[data-profile-tabs] .tab-line"))
        window.slides.push(keys[0].transform);
      return animate.call(this, keys, options);
    };
  });
  await swipe(229, 206);
  await touch("touchStart", [194]);
  await touch("touchMove", [129]);
  await touch("touchStart", [129], [110]);
  await touch("touchEnd");
  await selected("帖子");
  // Target the post text explicitly, away from interactive controls.
  const text = page.locator('article[data-post-id="108"] [data-post-body] p').first();
  await text.evaluate((el) =>
    el.scrollIntoView({ block: "center", behavior: "instant" }),
  );
  const body = await text.boundingBox();
  await swipe(257, 92, body.y + body.height / 2);
  await selected("回复");
  await tabs.getByRole("link", { name: "转帖" }).click();
  await selected("转帖");
  await swipe(110, 260, (await tabs.boundingBox()).y + 18);
  await selected("回复");
  await page.goBack();
  await selected("帖子");
  // A vertical fling can keep scrolling after touchend. Test it last to
  // avoid turning the next swipe into a tap to stop the native scroll.
  await touch("touchStart", [240]);
  await touch("touchMove", [228, 363]);
  await touch("touchMove", [81, 370]);
  await touch("touchEnd");
  await selected("帖子");
  expect(await page.evaluate(() => window.slides)).toEqual(
    [
      /^translateX\(-/,
      /^translateX\(-/,
      /^translateX\(\d/,
      /^translateX\(\d/,
    ].map((pattern) => expect.stringMatching(pattern)),
  );
});
