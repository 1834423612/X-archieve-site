import { expect, test } from "./reader-fixture";

const sample = (id) => ({
  id: String(id),
  target: "user" + id,
  mode: "timeline",
  state: "ready",
  provider: "fxembed",
  pages: id,
  queueStage: "continue",
  hasProgress: true,
  attempts: 0,
  maxAttempts: 12,
  requestSource: "official",
});
async function setup(page) {
  const jobs = Array.from({ length: 16 }, (_, i) => sample(i + 1));
  const live = {
    jobs,
    watched: [],
    counts: { all: 60, active: 50, done: 10 },
    interval: 6,
    pageBudget: 25,
    syncSeconds: 3600,
    targets: [],
    page: 1,
    pages: 2,
    dualSource: true,
    poolEnabled: true,
    runningSources: { official: 1, pool: 1 },
    currentWork: {
      official: { handle: "user1", pages: 1, id: "1", mode: "timeline" },
      pool: { handle: "aLongHandle1234", pages: 29, id: "2", mode: "timeline" },
    },
    activity: { running: 2, queued: 30, retrying: 18 },
    breakdown: {
      fresh: 4,
      continuing: 26,
      queuedDue: 10,
      queuedCooling: 20,
      retryCooling: 11,
      retryScheduled: 4,
      retryDue: 3,
      history: 15,
      replies: 6,
      timelines: 40,
      accounts: 15,
    },
    metrics: {
      windowMinutes: 15,
      asOf: new Date().toISOString(),
      created: 33,
      createdBy: { sync: 10, replies: 16, history: 2, other: 5 },
      replyQueueLimit: 12,
      completed: 27,
      requests: 117,
      succeeded: 103,
      failed: 14,
      sources: {
        official: { requests: 44, succeeded: 36, failed: 8, limited: 1 },
        mirror: { requests: 13, succeeded: 10, failed: 3, limited: 0 },
        pool: {
          requests: 60,
          succeeded: 57,
          failed: 3,
          limited: 1,
          poolWaits: 1,
          savedPages: 41,
          added: 12,
          duplicates: 42,
          excluded: 4,
          emptyPages: 3,
          measuredPages: 18,
          lastAt: "2026-02-11T15:30:00Z",
          lastRoute: "statuses",
          lastOk: false,
          lastStatus: 500,
        },
      },
      trend: Array.from({ length: 15 }, (_, i) => ({
        at: new Date(Date.now() - 60000 * (14 - i)).toISOString(),
        requests: i + 1,
        succeeded: i,
        failed: 1,
      })),
    },
  };
  const queries = [];
  await page.route("**/api/**", async (r) => {
    const u = new URL(r.request().url());
    if (u.pathname === "/api/crawl") {
      queries.push(u.searchParams);
      const page = Math.min(Number(u.searchParams.get("page")) || 1, live.pages);
      return r.fulfill({ json: { ...live, page } });
    }
    return r.fulfill({
      json: { posts: 0, accounts: [], jobs: [], targets: [] },
    });
  });
  await page.goto("/crawl");
  await expect(page.locator('[data-job-id="1"]')).toBeVisible();
  return { live, queries };
}
for (const width of [340, 1366]) {
  test("首屏保存和历史翻页不冒充完整同步 " + width, async ({ page }) => {
    await page.setViewportSize({ width, height: 855 });
    const { live } = await setup(page);
    live.targets = [
      { handle: "notempty", source: "fxembed", state: "syncing", headSaved: true, historyJobs: 2 },
      { handle: "awaiting", source: "fxembed", state: "syncing", headSaved: false, historyJobs: 0 },
      { handle: "partial", source: "fxembed", state: "syncing", headSaved: false, poolAdded: 77 },
    ];
    await page.getByRole("group", { name: "筛选抓取任务" }).getByRole("button", { name: "账号" }).click();
    const archived = page.locator('[data-reading-item="crawl-account-notempty"]');
    await expect(archived).toContainText("首屏已保存");
    await expect(archived).toContainText("历史续抓 2 项");
    await expect(archived).not.toContainText("尚无同步记录");
    await expect(archived).not.toContainText("上次同步");
    await expect(page.locator('[data-reading-item="crawl-account-awaiting"]')).toContainText("等待首屏");
    const partial = page.locator('[data-reading-item="crawl-account-partial"]');
    await expect(partial).toContainText("号池已保存 77 条");
    await expect(partial).not.toContainText(/等待首屏|上次同步/);
    expect(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth)).toBe(true);
  });

  test("首次抓取单独核对正在运行和等待的首屏，完成后可以返回 " + width, async ({ page }) => {
    await page.setViewportSize({ width, height: 855 });
    const { live, queries } = await setup(page);
    const progress = page.getByRole("group", { name: "公开抓取进度" });
    Object.assign(live.breakdown, { first: 3, fresh: 1, continuing: 18, otherQueued: 11 });
    live.jobs = [{ ...sample(3), deferredHistory: true }];
    await progress.getByRole("button", { name: /查看排队中/ }).click();
    await expect(page.locator('[data-job-id="3"]')).toContainText("历史续抓");
    const first = progress.getByRole("button", { name: /首次抓取/ });
    await expect(first).toContainText("3 项");
    await expect(progress).toContainText("首次 1");
    await progress.getByText("队列明细", { exact: true }).click();
    await expect(progress).toContainText("其他 11");
    await progress.getByText("队列明细", { exact: true }).click();
    live.jobs = [
      { ...sample(199), firstCapture: true, pages: 0, state: "leased" },
      { ...sample(200), firstCapture: true, mode: "status", pages: 0 },
      { ...sample(201), firstCapture: true, queueStage: "retry", autoRetry: true },
    ];
    await first.click();
    await expect.poll(() => queries.at(-1).get("filter")).toBe("first");
    await expect(first).toHaveAttribute("aria-pressed", "true");
    await expect(page.locator('[data-job-id="199"]')).toContainText("账号首屏");
    await expect(page.locator('[data-job-id="200"]')).toContainText("首次抓取单帖");
    expect(await page.evaluate(() => document.documentElement.scrollWidth)).toBeLessThanOrEqual(width);
    live.jobs = [];
    live.pages = 1;
    Object.assign(live.breakdown, { first: 0, fresh: 0 });
    await page.evaluate(() => window.dispatchEvent(new Event("online")));
    await expect(page.getByText("当前没有首次抓取任务")).toBeVisible();
    live.jobs = [sample(1)];
    await first.click();
    await expect.poll(() => queries.at(-1).get("filter")).toBe("all");
    await expect(first).toHaveCount(0);
  });
}

