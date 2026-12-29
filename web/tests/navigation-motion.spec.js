import { expect, test } from "./reader-fixture";

const author = { id: "7", handle: "lin", name: "林清" };
const post = {
  id: "100",
  author,
  kind: "original",
  createdAt: "2024-08-12T09:00:00Z",
  text: "夏日记录",
  media: [],
};

test.beforeEach(async ({ page }) => {
  await page.route("**/api/**", (route) => {
    const path = new URL(route.request().url()).pathname;
    const data = {
      "/api/feed": { posts: [post] },
      "/api/accounts": { accounts: [author] },
      "/api/accounts/7": { account: author },
      "/api/posts/100": { post, replies: [], versions: [] },
      "/api/status": { posts: 1, accounts: 1, jobs: [], targets: [] },
    };
    return route.fulfill({ json: data[path] || {} });
  });
});

for (const origin of ["时间线", "已关闭的弹窗"]) {
  test(origin + "的提交完成时保留新草稿", async ({ page }) => {
    const { promise, resolve } = Promise.withResolvers();
    await page.route("**/api/crawl", async (route) => {
      await promise;
      await route.fulfill({ json: { queued: 1 } });
    });
    await page.goto("/");
    await expect(page.getByRole("article")).toBeVisible();
    const capture = page.getByRole("button", { name: "备份帖子" });
    const modal = page.getByRole("dialog", { name: "备份帖子" });
    const inline = origin === "时间线";
    if (!inline) await capture.click();
    const first = inline ? page.getByRole("main") : modal;
    await first.getByRole("textbox").fill("@first");
    const submitted = page.waitForRequest("**/api/crawl");
    await first.getByRole("button", { name: "加入队列" }).click();
    await first.getByRole("button", { name: "确认加入队列" }).click();
    await submitted;
    if (!inline) {
      await page.keyboard.press("Escape");
      await expect(modal).toBeHidden();
    }
    await capture.click();
    await modal.getByRole("textbox").fill("@second");
    resolve();
    await expect(page.locator(".archive-toast")).toContainText(
      "已加入 1 个抓取任务",
    );
    await expect(modal.getByRole("textbox")).toHaveValue("@second");
    await modal.getByRole("button", { name: "加入队列" }).click();
    await modal.getByRole("button", { name: "确认加入队列" }).click();
    await expect(modal).toBeHidden();
  });
}

test.describe("移动导航", () => {
  test.use({ viewport: { width: 390, height: 450 }, hasTouch: true });

  test("底栏使用 16px 安全边距，五个触控入口与浮动按钮分离", async ({
    page,
  }) => {
    await page.goto("/");
    const nav = page.getByRole("navigation", { name: "底部导航" });
    await expect(nav).toBeVisible();
    expect(await nav.boundingBox()).toMatchObject({
      x: 16,
      y: 382,
      width: 358,
      height: 64,
    });
    const capture = await page
      .getByRole("button", { name: "备份帖子" })
      .boundingBox();
    expect(capture.y + capture.height).toBeLessThan(382);
    const buttons = nav.getByRole("link");
    await expect(buttons).toHaveCount(5);
    for (const link of await buttons.all()) {
      const box = await link.boundingBox();
      expect(Math.min(box.width, box.height)).toBeGreaterThanOrEqual(44);
    }
    await buttons.nth(1).tap();
    await expect(page).toHaveURL(/\/search$/);
  });

  test("Esc、遮罩和浏览器返回只关闭抽屉，恢复焦点与滚动位置", async ({
    page,
  }) => {
    await page.route("**/api/feed*", (route) =>
      route.fulfill({
        json: {
          posts: Array.from({ length: 15 }, (_, i) => ({
            ...post,
            id: String(100 + i),
          })),
        },
      }),
    );
    await page.goto("/?following=1");
    await expect(page.getByRole("article")).toHaveCount(15);
    await page.evaluate(() => scrollTo(0, 480));
    const trigger = page.getByRole("button", { name: "打开导航" });
    const drawer = page.getByRole("dialog", { name: "备份站导航" });
    for (const mode of ["esc", "backdrop", "back", "button"]) {
      await trigger.tap();
      const close = drawer.getByRole("button", { name: "关闭导航" });
      await expect(close).toBeFocused();
      await expect(page.locator("body")).toHaveCSS("overflow", "hidden");
      await drawer.evaluate((el) => {
        el.scrollTop = el.scrollHeight;
      });
      await expect(close).toBeInViewport();
      if (mode === "esc") await page.keyboard.press("Escape");
      if (mode === "backdrop") await page.touchscreen.tap(370, 220);
      if (mode === "back") await page.goBack();
      if (mode === "button") await close.tap();
      await expect(drawer).toBeHidden();
      await expect(trigger).toBeFocused();
      await expect(page).toHaveURL(/\/?\?following=1$/);
      await expect(page.locator("body")).not.toHaveCSS("overflow", "hidden");
      expect(await page.evaluate(() => scrollY)).toBe(480);
    }
  });

  test("减少动态效果时抽屉可转到设置和其他页面，返回不重开抽屉", async ({
    page,
  }) => {
    await page.emulateMedia({ reducedMotion: "reduce" });
    await page.goto("/?collection=all");
    await expect(page.getByRole("article")).toBeVisible();
    const trigger = page.getByRole("button", { name: "打开导航" });
    const drawer = page.getByRole("dialog", { name: "备份站导航" });
    await trigger.tap();
    await drawer.getByRole("link", { name: "主页" }).tap();
    await expect(trigger).toHaveAttribute("aria-expanded", "false");
    await trigger.tap();
    await drawer.getByRole("button", { name: "设置" }).tap();
    const settings = page.getByRole("dialog", { name: "设置" });
    await expect(settings).toBeVisible();
    await page.keyboard.press("Escape");
    await expect(settings).toBeHidden();
    await expect(trigger).toBeFocused();
    await trigger.tap();
    await drawer.getByRole("link", { name: "归档作者" }).tap();
    await expect(page).toHaveURL(/\/authors$/);
    await page.goBack();
    await expect(page).toHaveURL(/collection=all$/);
    await expect(drawer).toBeHidden();
  });
});

