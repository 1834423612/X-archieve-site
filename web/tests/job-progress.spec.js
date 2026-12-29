import { expect, test } from "./reader-fixture";

const now = "2026-01-10T16:00:00Z";
const later = "2099-01-01T03:04:05Z";

function timeline() {
  return {
    id: "7",
    target: "reader",
    mode: "timeline",
    provider: "fxembed",
    requestSource: "pool",
    state: "leased",
    queueStage: "running",
    hasProgress: true,
    pages: 1,
    endpoint: "fxembed-v2-profile-statuses",
    attempts: 1,
    error: "http_500",
    updatedAt: now,
    author: {
      id: "700",
      name: "这是一个需要在手机上截断的长昵称",
      handle: "reader",
    },
    mirror: { state: "unavailable", added: 0 },
    archivedPosts: 9100,
    poolProgress: {
      pages: 34,
      added: 280,
      route: "replies",
      hasMore: true,
      preferred: true,
      retryAt: null,
    },
    requestStats: {
      requests: 41,
      succeeded: 38,
      failed: 2,
      limited: 1,
      lastAt: now,
      lastSource: "pool",
      lastStatus: 200,
      lastRoute: "replies",
      lastOk: true,
      sources: {
        pool: { requests: 34, succeeded: 34, failed: 0, limited: 0 },
        mirror: { requests: 3, succeeded: 1, failed: 2, limited: 0 },
        official: { requests: 4, succeeded: 3, failed: 0, limited: 1 },
      },
    },
  };
}

async function openQueue(page, jobs) {
  await page.route("**/api/**", (route) =>
    route.fulfill({
      json:
        new URL(route.request().url()).pathname === "/api/crawl"
          ? {
              jobs,
              targets: [],
              page: 1,
              pages: 1,
              interval: 6,
              pageBudget: 25,
              syncSeconds: 3600,
              dualSource: true,
              poolEnabled: true,
              counts: {
                all: jobs.length,
                active: jobs.length,
                paused: 0,
                done: 0,
                partial: 0,
              },
            }
          : { posts: 0, accounts: [], jobs: [], targets: [] },
    }),
  );
  await page.goto("/crawl");
  const row = page.locator('[data-job-id="7"]');
  await expect(row).toBeVisible();
  return row;
}

test("独立显示小号池和普通列表进度，历史记录留在详情", async ({ page }) => {
  await page.setViewportSize({ width: 320, height: 700 });
  const row = await openQueue(page, [timeline()]);
  await expect(row).toHaveAttribute("data-reading-item", "crawl-7");
  const visible = await row.innerText();
  expect(visible).toMatch(/小号池抓取中/);
  expect(visible).toMatch(/已读 34 页\s+本轮新增 280 条/);
  expect(visible).toContain("帖子和本人回复");
  expect(visible).toContain("已读 1 页");
  expect(visible).not.toMatch(
    /35 页|新增 280 条主帖|HTTP 500|交由官方|本站已存/,
  );
  expect((await row.boundingBox()).height).toBeLessThanOrEqual(188);
  await expect(row.getByRole("button", { name: "暂停任务" })).toBeVisible();
  await row.getByText("任务详情", { exact: true }).click();
  const details = await row.innerText();
  expect(details).toContain("本站已存 9100 条");
  expect(details).toContain("上次状态码 http_500");
  expect(details).toMatch(/请求 41 次.*成功 38.*失败 2.*限流 1/);
  expect(details).toContain("小号池 34 次");
  expect(details).toContain("自建 3 次");
  expect(details).toContain("官方 4 次");
  expect(details).toContain("HTTP 200 · 成功");
  expect(await page.evaluate(() => document.documentElement.scrollWidth)).toBe(
    320,
  );
});

test("只为小号池自身的续抓等待，媒体帖与评论进度分开", async ({ page }) => {
  const job = timeline();
  Object.assign(job, { state: "ready", queueStage: "continue", error: null });
  Object.assign(job.poolProgress, { route: "media", retryAt: later });
  const row = await openQueue(page, [
    job,
    {
      id: "8",
      mode: "status",
      state: "ready",
      queueStage: "new",
      target: "800",
      pages: 0,
      provider: "fxembed",
      requestSource: "official",
      updatedAt: now,
      replyQueue: true,
      replyExpected: 9,
      poolProgress: null,
    },
  ]);
  await expect(row.locator("time:visible")).toHaveAttribute("datetime", later);
  expect(await row.innerText()).toMatch(/媒体帖/);
  expect(await row.innerText()).toContain("续抓");
  const comments = page.locator('[data-job-id="8"]');
  expect(await comments.innerText()).toContain("评论补抓");
  expect(await comments.innerText()).not.toMatch(/媒体帖|主帖|小号池|续抓/);
});

