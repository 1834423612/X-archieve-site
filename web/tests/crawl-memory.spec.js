import { expect, test } from "@playwright/test";

const admin = { id: 41, username: "operator", role: "admin" };
const reader = { id: 42, username: "reader", role: "user" };
const author = { id: "501", name: "测试作者", handle: "sample", count: 1 };
const tab = (page, name) =>
  page
    .getByRole("group", { name: "筛选抓取任务" })
    .getByRole("button", { name, exact: true });
const nav = (page, name) =>
  page.getByRole("navigation", { name: "主导航" }).getByRole("link", { name });
const row = (page, id) => page.locator('[data-job-id="' + id + '"]');

async function visit(page, user = admin, start = "/crawl") {
  const state = { user, queries: [], title: "测试作者", denied: false };
  await page.route("**/api/**", async (route) => {
    const request = route.request();
    const { pathname, searchParams } = new URL(request.url());
    const ok = (json, status = 200) => route.fulfill({ json, status });
    if (pathname === "/api/auth/session") return ok({ user: state.user });
    if (pathname === "/api/posts/905")
      return ok({
        post: {
          id: "905", author, kind: "original", text: "查看归档原帖",
          media: [], createdAt: "2024-08-12T09:00:00Z",
        },
        replies: [],
        versions: [],
      });
    if (pathname === "/api/accounts") return ok({ accounts: [author] });
    if (pathname === "/api/accounts/501") return ok({ account: author });
    if (pathname === "/api/feed") return ok({ posts: [] });
    if (pathname === "/api/crawl/preview") return ok({});
    if (pathname === "/api/crawl" && request.method() === "POST") {
      state.submitted = true;
      await state.write?.promise;
      return ok({ added: 1, queued: 1, linked: 0, duplicates: 0, excluded: 0 });
    }
    if (pathname === "/api/crawl" || pathname === "/api/mine") {
      const filter = searchParams.get("filter");
      const page = Number(searchParams.get("page"));
      state.queries.push([filter, page]);
      await state.read?.promise;
      if (state.denied) return ok({ error: "管理权限已撤销" }, 403);
      if (pathname === "/api/mine")
        return ok({
          items: [
            {
              kind: "handle",
              target: author.handle,
              state: "linked",
              uid: author.id,
              author,
            },
          ],
        });
      return ok({
        page,
        pages: 2,
        counts: { all: 24, done: 24 },
        privateFx: state.privateStats?.(searchParams) ?? state.privateFx,
        targets: [
          {
            handle: author.handle,
            author,
            state: "waiting",
            source: "fxembed",
          },
        ],
        jobs: Array.from({ length: 12 }, (_, i) => ({
          id: String((filter === "done" ? 1000 : 0) + page * 100 + i),
          mode: "timeline",
          state: "succeeded",
          provider: "fxembed",
          target: author.handle,
          author: { ...author, name: state.title },
          ...(i === 6 && state.postJob
            ? { mode: "status", target: "905", saved: 1 }
            : {}),
        })),
        interval: 6,
        pageBudget: 25,
        syncSeconds: 3600,
      });
    }
    return ok({ posts: 0, accounts: 0, targets: [], jobs: [] });
  });
  await page.goto(start);
  if (start === "/crawl" && user === admin) await expect(row(page, 100)).toBeVisible();
  return state;
}