test("从搜索进入作者和帖子后逐层返回并保留筛选条件", async ({ page }) => {
  const search = "/search?q=lin&kind=original";
  await page.goto(search);
  const back = page.getByRole("link", { name: "返回时间线" });
  const article = page.getByRole("article").first();
  await article.getByRole("link", { name: "查看作者主页" }).click();
  await expect(page).toHaveURL(/\/authors\/7$/);
  await article.click({ position: { x: 5, y: 20 } });
  await expect(page).toHaveURL(/\/posts\/100$/);
  await back.click();
  await expect(page).toHaveURL(/\/authors\/7$/);
  await back.click();
  await expect(page).toHaveURL(search);
  await expect(page.getByRole("searchbox")).toHaveValue("lin");
});

test("直达帖子时站内返回不跳去上一个文档", async ({ page }) => {
  await page.goto("/manage");
  await page.goto("/posts/100");
  await expect(page.getByRole("article").first()).toBeVisible();
  await page.getByRole("link", { name: "返回时间线" }).click();
  await expect(page).toHaveURL("/?collection=all");
});

test.describe("抽屉手势", () => {
  test.use({ hasTouch: true, viewport: { width: 390, height: 580 } });

  test("主页右滑打开，抽屉随手指左滑，短拖与多指取消，不误触链接", async ({
    page,
  }) => {
    await page.goto("/");
    await expect(page.getByRole("article")).toBeVisible();
    const session = await page.context().newCDPSession(page);
    const touch = (type, ...points) =>
      session.send("Input.dispatchTouchEvent", {
        type,
        touchPoints: points.map(([x, y = 220], id) => ({ x, y, id })),
      });
    const drawer = page.getByRole("dialog", { name: "备份站导航" });
    const x = async () => (await drawer.boundingBox())?.x;
    // Vertical intent cancels the home swipe even if the finger changes course.
    await touch("touchStart", [44, 350]);
    await touch("touchMove", [56, 240]);
    await touch("touchMove", [236, 345]);
    await touch("touchEnd");
    await expect(drawer).toBeHidden();
    await touch("touchStart", [44, 350]);
    await touch("touchMove", [236, 345]);
    await touch("touchEnd");
    await expect.poll(x).toBe(0);

    await touch("touchStart", [255, 465]);
    await touch("touchMove", [242, 280]);
    await touch("touchEnd");
    await expect
      .poll(() => drawer.getByRole("navigation").evaluate((el) => el.parentElement.scrollTop))
      .toBeGreaterThan(0);
    await expect.poll(x).toBe(0);
    await expect(
      drawer.getByRole("button", { name: "关闭导航" }),
    ).toBeInViewport();

    await touch("touchStart", [260]);
    await touch("touchMove", [220]);
    await expect.poll(x).toBeCloseTo(-40, 0);
    await touch("touchEnd");
    await expect.poll(x).toBe(0);

    await touch("touchStart", [265]);
    await touch("touchMove", [120]);
    await touch("touchStart", [120], [230]);
    await touch("touchEnd");
    await expect.poll(x).toBe(0);

    await touch("touchStart", [250]);
    await touch("touchMove", [75]);
    await expect.poll(x).toBeCloseTo(-175, 0);
    await touch("touchEnd");
    await expect(drawer).toBeHidden();
    await expect(page).toHaveURL("/");
    await expect(page.getByRole("button", { name: "打开导航" })).toBeFocused();

    await touch("touchStart", [310, 350]);
    await touch("touchMove", [110, 340]);
    await touch("touchEnd");
    await expect(page).toHaveURL("/?following=1");
    await touch("touchStart", [44, 350]);
    await touch("touchMove", [220, 345]);
    await touch("touchEnd");
    await expect(page).toHaveURL("/?collection=all");
    await expect(drawer).toBeHidden();
  });
});