for (const width of [360, 1376]) {
  test("跨页重试等待项，区分受限与来源核实 " + width, async ({ page }) => {
    await page.setViewportSize({ width, height: 820 });
    const { live } = await setup(page);
    live.counts.paused = 25;
    live.jobs = [
      { ...sample(1), state: "paused", error: "http_401" },
      { ...sample(2), state: "paused", error: "post_restricted" },
      { ...sample(3), state: "paused", error: "sources_forbidden" },
    ];
    let requests = 0;
    await page.route("**/api/jobs/force-run", async (route) => {
      expect(route.request().method()).toBe("POST");
      expect(route.request().postDataJSON()).toEqual({ filter: "paused" });
      requests++;
      await route.fulfill({ json: { queued: 18, waiting: 6, skipped: 7 }, status: 202 });
    });
    await page.getByRole("button", { name: "待处理", exact: true }).click();
    await expect(page.locator('[data-job-id="2"]')).toContainText("访问受限");
    await expect(page.locator('[data-job-id="3"]')).toContainText("多源 403");
    const button = page.getByRole("button", { name: "一键重试", exact: true });
    await button.click();
    await expect(page.getByText("已重新排队 18 项", { exact: false })).toBeVisible();
    await expect(page.getByRole("status").filter({ hasText: "其中 6 项" })).toContainText("跳过 7 项");
    expect(requests).toBe(1);
    expect(await page.evaluate(() => document.documentElement.scrollWidth)).toBeLessThanOrEqual(width);
  });
}

test("跨页无可重试任务时列出跳过原因，明确受限的任务保留说明并停止重试", async ({ page }) => {
  await page.setViewportSize({ width: 320, height: 740 });
  const { live } = await setup(page);
  const errors = ["post_restricted", "post_deleted", "http_410"];
  live.jobs = errors.map((error, i) => ({
    ...sample(i + 1), mode: "status", state: "dead_letter", error,
  }));
  live.counts.paused = 6;
  await page.route("**/api/jobs/force-run", (route) => route.fulfill({
    status: 202,
    json: { queued: 0, waiting: 0, skipped: 6, blocked: { restricted: 3, superseded: 2, other: 1 } },
  }));
  await page.getByRole("button", { name: "待处理", exact: true }).click();
  for (const [i, reason] of ["限制", "删除", "不再提供"].entries()) {
    const row = page.locator('[data-job-id="' + (i + 1) + '"]');
    await expect(row).toContainText(reason);
    await expect(row).not.toContainText("可手动重试");
    await expect(row.getByRole("button", { name: /重试|重新查询/ })).toHaveCount(0);
  }
  await page.getByRole("button", { name: "一键重试" }).click();
  const result = page.getByRole("status").filter({ hasText: "跳过 6 项" });
  await expect(result).toContainText("受限 3 项");
  await expect(result).toContainText("已有更新任务 2 项");
  await expect(result).toContainText("其他 1 项");
  expect(await page.evaluate(() => document.documentElement.scrollWidth)).toBeLessThanOrEqual(320);
});