test.describe("手机从后台恢复后切换底栏", () => {
  test.use({ hasTouch: true, isMobile: true, viewport: { width: 390, height: 780 } });
  test("直达抓取管理，再经底栏进入资料和标签时不等待路由请求", async ({ page }) => {
    await visit(page);
    const nav = page.getByRole("navigation", { name: "底部导航" });
    const link = (name) => nav.getByRole("link", { name, exact: true });
    const gate = Promise.withResolvers();
    await page.route(/\/authors(?:\/501)?\?.*_rsc=/, async (route) => {
      await gate.promise;
      return route.continue();
    });
    try {
      await link("归档作者").tap();
      await page.locator('[data-reading-item="author-501"] a[href="/authors/501"]').tap();
      const tabs = page.getByRole("navigation", { name: "作者时间线" });
      await expect(tabs).toBeVisible({ timeout: 2500 });
      await tabs.getByRole("link", { name: "回复", exact: true }).tap();
      await expect(page).toHaveURL(/\/authors\/501\?kind=reply/);
      await expect(tabs).toBeVisible();
      await page.goBack();
      await expect(page).toHaveURL(/\/authors\/501$/);
      await expect(tabs).toBeVisible();
      await page.goBack();
      await expect(page.locator('[data-reading-item="author-501"]')).toBeVisible();
      await link("主页").tap();
      await expect(link("主页")).toHaveAttribute("aria-current", "page");
      await link("抓取管理").tap();
      await expect(row(page, 100)).toBeVisible();
    } finally {
      gate.resolve();
    }
  });

  for (const target of ["主页", "归档作者"]) {
    test("抓取管理内选过分类后，一次轻触进入" + target, async ({ page, context }) => {
      const state = await visit(page, admin, "/");
      const nav = page.getByRole("navigation", { name: "底部导航" });
      const link = (name) => nav.getByRole("link", { name, exact: true });
      await link("抓取管理").tap();
      await expect(row(page, 100)).toBeVisible();
      await tab(page, "已完成").tap();
      await expect(row(page, 1100)).toBeVisible();
      state.read = Promise.withResolvers();
      // Chromium headless can keep both pages visible. Drive the same
      // events explicitly when tab occlusion isn't emulated by the host.
      const other = await context.newPage();
      await other.bringToFront();
      await page.evaluate(() => {
        if (!document.hidden) {
          Object.defineProperty(document, "hidden", { configurable: true, value: true });
          document.dispatchEvent(new Event("visibilitychange"));
        }
      });
      await page.bringToFront();
      await page.evaluate(() => {
        if (Object.hasOwn(document, "hidden")) {
          delete document.hidden;
          document.dispatchEvent(new Event("visibilitychange"));
        }
      });
      await other.close();
      // Cached Next routes and the queue poll may still be reconnecting.
      // A fixed bottom destination never needs server-rendered content.
      const routeGate = Promise.withResolvers();
      await page.route(/\/(?:authors|crawl|)\?.*_rsc=/, async (route) => {
        await routeGate.promise;
        await route.continue();
      });
      try {
        await link(target).tap();
        await expect(link(target)).toHaveAttribute("aria-current", "page");
      } finally {
        routeGate.resolve();
        state.read.resolve();
      }
      await expect(page).toHaveURL(target === "主页" ? /\/\?collection=all$/ : /\/authors$/);
      await expect(row(page, 1100)).toHaveCount(0);
      await link("抓取管理").tap();
      await expect(row(page, 1100)).toBeVisible();
      await link("主页").tap();
      await expect(link("主页")).toHaveAttribute("aria-current", "page");
    });
  }
});


test("查看作者再返回和切换主导航时，即使队列请求被阻塞也保留分类、页码、行和位置", async ({
  page,
}) => {
  const state = await visit(page);
  await tab(page, "已完成").click();
  await expect(row(page, 1100)).toBeVisible();
  await page.getByRole("button", { name: "下一页" }).click();
  const job = row(page, 1207);
  await job.evaluate((el) => el.scrollIntoView({ block: "center" }));
  const before = await job.evaluate((el) => el.getBoundingClientRect().top);
  await job
    .getByRole("link", { name: /测试作者/ })
    .first()
    .click();
  await expect(page).toHaveURL(/\/authors\/501$/);
  state.read = Promise.withResolvers();
  await page.getByRole("link", { name: "返回时间线" }).click();
  await expect(tab(page, "已完成")).toHaveAttribute("aria-pressed", "true");
  await expect(job).toBeInViewport({ timeout: 1700 });
  await expect
    .poll(async () =>
      Math.abs(
        (await job.evaluate((el) => el.getBoundingClientRect().top)) - before,
      ),
    )
    .toBeLessThan(3);
  await nav(page, "归档作者").click();
  await expect(page.getByLabel("查找作者")).toBeVisible();
  await nav(page, "抓取管理").click();
  await expect(job).toBeInViewport({ timeout: 1700 });
  await expect(page.getByText("2 / 2")).toBeVisible();
  state.title = "后台更新";
  state.read.resolve();
  await page.getByRole("button", { name: "刷新抓取状态" }).click();
  await expect(job).toContainText("后台更新");
  await expect(tab(page, "已完成")).toHaveAttribute("aria-pressed", "true");
  expect(state.queries.at(-1)).toEqual(["done", 2]);
});

test("手机从帖子详情返回时立即恢复任务位置，短时间内不重复拉取", async ({ page }) => {
  await page.setViewportSize({ width: 390, height: 740 });
  const state = await visit(page);
  state.postJob = true;
  await tab(page, "已完成").click();
  const job = row(page, 1106);
  await job.evaluate((el) => el.scrollIntoView({ block: "center" }));
  const before = await job.evaluate((el) => el.getBoundingClientRect().top);
  const requests = state.queries.length;
  await job.locator('a[href="/posts/905"]').click();
  await expect(page.getByText("查看归档原帖")).toBeVisible();
  state.read = Promise.withResolvers();
  await page.goBack();
  await expect(tab(page, "已完成")).toHaveAttribute("aria-pressed", "true");
  await expect(job).toBeInViewport({ timeout: 1700 });
  await expect.poll(async () =>
    Math.abs((await job.evaluate((el) => el.getBoundingClientRect().top)) - before)
  ).toBeLessThan(3);
  expect(state.queries.length).toBe(requests);
  state.read.resolve();
});

