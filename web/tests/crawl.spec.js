import { expect, test } from "./reader-fixture";

test("手机批量提交，查看回复范围，暂停并恢复同一任务", async ({ page }) => {
  await page.setViewportSize({ width: 360, height: 780 });
  const requests = [];
  const job = {
    id: "71",
    author: {
      id: "12",
      handle: "notebook",
      name: "读书笔记",
      avatar: "/api/media/42",
    },
    target: "1234567890123456789",
    mode: "status",
    state: "ready",
    provider: "fxembed",
    endpoint: "fxembed-v2-conversation",
    saved: true,
    pages: 2,
    attempts: 1,
    maxAttempts: 5,
    replyCount: 30,
    directReplyCount: 26,
    reportedReplies: 44,
    replyState: "partial",
    updatedAt: "2026-01-10T16:00:00Z",
    runAfter: "2026-01-10T16:01:00Z",
  };
  const target = {
    handle: "folio",
    author: {
      id: "13",
      handle: "folio",
      name: "书页",
      avatar: "/api/media/43",
    },
    source: "fxembed",
    state: "waiting",
    nextSync: "2026-01-10T17:00:00Z",
  };
  await page.route("**/api/**", async (route) => {
    const req = route.request();
    const url = new URL(req.url());
    if (req.method() === "POST") {
      if (url.pathname === "/api/crawl/preview") return route.fulfill({json:{}});
      requests.push([url.pathname, req.postDataJSON()]);
      if (url.pathname === "/api/crawl") {
        return route.fulfill({
          json: { queued: 1, added: 1, duplicates: 2, linked: 1, excluded: 0 },
        });
      }
      if (url.pathname === "/api/jobs/71/pause")
        Object.assign(job, { state: "paused", error: "manual_pause" });
      if (url.pathname === "/api/jobs/71/retry")
        Object.assign(job, { state: "ready", error: null });
      if (url.pathname === "/api/targets/folio/pause")
        target.state = "disabled";
      return route.fulfill({ json: {} });
    }
    if (url.pathname === "/api/crawl") {
      const paused = Number(job.state === "paused");
      return route.fulfill({
        json: {
          jobs: [job],
          targets: [target],
          counts: { all: 1, active: 1 - paused, paused, done: 0 },
          page: 1,
          pages: 1,
          interval: 6,
          syncSeconds: 3600,
          pageBudget: 25,
          paidFallback: false,
        },
      });
    }
    return route.fulfill({
      json: { posts: 0, accounts: [], targets: [], jobs: [] },
    });
  });
  await page.goto("/crawl");
  const main = page.getByRole("main");
  const input = main.getByRole("textbox", { name: "帖子链接或账号" });
  const batch =
    "https://x.com/folio/status/1234567890123456789\n@folio\n@Folio";
  await input.fill(batch);
  await main.getByRole("button", { name: "加入队列" }).click();
  await main.getByRole("button", { name: "确认加入队列" }).click();
  await expect(main.getByText(/跳过 1 个重复项/)).toBeVisible();
  await expect(main.getByText(/正在关联已有归档 1 项/)).toBeVisible();
  await expect(input).toHaveValue("");
  const row = main.getByRole("listitem").filter({ hasText: job.target });
  await expect(row).toContainText("读书笔记");
  await expect(row).toContainText("@notebook");
  await expect(row).toContainText("已保存 30 条评论");
  await expect(row).toContainText("直接回复 26 条");
  await expect(row).toContainText("来源显示 44 条");
  await expect(row.getByRole("link",{name:/读书笔记/})).toHaveAttribute("href","/authors/12");
  await expect(row.getByRole("link",{name:/帖子 123/})).toHaveAttribute(
    "href",
    "/posts/1234567890123456789",
  );
  await row.getByRole("button", { name: "暂停" }).click();
  await row.getByRole("button", { name: "恢复" }).click();
  await expect(row).toContainText("排队中");
  await main.getByRole("button", { name: "账号", exact: true }).click();
  const account = main.getByRole("listitem").filter({ hasText: "@folio" });
  await expect(account).toContainText("书页");
  await account.getByRole("button", { name: "暂停同步" }).click();
  await expect(account.getByRole("button", { name: "恢复同步" })).toBeVisible();
  expect(requests).toEqual([
    ["/api/crawl", { text: batch }],
    ["/api/jobs/71/pause", {}],
    ["/api/jobs/71/retry", {}],
    ["/api/targets/folio/pause", {}],
  ]);
  expect(
    await page.evaluate(() => document.documentElement.scrollWidth),
  ).toBeLessThanOrEqual(360);
});