test("原帖暂缺和评论作者待核对时使用受限的公开重查，停用报告仍可逐项核验", async ({ page }) => {
  const { live } = await setup(page);
  live.jobs = ["status_unavailable", "post_unavailable", "timeline_owner_mismatch",
    "profile_suspended", "profile_suspected", "timeline_owner_mismatch"].map((error, i) => ({
    ...sample(i + 1), mode: i < 3 || i === 5 ? "status" : "timeline", state: "paused", error, replyQueue: i === 2,
  }));
  live.counts.paused = live.jobs.length;
  const requests = [];
  await page.route("**/api/jobs/force-run", (route) => {
    requests.push(route.request().postDataJSON());
    return route.fulfill({ status: 202, json: { queued: 1, waiting: 0, skipped: 0 } });
  });
  await page.route("**/api/jobs/4/retry", (route) => route.fulfill({
    status: 409, json: { error: "核验期间任务已变化。" },
  }));
  await page.route("**/api/jobs/5/retry", (route) => route.fulfill({ json: { queued: "5" } }));
  await page.getByRole("button", { name: "待处理", exact: true }).click();
  for (const id of ["1", "2", "3"]) {
    const row = page.locator('[data-job-id="' + id + '"]');
    await row.getByRole("button", { name: "立即重试" }).click();
    await expect.poll(() => requests.at(-1)).toEqual({ filter: "paused", id });
  }
  const queue = page.getByRole("region", { name: "抓取队列" });
  await queue.locator('[data-job-id="4"]').getByRole("button", { name: "重新查询" }).click();
  await expect(queue.getByRole("alert")).toContainText("核验期间任务已变化");
  const suspected = queue.locator('[data-job-id="5"]');
  await expect(suspected).toContainText("疑似停用");
  await suspected.getByRole("button", { name: "重新查询" }).click();
  await expect(queue.getByRole("status").filter({ hasText: "已重新排队" })).toBeVisible();
  await expect(queue.locator('[data-job-id="6"]').getByRole("button", { name: /重试/ })).toHaveCount(0);
  expect(requests).toHaveLength(3);
});

test("全页启动仅提交当前分类，单项保留暂停和限流反馈", async ({ page }) => {
  await page.setViewportSize({ width: 320, height: 810 });
  const { live } = await setup(page);
  const main = page.getByRole("main");
  const requests = [];
  await page.route("**/api/jobs/force-run", (route) => {
    const request = route.request().postDataJSON();
    requests.push(request);
    const queued = request.id ? 1 : 26;
    return route.fulfill({ json: { queued, waiting: 1, skipped: 0 }, status: 202 });
  });
  for (const [filter, name, item, label] of [
    ["active", /^未完成$/, sample(1), "立即开始"],
    ["queued", /查看排队中/, sample(2), "立即开始"],
    ["retry", /自动重试 18 项/, { ...sample(3), autoRetry: true, queueStage: "retry" }, "立即重试"],
    ["partial", /^待补齐$/, { ...sample(4), state: "succeeded", needsCoverage: true }, "立即补抓"],
  ]) {
    live.jobs = [item];
    live.counts.partial = 26;
    await main.getByRole("button", { name }).click();
    const row = page.locator('[data-job-id="' + item.id + '"]');
    const run = row.getByRole("button", { name: label });
    await expect(run).toBeVisible();
    if (item.state === "ready") {
      await expect(row.getByRole("button", { name: /暂停任务/ })).toBeVisible();
    }
    await run.click();
    await expect.poll(() => requests.at(-1)).toEqual({ filter, id: item.id });
    await expect(main.getByText(/其中 1 项/)).toBeVisible();
    const all = main.getByRole("group", { name: "跨页运行" });
    await expect(all).toContainText("全部 2 页");
    await all.getByRole("button").click();
    await expect.poll(() => requests.at(-1)).toEqual({ filter });
    await expect(main.getByText(/已重新排队 26 项/)).toBeVisible();
    expect(await page.evaluate(() => document.documentElement.scrollWidth)).toBeLessThanOrEqual(320);
  }
  expect(requests).toHaveLength(8);
});

test("原帖范围变化允许再次核实，明确受限或手动暂停不走批量运行接口", async ({ page }) => {
  const { live } = await setup(page);
  live.jobs = [
    { ...sample(30524), mode: "status", target: "123456789", state: "paused", error: "reply_scope_changed", replyScope: "unavailable" },
    { ...sample(2), state: "paused", error: "post_protected" },
    { ...sample(3), state: "paused", error: "manual_pause" },
    { ...sample(4), mode: "status", state: "paused", error: "reply_scope_changed", replyScope: "eligible" },
  ];
  live.counts.paused = 4;
  let request;
  let refresh;
  await page.route("**/api/crawl", (route) => {
    refresh = route.request().postDataJSON();
    return route.fulfill({ json: { queued: 1 }, status: 202 });
  });
  await page.route("**/api/jobs/force-run", (route) => {
    request = route.request().postDataJSON();
    return route.fulfill({ json: { error: "原帖暂时无法核对，已保留原记录。" }, status: 409 });
  });
  await page.getByRole("button", { name: "待处理", exact: true }).click();
  await page.locator('[data-job-id="4"]').getByRole("button", { name: "重新核实" }).click();
  await expect(page.getByRole("main").getByRole("alert")).toContainText("原帖暂时无法核对");
  expect(request).toEqual({ filter: "paused", id: "4" });
  for (const id of ["2", "3"])
    await expect(page.locator('[data-job-id="' + id + '"]').getByRole("button", { name: "立即重试" })).toHaveCount(0);
  await expect(page.locator('[data-job-id="3"]').getByRole("button", { name: "恢复任务" })).toBeVisible();
  expect(refresh).toBeUndefined();
  await page.locator('[data-job-id="30524"]').getByRole("button", { name: "更新公开快照" }).click();
  await expect.poll(() => refresh).toEqual({ text: "https://x.com/i/web/status/123456789", refresh: true });
  await expect(page.getByRole("status").filter({ hasText: "已加入 1 条帖子" })).toBeVisible();
});