test("管理内切换分类能即时复用各自页面，权限拒绝清掉所有已读分类", async ({
  page,
}) => {
  const state = await visit(page);
  await tab(page, "已完成").click();
  await expect(row(page, 1100)).toBeVisible();
  await tab(page, "账号").click();
  await expect(
    page.locator("[data-reading-item='crawl-account-sample']"),
  ).toBeVisible();
  state.read = Promise.withResolvers();
  await tab(page, "已完成").click();
  await expect(row(page, 1100)).toBeVisible({ timeout: 1700 });
  await expect(row(page, 100)).toHaveCount(0);
  await tab(page, "全部").click();
  await expect(row(page, 100)).toBeVisible({ timeout: 1700 });
  state.denied = true;
  state.read.resolve();
  await page.getByRole("button", { name: "刷新抓取状态" }).click();
  await expect(page.getByText("管理权限已撤销")).toBeVisible();
  await expect(row(page, 100)).toHaveCount(0);
  state.read = Promise.withResolvers();
  await tab(page, "已完成").click();
  await expect(tab(page, "已完成")).toHaveAttribute("aria-pressed", "true");
  await expect(row(page, 1100)).toHaveCount(0);
  state.read.resolve();
});

test("直达抓取管理后查看作者，再用主导航进入抓取管理仍保留数据", async ({
  page,
}) => {
  const state = await visit(page);
  await tab(page, "已完成").click();
  await row(page, 1100)
    .getByRole("link", { name: /测试作者/ })
    .first()
    .click();
  await expect(page).toHaveURL(/\/authors\/501$/);
  state.read = Promise.withResolvers();
  await nav(page, "抓取管理").click();
  await expect(tab(page, "已完成")).toHaveAttribute("aria-pressed", "true");
  await expect(row(page, 1100)).toBeVisible({ timeout: 1700 });
  state.read.resolve();
});

test("普通队列暂缓私密统计，展开后只补读一次且不显示假零值", async ({ page }) => {
  const state = await visit(page);
  const item = { id: "9", kind: "timeline", target: "sample", action: "timeline", reason: "protected" };
  const reads = [];
  state.privateStats = (query) => {
    const defer = query.get("privateTotals") === "defer";
    reads.push(defer);
    return {
      enabled: true, interval: 3, used: 0, limit: 20,
      targets: [{ ...item, saved: defer ? null : 36, savedReplies: defer ? null : 7 }],
    };
  };
  await page.getByRole("button", { name: "刷新抓取状态" }).click();
  const button = page.getByRole("button", { name: /需登录 1 项/ });
  await expect(button).toBeVisible();
  expect(reads).toEqual([true]);
  state.read = Promise.withResolvers();
  const account = page.locator('[data-reading-item="crawl-private-9"]');
  try {
    await button.click();
    await expect(account).toContainText("正在统计");
    await expect(account).not.toContainText(/null|已存 0 条/);
    await expect.poll(() => state.queries.length).toBe(3);
  } finally {
    state.read.resolve();
  }
  await expect(account).toContainText("累计已存 36 条");
  await button.click();
  await button.click();
  await expect(account).toContainText("累计已存 36 条");
  expect(reads).toEqual([true, false]);
});

test("会话信息暂时缺失时留在需登录分类，重试后原位恢复", async ({ page }) => {
  const state = await visit(page);
  const session = {
    enabled: true,
    interval: 3,
    used: 0,
    limit: 20,
    targets: [],
  };
  state.privateFx = session;
  const refresh = page.getByRole("button", { name: "刷新抓取状态" });
  await refresh.click();
  const button = page.getByRole("button", { name: /需登录 0 项/ });
  await button.click();
  await expect(button).toHaveAttribute("aria-pressed", "true");
  state.privateFx = null;
  await refresh.click();
  await expect(page.getByText(/个人会话暂不可用/)).toBeVisible({
    timeout: 1700,
  });
  await expect(tab(page, "全部")).toHaveAttribute("aria-pressed", "false");
  state.privateFx = session;
  await page.getByRole("button", { name: "重试", exact: true }).click();
  await expect(button).toHaveAttribute("aria-pressed", "true");
});

