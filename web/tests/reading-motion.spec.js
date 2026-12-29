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

test("帖子五个操作图标等距，计数不会移动图标", async ({ page }) => {
  const footer = page.locator('article[data-post-id="108"] footer');
  for (const width of [320, 390, 1280]) {
    await page.setViewportSize({ width, height: 800 });
    const centers = await footer.locator("svg:visible").evaluateAll((icons) =>
      icons.map((el) => {
        const { x, width } = el.getBoundingClientRect();
        return x + width / 2;
      }),
    );
    expect(centers).toHaveLength(5);
    const gaps = centers.slice(1).map((x, i) => x - centers[i]);
    expect(Math.max(...gaps) - Math.min(...gaps)).toBeLessThan(1);
    expect(Math.min(...gaps)).toBeGreaterThan(48);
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