async function stallNextRead(page) {
  await page.evaluate(() => {
    const original = window.fetch;
    window.stalledRead = "pending";
    window.fetch = (url, options) => {
      if (!String(url).startsWith("/api/crawl?")) return original(url, options);
      window.fetch = original;
      window.stalledRead = "waiting";
      return new Promise((_, reject) => {
        options.signal.addEventListener("abort", () => {
          window.stalledRead = "cancelled";
          reject(options.signal.reason);
        });
      });
    };
  });
  await page.getByRole("button", { name: "刷新抓取状态" }).click();
  await expect.poll(() => page.evaluate(() => window.stalledRead)).toBe("waiting");
}

test("队列读取超时后保留原有任务，自动重试并解除刷新锁", async ({ page }) => {
  await page.clock.install();
  const { live } = await setup(page);
  await stallNextRead(page);
  live.jobs = [sample(99)];
  await page.clock.fastForward(26_000);
  await expect(page.getByText(/抓取状态读取超时/)).toBeVisible();
  await expect(page.locator('[data-job-id="1"]')).toBeVisible();
  await expect(page.getByRole("button", { name: "刷新抓取状态" })).toBeEnabled();
  await page.clock.fastForward(8_500);
  await expect(page.locator('[data-job-id="99"]')).toBeVisible();
  await expect(page.getByText(/抓取状态读取超时/)).toHaveCount(0);
});

test("短暂切换窗口复用新鲜结果和未完成的队列读取，保留原轮询时间", async ({ page }) => {
  await page.clock.install();
  const { live, queries } = await setup(page);
  const before = queries.length;
  const focus = () => page.evaluate(() => window.dispatchEvent(new Event("focus")));
  await focus();
  await page.clock.fastForward(250);
  await page.evaluate(() => {
    Object.defineProperty(document, "hidden", { configurable: true, value: true });
    document.dispatchEvent(new Event("visibilitychange"));
    delete document.hidden;
    document.dispatchEvent(new Event("visibilitychange"));
    window.dispatchEvent(new Event("focus"));
  });
  await page.clock.fastForward(250);
  live.jobs = [sample(97)];
  await page.clock.fastForward(3100);
  await expect(page.locator('[data-job-id="97"]')).toBeVisible();
  expect(queries.length).toBe(before + 1);

  let calls = 0, release;
  const held = new Promise((resolve) => { release = resolve; });
  await page.route("**/api/crawl?*", async (route) => {
    calls++;
    await held;
    await route.fallback();
  });
  try {
    live.jobs = [sample(98)];
    await page.getByRole("button", { name: "刷新抓取状态" }).click();
    await expect.poll(() => calls).toBe(1);
    await focus();
    await page.clock.fastForward(500);
    await focus();
    await page.clock.fastForward(500);
  } finally {
    release();
  }
  await expect(page.locator('[data-job-id="98"]')).toBeVisible();
  await page.clock.fastForward(2500);
  expect(calls).toBe(1);
  expect(queries.length).toBe(before + 2);
});

test("系统唤醒或恢复历史页面时，即使没有可见性变化也重新读取", async ({ page }) => {
  const { live } = await setup(page);
  await stallNextRead(page);
  live.jobs = [sample(91)];
  await page.evaluate(() => window.dispatchEvent(new Event("focus")));
  await expect(page.locator('[data-job-id="91"]')).toBeVisible();
  await stallNextRead(page);
  live.jobs = [sample(92)];
  await page.evaluate(() => {
    window.dispatchEvent(new PageTransitionEvent("pageshow", { persisted: true }));
  });
  await expect(page.locator('[data-job-id="92"]')).toBeVisible();
});

test("隐藏和断网取消挂起读取，恢复事件合并，写请求不重发", async ({ page }) => {
  const { live, queries } = await setup(page);
  const writes = [];
  let finish;
  const pending = new Promise((resolve) => { finish = resolve; });
  await page.route("**/api/jobs/force-run", async (route) => {
    writes.push(route.request().postDataJSON());
    await pending;
    await route.fulfill({ json: { queued: 1, waiting: 0, skipped: 0 } });
  });
  try {
    await page.locator('[data-job-id="1"]').getByRole("button", { name: "立即开始" }).click();
    await expect.poll(() => writes.length).toBe(1);
    await stallNextRead(page);
    live.jobs = [sample(98)];
    const before = queries.length;
    await page.evaluate(() => {
      Object.defineProperty(document, "hidden", { configurable: true, value: true });
      document.dispatchEvent(new Event("visibilitychange"));
    });
    await expect.poll(() => page.evaluate(() => window.stalledRead)).toBe("cancelled");
    await page.evaluate(() => {
      delete document.hidden;
      document.dispatchEvent(new Event("visibilitychange"));
      window.dispatchEvent(new PageTransitionEvent("pageshow", { persisted: true }));
      window.dispatchEvent(new Event("focus"));
    });
    await expect(page.locator('[data-job-id="98"]')).toBeVisible();
    await stallNextRead(page);
    live.jobs = [sample(99)];
    await page.evaluate(() => window.dispatchEvent(new Event("offline")));
    await expect.poll(() => page.evaluate(() => window.stalledRead)).toBe("cancelled");
    await expect(page.locator('[data-job-id="98"]')).toBeVisible();
    expect(queries.length).toBe(before + 1);
    await page.evaluate(() => window.dispatchEvent(new Event("online")));
    await expect(page.locator('[data-job-id="99"]')).toBeVisible();
    expect(queries.length).toBe(before + 2);
  } finally {
    finish();
  }
  await expect(page.getByText(/已重新排队 1 项/)).toBeVisible();
  expect(writes).toEqual([{ filter: "active", id: "1" }]);
});