test("在已完成第二页提交帖子和账号，确认后继续浏览同一页", async ({ page }) => {
  const state = await visit(page);
  await tab(page, "已完成").click();
  await expect(row(page, 1100)).toBeVisible();
  await page.getByRole("button", { name: "下一页" }).click();
  await expect(row(page, 1200)).toBeVisible();
  const input = page.getByRole("textbox", { name: "帖子链接或账号" });
  await input.fill("@sample\nx.com/sample/status/905");
  await page.getByRole("button", { name: "加入队列", exact: true }).click();
  const before = state.queries.length;
  await page.getByRole("button", { name: "确认加入队列" }).click();
  await expect(input).toHaveValue("");
  await expect.poll(() => state.queries.length).toBeGreaterThan(before);
  expect(state.queries.slice(before).every(([name, index]) => name === "done" && index === 2)).toBe(true);
  await expect(tab(page, "已完成")).toHaveAttribute("aria-pressed", "true");
  await expect(row(page, 1200)).toBeVisible();
});

test("添加任务尚未应答时用户手动改选的分类优先", async ({ page }) => {
  const state = await visit(page);
  state.write = Promise.withResolvers();
  const input = page.getByRole("textbox", { name: "帖子链接或账号" });
  await input.fill("@sample");
  await page.getByRole("button", { name: "加入队列", exact: true }).click();
  await page.getByRole("button", { name: "确认加入队列" }).click();
  await expect.poll(() => state.submitted).toBe(true);
  await tab(page, "已完成").click();
  await expect(row(page, 1100)).toBeVisible();
  state.write.resolve();
  await expect(input).toHaveValue("");
  await expect.poll(() => state.queries.length).toBeGreaterThan(2);
  await expect(tab(page, "已完成")).toHaveAttribute("aria-pressed", "true", {
    timeout: 1500,
  });
  expect(state.queries.at(-1)).toEqual(["done", 1]);
});

test("普通用户返回自己的请求仍可见，队列数据不写浏览器存储", async ({
  page,
}) => {
  const state = await visit(page, reader);
  const main = page.getByRole("main");
  await main
    .getByRole("link", { name: /测试作者/ })
    .first()
    .click();
  await expect(page).toHaveURL(/\/authors\/501$/);
  state.read = Promise.withResolvers();
  await page.goBack();
  await expect(main.getByText("已关联")).toBeVisible({ timeout: 1700 });
  expect(
    await page.evaluate(() =>
      JSON.stringify([history.state, sessionStorage, localStorage]),
    ),
  ).not.toContain("测试作者");
  state.read.resolve();
});

test("另一个管理员在同一标签页重新登录，不能沿用上一人的分类、跟踪或数据", async ({
  page,
}) => {
  const state = await visit(page);
  await tab(page, "已完成").click();
  await row(page, 1100)
    .getByRole("button", { name: /跟踪任务/ })
    .click();
  await expect(
    page.getByRole("button", { name: "查看跟踪任务 1 项" }),
  ).toBeVisible();
  expect(
    await page.evaluate(() =>
      JSON.stringify([history.state, sessionStorage, localStorage]),
    ),
  ).not.toContain("测试作者");
  state.read = Promise.withResolvers();
  state.user = { ...admin, id: 43, username: "other" };
  await page.reload();
  await expect.poll(() => state.queries.length).toBeGreaterThan(2);
  await expect(tab(page, "全部")).toHaveAttribute("aria-pressed", "true", {
    timeout: 1500,
  });
  await expect(
    page.getByRole("button", { name: "查看跟踪任务 0 项" }),
  ).toBeVisible();
  await expect(page.locator("[data-job-id]")).toHaveCount(0);
  expect(state.queries.at(-1)).toEqual(["all", 1]);
  state.read.resolve();
});

test("账号与需登录直接使用最近一页快照，手动刷新后也不重复查询", async ({ page }) => {
  const state = await visit(page);
  state.privateFx = {
    enabled: true,
    interval: 3,
    used: 0,
    limit: 20,
    targets: [],
  };
  await tab(page, "已完成").click();
  await expect(row(page, 1100)).toBeVisible();
  state.title = "已刷新";
  await page.getByRole("button", { name: "刷新抓取状态" }).click();
  await expect(row(page, 1100)).toContainText("已刷新");
  const before = [...state.queries];
  state.read = Promise.withResolvers();
  try {
    await tab(page, "账号").click();
    await expect(page.locator("[data-reading-item='crawl-account-sample']")).toBeVisible({
      timeout: 1500,
    });
    const button = page.getByRole("button", { name: /需登录 0 项/ });
    await button.click();
    await expect(button).toHaveAttribute("aria-pressed", "true");
    await expect(page.locator("[data-reading-item='crawl-account-sample']")).toHaveCount(0);
    await tab(page, "已完成").click();
    await expect(row(page, 1100)).toContainText("已刷新");
    expect(state.queries).toEqual(before);
  } finally {
    state.read.resolve();
  }
});