test("失败筛选与重试，提交错误时保留草稿", async ({ page }) => {
  const filters = [];
  let retried = false;
  await page.route("**/api/**", async (route) => {
    const req = route.request();
    const url = new URL(req.url());
    if (url.pathname === "/api/jobs/force-run") {
      expect(req.postDataJSON()).toEqual({ filter: "paused", id: "42" });
      retried = true;
      return route.fulfill({ status: 202, json: { queued: 1, waiting: 0, skipped: 0 } });
    }
    if (url.pathname === "/api/crawl" && req.method() === "POST")
      return route.fulfill({ status: 400, json: { error: "第 2 行格式有误" } });
    if (url.pathname === "/api/crawl") {
      filters.push(url.searchParams.get("filter"));
      return route.fulfill({
        json: {
          jobs: retried
            ? []
            : [
                {
                  id: "42",
                  mode: "timeline",
                  state: "paused",
                  target: "source",
                  provider: "fxembed",
                  error: "http_404",
                  pages: 0,
                  attempts: 1,
                  maxAttempts: 5,
                  updatedAt: "2026-01-10T16:00:00Z",
                },
              ],
          targets: [],
          counts: { all: 1, active: 0, paused: retried ? 0 : 1, done: 0 },
          page: 1,
          pages: 1,
          interval: 6,
          syncSeconds: 3600,
          pageBudget: 25,
          paidFallback: false,
        },
      });
    }
    return route.fulfill({
      json: { posts: 0, accounts: [], targets: [], jobs: [] },
    });
  });
  await page.goto("/crawl");
  const main = page.getByRole("main");
  const input = main.getByRole("textbox", { name: "帖子链接或账号" });
  await input.fill("@ok\nbad?");
  await main.getByRole("button", { name: "加入队列" }).click();
  await expect(main.getByRole("alert")).toContainText("第 2 行");
  await expect(input).toHaveValue("@ok\nbad?");
  await main.getByRole("button", { name: "待处理", exact: true }).click();
  await expect(main.getByText(/HTTP 404/)).toBeVisible();
  await main
    .getByRole("listitem")
    .getByRole("button", { name: "重试" })
    .click();
  await expect(main.getByText("没有待处理的任务")).toBeVisible();
  expect(filters).toContain("paused");
  expect(retried).toBe(true);
});

test("从公开帖子验证账号，媒体列表读取结束时明确标示缺失范围", async ({
  page,
}) => {
  await page.setViewportSize({ width: 360, height: 780 });
  const submitted = [];
  const job = {
    id: "61",
    mode: "timeline",
    provider: "fxembed",
    target: "folio",
    state: "paused",
    error: "http_404",
    pages: 0,
    attempts: 1,
    maxAttempts: 5,
    updatedAt: "2026-01-10T16:00:00Z",
  };
  await page.route("**/api/**", (route) => {
    const request = route.request();
    if (new URL(request.url()).pathname !== "/api/crawl")
      return route.fulfill({
        json: { posts: 0, accounts: [], targets: [], jobs: [] },
      });
    if (request.method() === "POST") {
      submitted.push(request.postDataJSON());
      if (submitted.length === 1)
        return route.fulfill({ json: { excluded: 1, queued: 0, added: 0 } });
      Object.assign(job, {
        state: "succeeded",
        progress: "media_only",
        reportedStatuses: 19,
        reportedMedia: 14,
        archivedPosts: 16,
        endpoint: "fxembed-v2-profile-media",
        error: null,
        pages: 3,
      });
      return route.fulfill({ json: { queued: 1, added: 0, excluded: 0 } });
    }
    const done = Number(job.state === "succeeded");
    return route.fulfill({
      json: {
        jobs: [job],
        targets: [],
        counts: { all: 1, active: 0, paused: 1 - done, done },
        page: 1,
        pages: 1,
        interval: 6,
        syncSeconds: 3600,
        pageBudget: 25,
        paidFallback: false,
      },
    });
  });
  await page.goto("/crawl");
  const main = page.getByRole("main");
  const row = main.getByRole("listitem").filter({ hasText: "@folio" });
  await row.getByText("用公开帖子确认作者").click();
  const input = row.getByRole("textbox", { name: "@folio 的公开帖子链接" });
  const verify = row.getByRole("button", { name: "验证并归档" });
  await input.fill("https://x.com/other/status/123");
  await verify.click();
  await expect(row.getByRole("alert")).toContainText("@folio");
  expect(submitted).toHaveLength(0);
  const excluded = "https://x.com/folio/status/123";
  await input.fill(excluded);
  await verify.click();
  await expect(row.getByRole("alert")).toContainText("已排除");
  await expect(input).toHaveValue(excluded);
  await input.fill("https://x.com/Folio/status/2125830110867837229?s=19");
  await verify.click();
  await expect(main.getByRole("status")).toContainText("已重新排队");
  await expect(row).toContainText("待补齐");
  await expect(row).toContainText("FxEmbed · 媒体列表 · 已读 3 页");
  await expect(row).toContainText("纯文字帖和回复可能缺失");
  await expect(row).toContainText(
    "本站已存 16 条 · 抓取时主页显示 19 条 · 媒体帖 14 条",
  );
  await expect(row).not.toContainText("已完成");
  expect(submitted).toEqual([
    { text: "@folio", anchorPostId: "123" },
    { text: "@folio", anchorPostId: "2125830110867837229" },
  ]);
  expect(
    await page.evaluate(() => document.documentElement.scrollWidth),
  ).toBeLessThanOrEqual(360);
});