test("提交后未收到确认会解除操作锁并保留输入，只重新查询队列", async ({ page }) => {
  await page.clock.install();
  const { live } = await setup(page);
  await page.evaluate(() => {
    const original = window.fetch;
    window.writeAttempts = 0;
    window.fetch = (url, options) => {
      if (url !== "/api/crawl" || options.method !== "POST") return original(url, options);
      window.writeAttempts++;
      return new Promise((_, reject) => {
        options.signal?.addEventListener("abort", () => reject(options.signal.reason));
      });
    };
  });
  const input = page.getByRole("textbox", { name: "帖子链接或账号" });
  await input.fill("@archived");
  await input.press("Control+Enter");
  await page.getByRole("button",{name:"确认加入队列"}).click();
  await expect(page.getByRole("button",{name:"提交中…"})).toBeDisabled();
  await page.clock.fastForward(30_000);
  await expect(page.getByRole("button",{name:"提交中…"})).toBeDisabled();
  live.jobs = [sample(92)];
  await page.clock.fastForward(100_000);
  // Preserve the per-account choices on a missing acknowledgement. The user
  // can inspect the queue without resubmitting, then reopen the original text.
  await expect(page.getByRole("button", { name: "确认加入队列" })).toBeEnabled();
  await expect(page.getByText(/操作结果未确认/)).toBeVisible();
  await page.getByRole("button", { name: "返回编辑" }).click();
  await expect(input).toBeEnabled();
  await expect(input).toHaveValue("@archived");
  await expect(page.getByText(/操作结果未确认/)).toBeVisible();
  await expect(page.locator('[data-job-id="92"]')).toBeVisible();
  expect(await page.evaluate(() => window.writeAttempts)).toBe(1);
});

test("来源核实提示优先于单一来源冷却", async ({ page }) => {
  const { live } = await setup(page);
  live.jobs[0] = {
    ...sample(1), error: "source_check", queueStage: "checking",
    reviewSources: ["pool"], routeCoolingUntil: new Date(Date.now() + 60000).toISOString(),
  };
  live.jobs[1] = {
    ...sample(2), error: "source_check", queueStage: "checking",
    missingSources: ["official"], pages: 0, hasProgress: false,
  };
  live.jobs[2] = {
    ...sample(3), state: "paused", error: "sources_missing", queueStage: "paused",
    missingSources: ["official", "pool"], pages: 0, hasProgress: false,
  };
  await page.getByRole("button", { name: "刷新抓取状态" }).evaluate((b) => b.click());
  await expect(page.locator('[data-job-id="1"]')).toContainText("换源核实", { timeout: 10000 });
  await expect(page.locator('[data-job-id="1"]')).toContainText("小号池返回 403");
  await expect(page.locator('[data-job-id="2"]')).toContainText("官方未找到账号");
  await expect(page.locator('[data-job-id="3"]')).toContainText("多个公开来源都未找到该账号");
});
test("任务维持阅读位置、跟踪跨页并且不遗留过时状态", async ({ page }) => {
  const { live, queries } = await setup(page);
  const row = page.locator('[data-job-id="6"]');
  await row.locator("summary").first().click();
  await row.evaluate((e) =>
    window.scrollBy(0, e.getBoundingClientRect().y - 140),
  );
  const y = await row.evaluate((e) => e.getBoundingClientRect().y);
  live.jobs = [sample(22), ...live.jobs.slice().reverse()].filter(
    (j) => j.id !== "6",
  );
  live.watched = [
    {
      ...sample(6),
      pages: 67,
      state: "leased",
      queueStage: "running",
      requestSource: "pool",
    },
  ];
  await page
    .getByRole("button", { name: "刷新抓取状态" })
    .evaluate((b) => b.click());
  await expect(row).toContainText("67 页");
  await expect(page.locator("[data-job-id]").first()).toHaveAttribute("data-job-id", "22");
  await expect(page.locator("[data-job-id]")).toHaveCount(17);
  await expect(row.locator("details[open]")).toHaveCount(1);
  expect(queries.at(-1).get("watch").split(",")).toContain("6");
  expect(
    Math.abs((await row.evaluate((e) => e.getBoundingClientRect().y)) - y),
  ).toBeLessThan(10);
  await row.getByRole("button", { name: /跟踪任务/ }).click();
  await page.getByRole("button", { name: /查看跟踪/ }).click();
  await expect(page.locator("[data-job-id]")).toHaveCount(1);
  await expect(row).toBeVisible();
  await page.reload();
  await expect(row).toBeVisible();
  await expect(page.locator("[data-job-id]")).toHaveCount(1);
  await row.getByRole("button", { name: /取消跟踪/ }).click();
  await expect(row).toHaveCount(0);
});
for (const width of [320, 390, 1376]) {
  test("来源表现和新入队完成独立核对 " + width, async ({ page }) => {
    await page.setViewportSize({ width, height: 900 });
    await page.emulateMedia({ reducedMotion: "reduce" });
    const { queries } = await setup(page);
    const main = page.getByRole("main");
    await expect(
      main.getByRole("group", { name: "公开抓取进度" }),
    ).toContainText("续抓 26");
    if (width < 1070)
      await page.getByRole("button", { name: /查看来源表现/ }).click();
    const performance = page.getByRole("region", { name: "来源表现" });
    await expect(performance).toBeVisible();
    await expect(performance).toContainText("95%");
    await expect(performance).toContainText("41 页");
    await expect(performance).toContainText("新增 12");
    await expect(performance).toContainText("新入队");
    await expect(performance).toContainText("完成");
    const incoming = performance.getByRole("group", { name: "新入队来源" });
    await expect(incoming).toContainText("账号同步 10");
    await expect(incoming).toContainText("回复补查 16");
    await expect(incoming).toContainText("历史补抓 2");
    await expect(incoming).toContainText("手动或其他 5");
    await expect(performance).toContainText("1 小时");
    await expect(performance).toContainText("补位上限 12 项");
    await expect(performance).toContainText("已有 42 条次");
    await expect(performance).toContainText("空页 3");
    await expect(performance).toContainText("3 次失败中有 1 次是号池繁忙");
    await performance.getByRole("button", { name: "小号池请求详情" }).click();
    await expect(
      performance.getByRole("region", { name: "小号池最近请求" }),
    ).toContainText("帖子列表 · 失败（500）");
    await expect(
      performance.getByRole("region", { name: "小号池最近请求" }),
    ).toContainText("号池繁忙（503）1 次");
    await expect(
      main.getByRole("group", { name: "公开来源状态" }),
    ).toContainText("@aLongHandle1234");
    await expect(
      main.getByRole("group", { name: "公开来源状态" }),
    ).toContainText("29 页");
    expect(
      await page.evaluate(() => document.documentElement.scrollWidth),
    ).toBeLessThanOrEqual(width);
    await main.getByRole("button", { name: /查看排队/ }).click();
    await expect.poll(() => queries.at(-1).get("filter")).toEqual("queued");
    await expect(main.getByText(/首次 4/).first()).toBeVisible();
  });
}