test("普通来源已接手时仍可核对小号池进度，不沿用旧等待和错误", async ({
  page,
}) => {
  const job = timeline();
  Object.assign(job, {
    state: "ready",
    queueStage: "continue",
    requestSource: "official",
    pages: 12,
  });
  Object.assign(job.poolProgress, { preferred: false, retryAt: later });
  const row = await openQueue(page, [job]);
  const visible = await row.innerText();
  expect(visible.indexOf("已读 12 页")).toBeLessThan(
    visible.indexOf("已读 34 页"),
  );
  expect(visible).toContain("已读 12 页");
  expect(visible).not.toMatch(/已读 46 页|HTTP 500|上次|限流/);
  await expect(row.locator("time:visible")).toHaveCount(0);
});

test("仅页数或状态切换时短亮，刷新旧数据和减少动态效果时不闪动", async ({
  page,
}) => {
  await page.emulateMedia({ reducedMotion: "no-preference" });
  await page.addInitScript(() => {
    const animate = Element.prototype.animate;
    window.progressEffects = [];
    Element.prototype.animate = function (frames, options) {
      if (this.closest("[data-job-id]") && frames[0]?.backgroundColor)
        window.progressEffects.push(options.duration);
      return animate.call(this, frames, options);
    };
  });
  const job = timeline();
  const row = await openQueue(page, [job]);
  const effects = () => page.evaluate(() => window.progressEffects);
  const refresh = async () => {
    const response = page.waitForResponse(
      (r) => new URL(r.url()).pathname === "/api/crawl",
    );
    await page.getByRole("button", { name: "刷新抓取状态" }).click();
    await response;
  };
  expect(await effects()).toEqual([]);
  await refresh();
  job.poolProgress.pages++;
  await refresh();
  await expect(row).toContainText("已读 35 页");
  await expect.poll(effects).toEqual([200]);
  Object.assign(job, { state: "ready", queueStage: "continue" });
  await refresh();
  await expect.poll(effects).toEqual([200, 200]);
  await page.emulateMedia({ reducedMotion: "reduce" });
  job.poolProgress.pages++;
  await refresh();
  await expect(row).toContainText("已读 36 页");
  expect(await effects()).toEqual([200, 200]);
});

test("评论页数按各来源累计，小号池的页数和新增回复单列", async ({ page }) => {
  await page.setViewportSize({ width: 320, height: 740 });
  const job = {
    id: "7",
    target: "800",
    mode: "status",
    provider: "fxembed",
    requestSource: "pool",
    state: "leased",
    queueStage: "running",
    updatedAt: now,
    pages: 7,
    replyQueue: true,
    replyCount: 32,
    poolProgress: { pages: 3, added: 9, route: null, hasMore: true, preferred: true },
  };
  const row = await openQueue(page, [
    job,
    {
      ...job,
      id: "8",
      target: "801",
      requestSource: "official",
      replyQueue: false,
      poolProgress: { ...job.poolProgress, preferred: false, added: 0, hasMore: false },
    },
  ]);
  const comments = page.locator('[data-job-id="8"]');
  for (const item of [row, comments]) {
    const visible = await item.innerText();
    expect(visible).toContain("累计已读 7 页");
    expect(visible).toContain("小号池 · 已读 3 页");
    expect(visible).toContain("已保存 32 条评论");
    expect(visible).not.toMatch(/10 页|账号时间线|主列表|帖子和本人回复/);
  }
  await expect(row).toContainText("评论补抓");
  await expect(row).toContainText("本轮新增 9 条回复");
  await expect(row).toContainText("已存断点");
  await expect(comments).toContainText("评论 · 累计已读");
  await expect(comments).toContainText("本轮新增 0 条回复");
  await expect(comments).not.toContainText("已存断点");
  expect(await page.evaluate(() => document.documentElement.scrollWidth)).toBe(320);
});