for (const width of [375, 1400]) {
  test("新节点单独显示运行状态和失败计数 " + width, async ({ page }) => {
    await page.setViewportSize({ width, height: 854 });
    const { live } = await setup(page);
    const active = "node_ab12cd2367ef", stopped = "node_8899ee415034";
    live.dualSource = false;
    live.peerSources = { [active]: { until: null } };
    live.runningSources[active] = 1;
    live.currentWork[active] = { handle: "secondUser", pages: 2, id: "7", mode: "timeline" };
    live.metrics.sources[active] = { requests: 8, succeeded: 6, failed: 2, limited: 0 };
    live.metrics.sources[stopped] = { requests: 2, succeeded: 2, failed: 0, limited: 0 };
    live.metrics.trend = live.metrics.trend.map((row) => ({ ...row, sources: {} }));
    Object.assign(live.metrics.trend.at(-1), {
      requests: 10, succeeded: 8, failed: 2,
      sources: { [active]: live.metrics.sources[active], [stopped]: live.metrics.sources[stopped] },
    });
    await page.getByRole("button", { name: "刷新抓取状态" }).click();
    const state = page.getByRole("group", { name: "公开来源状态" });
    await expect(state).toContainText("节点 AB12CD");
    await expect(state).toContainText("secondUser");
    await expect(state).not.toContainText("节点 8899EE");
    if (width < 1000) await page.getByRole("button", { name: "查看来源表现" }).click();
    const report = page.getByRole("region", { name: "来源表现" });
    await expect(report.getByRole("row").filter({ hasText: "节点 AB12CD" })).toContainText("75%");
    await expect(report.getByRole("row").filter({ hasText: "节点 8899EE" })).toContainText("已停用");
    await expect(report.getByRole("group", { name: "各来源请求数" })).toContainText("节点 AB12CD 8失败 2");
    await report.getByRole("button", { name: "节点 AB12CD请求详情" }).click();
    await expect(report.getByLabel("节点 AB12CD最近请求")).toContainText("失败 2");
    expect(await page.evaluate(() => document.documentElement.scrollWidth)).toBeLessThanOrEqual(width);
  });
}

test("匿名镜像停用后保留历史请求，同时标注当前状态", async ({ page }) => {
  const { live } = await setup(page);
  live.dualSource = false;
  live.metrics.sources.mirror = { requests: 10, succeeded: 2, failed: 8, limited: 0 };
  await page.getByRole("button", { name: "刷新抓取状态" }).click();
  const report = page.getByRole("region", { name: "来源表现" });
  const row = report.getByRole("row").filter({ hasText: "自建" });
  await expect(row).toContainText("已停用");
  await expect(row).toContainText("20%");
  await expect(report).toContainText("官方直连");
});

test("补查关闭和旧版统计都不展示虚构的补位额度或来源", async ({ page }) => {
  const { live } = await setup(page);
  const report = page.getByRole("region", { name: "来源表现" });
  live.syncSeconds = 90;
  live.metrics.replyQueueLimit = 0;
  await page.getByRole("button", { name: "刷新抓取状态" }).click();
  await expect(report).toContainText("90 秒");
  await expect(report).toContainText("回复补查已关闭");
  delete live.metrics.createdBy;
  delete live.metrics.replyQueueLimit;
  await page.getByRole("button", { name: "刷新抓取状态" }).click();
  await expect(report.getByRole("group", { name: "新入队来源" })).toHaveCount(0);
  await expect(report).not.toContainText("回复补查已关闭");
  await expect(report).toContainText("新入队 33");
});

test("打开页时的队列基数跨筛选保持，最新任务自动排序", async ({
  page,
}) => {
  const { live } = await setup(page);
  const title = page.getByRole("group", { name: "公开抓取进度" });
  await expect(title).toContainText("队列共 50 项");
  live.activity.queued -= 3;
  live.watched = [live.jobs.at(-1)];
  live.jobs = [sample(40), ...live.jobs.slice(0, -1)];
  await page.getByRole("button", { name: "刷新抓取状态" }).click();
  await expect(title).toContainText("比打开时少 3 项");
  const first = page.locator("[data-job-id]").first();
  await expect(first).toHaveAttribute("data-job-id", "40");
  await expect(page.getByRole("button", { name: /项新动态/ })).toHaveCount(0);
  await expect(page.locator('[data-job-id="16"]')).toHaveCount(0);
  await title.getByRole("button", { name: /查看排队/ }).click();
  await expect(title.getByRole("button", { name: /查看排队/ })).toHaveAttribute(
    "aria-pressed",
    "true",
  );
  await expect(title).toContainText("比打开时少 3 项");
  await title.locator("summary").click();
  await expect(title.getByText(/小号池逐页保存进度/)).toBeVisible();
});

test("滚动并触碰列表后无需点击，自动轮询加入新任务且保持当前行位置", async ({ page }) => {
  await page.setViewportSize({ width: 360, height: 760 });
  const { live } = await setup(page);
  const row = page.locator('[data-job-id="6"]');
  await row.evaluate((el) => {
    window.scrollBy(0, el.getBoundingClientRect().top - 115);
    el.dispatchEvent(new Event("touchstart", { bubbles: true }));
    el.dispatchEvent(new Event("touchend", { bubbles: true }));
  });
  const before = await row.evaluate((el) => el.getBoundingClientRect().top);
  live.watched = [live.jobs.at(-1)];
  live.jobs = [sample(97), ...live.jobs.slice(0, -1)];
  const first = page.locator("[data-job-id]").first();
  await expect(first).toHaveAttribute("data-job-id", "97", { timeout: 8500 });
  await expect(page.locator("[data-job-id]")).toHaveCount(16);
  expect(Math.abs((await row.evaluate((el) => el.getBoundingClientRect().top)) - before)).toBeLessThan(5);
  live.jobs = [sample(98), ...live.jobs.slice(0, -1)];
  await expect(first).toHaveAttribute("data-job-id", "98", { timeout: 8500 });
  await expect(page.getByText(/项新动态/)).toHaveCount(0);
});

test("不同抓取分类保留各自页码，队列缩短时跟随服务端页码", async ({ page }) => {
  const { live, queries } = await setup(page);
  const main = page.getByRole("main");
  await main.getByRole("button", { name: "下一页" }).click();
  await expect(main.getByText("2 / 2")).toBeVisible();
  await main.getByRole("button", { name: "已完成", exact: true }).click();
  await expect(main.getByText("1 / 2")).toBeVisible();
  await main.getByRole("button", { name: "全部", exact: true }).click();
  await expect(main.getByText("2 / 2")).toBeVisible();
  await page.reload();
  await expect(main.getByText("2 / 2")).toBeVisible();
  live.pages = 1;
  await main.getByRole("button", { name: "刷新抓取状态" }).click();
  await expect.poll(() => queries.at(-1).get("page")).toBe("1");
  await expect(main.getByRole("button", { name: "下一页" })).toHaveCount(0);
});
test("跟踪上限、短暂刷新失败与取消操作不会遗留过时的行", async ({ page }) => {
  await setup(page);
  const rows = page.locator("[data-job-id]");
  for (let i = 0; i < 5; i++)
    await rows
      .nth(i)
      .getByRole("button", { name: /跟踪任务/ })
      .click();
  await expect(
    rows.nth(5).getByRole("button", { name: /已跟踪 5 项/ }),
  ).toBeDisabled();
  await page.getByRole("button", { name: /查看跟踪/ }).click();
  await expect(rows).toHaveCount(5);
  await page.route("**/api/crawl?**", (r) =>
    r.fulfill({ status: 500, json: { error: "测试中断" } }),
  );
  await rows
    .first()
    .getByRole("button", { name: /取消跟踪/ })
    .click();
  await expect(rows).toHaveCount(4);
  await expect(page.getByRole("region", { name: "来源表现" })).toContainText(
    "更新中断",
  );
  await expect(rows.first()).toHaveAttribute("data-job-id", "2");
});

for (const width of [320, 1376]) {
  test.describe("来源表现图表 " + width, () => {
    test.use({ hasTouch: width === 320 });
    test("每分钟按来源堆叠，明细、颜色和请求数一致", async ({ page }) => {
      await page.setViewportSize({ width, height: 900 });
      await page.emulateMedia({ reducedMotion: "reduce" });
      const { live } = await setup(page);
      if (width === 320)
        await page.getByRole("button", { name: "查看来源表现" }).click();
      const report = page.getByRole("region", { name: "来源表现" });
      const graph = report.getByRole("group", { name: "逐分钟查看请求结果" });
      const legend = report.getByRole("group", { name: "各来源请求数" });
      // A cached response without per-minute data must not fabricate a split.
      await expect(graph.getByRole("button")).toHaveCount(15);
      await expect(legend).toHaveCount(0);
      live.dualSource = false;
      const { trend, sources } = live.metrics;
      for (const row of trend.slice(5)) {
        Object.assign(row, { requests: 0, succeeded: 0, failed: 0, sources: {} });
      }
      Object.assign(trend[5], {
        requests: 15, succeeded: 15, failed: 0,
        sources: { pool: { requests: 15, succeeded: 15, failed: 0 } },
      });
      Object.assign(trend[0], {
        requests: 0, succeeded: 0, failed: 0, sources: {},
      });
      Object.assign(trend[1], {
        requests: 30, succeeded: 29, failed: 1,
        sources: { pool: { requests: 30, succeeded: 29, failed: 1 } },
      });
      Object.assign(trend[2], {
        requests: 60, succeeded: 54, failed: 6,
        sources: {
          pool: { requests: 15, succeeded: 13, failed: 2 },
          mirror: { requests: 15, succeeded: 14, failed: 1 },
          official: { requests: 30, succeeded: 27, failed: 3 },
        },
      });
      Object.assign(trend[3], {
        requests: 30, succeeded: 0, failed: 30,
        sources: { official: { requests: 30, succeeded: 0, failed: 30 } },
      });
      Object.assign(trend[4], {
        requests: 30, succeeded: 30, failed: 0,
        sources: { official: { requests: 30, succeeded: 30, failed: 0 } },
      });
      await page.getByRole("button", { name: "刷新抓取状态" }).click();
      const minute = graph.getByRole("button").nth(2);
      await expect(minute).toHaveAccessibleName(
        /成功 54 次，失败 6 次.*官方 30 次，失败 3.*自建 15 次，失败 1.*小号池 15 次，失败 2/,
      );
      await expect(legend).toContainText("官方 " + sources.official.requests);
      await expect(legend).toContainText("小号池 " + sources.pool.requests);
      await expect(report).toContainText('15 分钟里有 3 分钟收到小号池的请求结果');
      if (width === 320) {
        await page.evaluate(() => (document.documentElement.dataset.theme = "dark"));
        await minute.tap();
      } else {
        await minute.hover();
      }
      await expect(legend).toContainText("官方 30");
      await expect(legend).toContainText("自建 15");
      await expect(legend).toContainText("小号池 15");
      await expect(legend).toContainText(/官方 30\s*失败 3.*自建 15\s*失败 1.*小号池 15\s*失败 2/);
      const failures = minute.locator("[data-request-failed]");
      await expect(failures).toHaveCount(3);
      const failedParts = await failures.evaluateAll((spans) =>
        spans.map((part) => ({
          percent: Math.round(100 * part.getBoundingClientRect().height / part.parentElement.getBoundingClientRect().height),
          pattern: getComputedStyle(part).backgroundImage,
          color: getComputedStyle(part).backgroundColor,
        })),
      );
      expect(failedParts.map((part) => part.percent)).toEqual([10, 7, 13]);
      expect(failedParts.every((part) => part.pattern.includes("repeating-linear-gradient"))).toBe(true);
      await expect(graph.getByRole("button").nth(3).locator("[data-request-failed]")).toBeVisible();
      await expect(graph.getByRole("button").nth(4).locator("[data-request-failed]")).toHaveCount(0);
      const segments = (node) =>
        node.locator("[data-request-source]").evaluateAll((elements) =>
          elements.map((e) => ({
            source: e.dataset.requestSource,
            color: getComputedStyle(e).backgroundColor,
            height: e.offsetHeight,
          })),
        );
      const columns = await segments(minute);
      expect(columns.map((s) => s.height)).toEqual([40, 20, 20]);
      expect(columns.some((s) => s.color === failedParts[0].color)).toBe(false);
      const rgb = (s) => s.color.match(/\d+/g).map(Number);
      for (const [i, column] of columns.entries()) {
        for (const other of columns.slice(i + 1)) {
          expect(Math.hypot(...rgb(column).map((n, j) => n - rgb(other)[j]))).toBeGreaterThan(145);
        }
      }
      expect(new Set(columns.map((s) => s.color)).size).toBe(3);
      const markers = await segments(legend);
      expect(markers.map((s) => s.color)).toEqual(columns.map((s) => s.color));
      const single = await segments(graph.getByRole("button").nth(1));
      expect(single).toEqual([{ ...columns[2], height: 40 }]);
      expect(await segments(graph.getByRole("button").first())).toEqual([]);
      await minute.focus();
      await minute.press("Escape");
      await expect(legend).toContainText("官方 " + sources.official.requests);
      expect(await page.evaluate(() => document.documentElement.scrollWidth)).toBeLessThanOrEqual(width);
    });
  });
}
