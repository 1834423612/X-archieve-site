import { expect, test } from "./reader-fixture";

const now = "2026-01-15T11:30:00Z";
const soon = "2026-01-15T11:33:14Z";
const later = "2026-01-15T11:45:27Z";

test.use({ timezoneId: "Asia/Shanghai" });

test("已完成的会话只比较直接回复，差额保留在详情，不触发补查", async ({ page }) => {
  await page.setViewportSize({ width: 320, height: 780 });
  const { main, changes } = await dashboard(page, [
    {
      mode: "status",
      target: "83",
      saved: true,
      state: "succeeded",
      replyQueue: true,
      replyExpected: 50,
      replyCount: 30,
      directReplyCount: 26,
      reportedReplies: 44,
      replyState: "visible_only",
      needsCoverage: false,
      replyRechecks: 2,
    },
  ]);
  await main.getByRole("button", { name: "已完成", exact: true }).click();
  const row = main.getByRole("listitem");
  await expect(row).toContainText("已完成");
  await expect(row).toContainText("已保存 30 条评论");
  await expect(row).toContainText("原帖已保存");
  await expect(row.getByRole("link")).toHaveAttribute("href", "/posts/83");
  await row.getByText("任务详情").click();
  const details = row.locator("details[open]");
  await expect(details).toContainText("直接回复 26 条");
  await expect(details).toContainText("来源显示 44 条");
  await expect(details).toContainText("相差 18 条");
  await expect(details).toContainText("更新归档快照");
  await expect(row).not.toContainText(/待补齐|第 3 次|等待空闲名额|来源记录 50|已删除|受保护/);
  await expect(row.getByRole("button", { name: /重试|继续抓取/ })).toHaveCount(0);
  expect(await page.evaluate(() => document.documentElement.scrollWidth)).toBeLessThanOrEqual(320);
  expect(changes).toEqual([]);
});

test("无回复列表时保持中性，不把未知数当零，真实待补齐任务仍保留", async ({ page }) => {
  const saved = {
    mode: "status", state: "succeeded", saved: true, replyState: "visible_only",
    needsCoverage: false, directReplyCount: null, reportedReplies: null, replyCount: null,
  };
  const { main, changes } = await dashboard(page, [
    { ...saved, target: "91" },
    { ...saved, target: "92", reportedReplies: 6, directReplyCount: 0, replyCount: 0 },
    { target: "writer", state: "succeeded", needsCoverage: true, nextSync: soon },
  ]);
  const rows = main.getByRole("listitem");
  const unknown = rows.filter({ hasText: "帖子 91" });
  await unknown.getByText("任务详情").click();
  await expect(unknown).toContainText("本次可见范围");
  await expect(unknown).not.toContainText(/相差|0 条|已删除|私密|待补齐|自动重试/);
  const empty = rows.filter({ hasText: "帖子 92" });
  await empty.getByText("任务详情").click();
  await expect(empty).toContainText("直接回复 0 条");
  await expect(empty).toContainText("相差 6 条");
  const timeline = rows.filter({ hasText: "@writer" });
  await expect(timeline).toContainText("待补齐");
  await expect(timeline).toContainText("下次自动补查");
  expect(changes).toEqual([]);
});

test("补查进度区分评论子任务和文章列表", async ({ page }) => {
  const { main, changes } = await dashboard(page, [
    { mode: "status", target: "853", replyQueue: true, replyExpected: 9 },
    { target: "writer", recoveryRoute: "articles", endpoint: "fxembed-v2-profile-articles" },
  ]);
  await expect(main.getByText("评论补抓", { exact: true })).toBeVisible();
  await expect(main.getByText(/来源记录 9 条评论/)).toBeVisible();
  await expect(main.getByText("补抓文章", { exact: true })).toBeVisible();
  expect(changes).toEqual([]);
});

async function dashboard(page, jobs, options = {}) {
  await page.clock.setFixedTime(new Date(now));
  const changes = [];
  const data = {
    jobs: jobs.map((job, index) => ({
      id: String(index + 1),
      mode: "timeline",
      provider: "fxembed",
      state: "ready",
      attempts: 0,
      maxAttempts: 12,
      pages: 0,
      updatedAt: now,
      ...job,
    })),
    targets: [],
    counts: {
      all: jobs.length,
      active: jobs.filter(
        (job) => !job.state || ["ready", "leased"].includes(job.state),
      ).length,
      paused: jobs.filter((job) =>
        ["paused", "dead_letter"].includes(job.state),
      ).length,
      done: jobs.filter((job) => job.state === "succeeded").length,
    },
    retryCount: jobs.filter((job) => job.autoRetry).length,
    page: 1,
    pages: 1,
    interval: 6,
    syncSeconds: 3600,
    pageBudget: 25,
    ...options,
  };
  await page.route("**/api/**", (route) => {
    const req = route.request();
    const path = new URL(req.url()).pathname;
    if (req.method() === "POST") {
      changes.push(path);
      if (path === "/api/jobs/force-run") {
        return route.fulfill({ status: 202, json: { queued: 1, waiting: 1, skipped: 0 } });
      }
      return route.fulfill({ json: {} });
    }
    if (path === "/api/crawl") return route.fulfill({ json: data });
    return route.fulfill({
      json: {
        accounts: [],
        posts: 0,
        jobs: [],
        targets: [],
        verifiedMedia: 0,
        discoveredMedia: 0,
      },
    });
  });
  await page.goto("/crawl");
  const main = page.getByRole("main");
  const row = (handle) =>
    main.getByRole("listitem").filter({ hasText: "@" + handle });
  return { main, row, changes };
}

test("满一批的健康进度直接标为自动续抓，真实冷却仍优先显示", async ({ page }) => {
  await page.setViewportSize({ width: 320, height: 780 });
  const { row } = await dashboard(page, [
    { target: "moving", hasProgress: true, pages: 25, error: "page_budget", queueStage: "scheduled", runAfter: soon },
    { target: "due", hasProgress: true, pages: 50, error: "page_budget", queueStage: "continue" },
    { target: "cold", hasProgress: true, pages: 25, error: "page_budget", queueStage: "cooling", routeCoolingUntil: later },
  ]);
  await expect(row("moving")).toContainText("自动续抓");
  await expect(row("moving")).not.toContainText(/上限|等待调度|自动重试/);
  await expect(row("due")).toContainText("断点已保存");
  await expect(row("cold")).toContainText("接口冷却");
  await expect(row("cold")).not.toContainText("有空位");
});

test("只把正在执行的任务标为抓取中，区分排队和自动重试", async ({ page }) => {
  await page.setViewportSize({ width: 320, height: 780 });
  const { row } = await dashboard(page, [
    { target: "tomorrow", runAfter: "2026-01-16T02:30:00Z" },
    {
      target: "retrying",
      autoRetry: true,
      attempts: 4,
      pages: 9,
      error: "http_500",
      runAfter: soon,
    },
    {
      target: "working",
      state: "leased",
      attempts: 5,
      pages: 9,
      error: "http_500",
    },
    { target: "restarted", error: "http_500", runAfter: now },
    { target: "bad", error: "PreviousException", state: "paused" },
  ]);
  await expect(row("tomorrow")).toContainText("排队中");
  await expect(row("tomorrow").locator("time")).toHaveText(/1月16日.*10:30:00/);
  const retry = row("retrying");
  await expect(retry).toContainText("已读 9 页");
  await expect(retry).toContainText("自动重试");
  await expect(retry.locator("time")).toHaveText("19:33:14");
  await expect(retry).toContainText("第 5 次尝试");
  await expect(retry).not.toContainText("限流");
  await expect(retry.getByRole("button", { name: "立即重试" })).toBeVisible();
  await expect(row("working")).toContainText("抓取中");
  await expect(row("restarted")).toContainText("排队中");
  for (const name of ["working", "restarted", "bad"]) {
    const item = row(name);
    expect(await item.innerText()).not.toMatch(
      /HTTP 500|PreviousException|自动重试/,
    );
    const details = item.getByText("任务详情", { exact: true });
    await details.focus();
    await page.keyboard.press("Enter");
    await expect(
      item.getByText(name === "bad" ? /PreviousException/ : /http_500/),
    ).toBeVisible();
    await page.keyboard.press("Enter");
  }
  expect(
    await page.evaluate(() => document.documentElement.scrollWidth),
  ).toBeLessThanOrEqual(320);
});

test("接口故障、来源限流与任务自身的等待时间分别说明", async ({
  page,
  baseURL,
}) => {
  await page
    .context()
    .addCookies([{ url: baseURL, name: "archive_theme", value: "dark" }]);
  const { row } = await dashboard(page, [
    {
      target: "timeline",
      routeCoolingUntil: soon,
      runAfter: later,
      error: "http_500",
      attempts: 2,
      autoRetry: true,
    },
    {
      target: "limited",
      provider: "twitterapi",
      runAfter: soon,
      error: "http_429",
      attempts: 2,
      autoRetry: true,
    },
    {
      target: "normal",
      runAfter: soon,
      error: "http_500",
      attempts: 2,
      autoRetry: true,
    },
  ]);
  const delayed = row("timeline");
  await expect(page.locator("html")).toHaveAttribute("data-theme", "dark");
  await expect(delayed).toContainText("接口冷却中");
  await expect(delayed).toContainText("恢复后自动继续");
  await expect(delayed.locator("time:visible")).toHaveText("19:45:27");
  await delayed.getByText("任务详情").click();
  await expect(delayed).toContainText("19:33:14");
  await expect(delayed).toContainText("等待不消耗");
  await expect(delayed).toContainText("本页已尝试 2 / 12 次");
  await expect(row("limited")).toContainText("来源限流");
  await expect(row("limited")).not.toContainText("全局");
  await expect(row("normal")).toContainText("自动重试");
  await expect(row("normal")).not.toContainText(/接口冷却|来源限流/);
});

test("全局限流不覆盖手动暂停、用尽次数或等待续抓的任务", async ({ page }) => {
  await page.setViewportSize({ width: 360, height: 820 });
  const { row, changes, main } = await dashboard(
    page,
    [
      { target: "shared", pages: 2, runAfter: soon },
      {
        target: "manual",
        state: "paused",
        error: "manual_pause",
        runAfter: later,
      },
      {
        target: "stopped",
        state: "dead_letter",
        attempts: 12,
        pages: 7,
        error: "http_500",
      },
      { target: "more", state: "paused", error: "page_budget", pages: 25 },
      {
        target: "replayed",
        state: "paused",
        attempts: 4,
        pages: 25,
        error: "http_500",
        checkpointExhausted: true,
        progress: "page_budget",
      },
      {
        target: "saved",
        state: "succeeded",
        pages: 2,
        progress: "endpoint_exhausted",
      },
    ],
    {
      providerCoolingUntil: later,
      targets: [
        { handle: "shared", source: "fxembed", state: "syncing" },
        { handle: "manual", source: "fxembed", state: "disabled" },
      ],
    },
  );
  await expect(row("shared")).toContainText("全局限流");
  await expect(row("shared").locator("time:visible")).toHaveAttribute(
    "datetime",
    later,
  );
  await expect(row("manual")).toContainText("手动暂停");
  await expect(row("manual")).toContainText("不会自动恢复");
  await expect(row("stopped")).toContainText("本轮自动重试已结束");
  await expect(row("replayed")).toContainText("其他来源只读到已有内容");
  await expect(row("replayed")).toContainText("保留断点，可手动继续");
  await expect(row("saved")).toContainText("已完成");
  await expect(row("saved").getByRole("button", { name: "暂停" })).toHaveCount(
    0,
  );
  for (const [handle, action, expected] of [
    ["manual", "恢复", "/api/jobs/2/retry"],
    ["stopped", "立即重试", "/api/jobs/force-run"],
    ["more", "立即重试", "/api/jobs/force-run"],
  ]) {
    await expect(row(handle).locator("time:visible")).toHaveCount(0);
    await row(handle).getByRole("button", { name: action }).click();
    await expect.poll(() => changes.at(-1)).toEqual(expected);
    await expect(
      main.getByText(handle === "manual" ? "任务已重新排队，限流解除后自动继续。" : /其中 1 项/),
    ).toBeVisible();
  }
  await main.getByRole("button", { name: "账号", exact: true }).click();
  await expect(row("shared")).toContainText("全局限流");
  await expect(row("manual")).not.toContainText("全局限流");
  await expect(
    row("manual").getByRole("button", { name: "恢复同步" }),
  ).toBeVisible();
});

test("同步任务已安排时提醒查看队列，不把排队中的账号误报为抓取中", async ({
  page,
}) => {
  const { main, row } = await dashboard(page, [], {
    targets: [{ handle: "scheduled", source: "fxembed", state: "syncing" }],
  });
  await main.getByRole("button", { name: "账号", exact: true }).click();
  await expect(row("scheduled")).toContainText("已安排同步");
  await expect(row("scheduled")).toContainText("在抓取队列查看进度");
  await expect(row("scheduled")).not.toContainText("抓取中");
});

test("来源状态不确定与来源报告停用均保留初次查询的原帖验证", async ({
  page,
}) => {
  await page.setViewportSize({ width: 320, height: 740 });
  const { row, changes } = await dashboard(page, [
    {
      target: "unknown",
      state: "paused",
      error: "profile_unconfirmed",
      attempts: 1,
    },
    {
      target: "reported",
      state: "paused",
      error: "profile_suspended",
      attempts: 1,
    },
  ]);
  const item = row("unknown");
  await expect(item).toContainText("公开来源暂时无法确认账号状态");
  await expect(item).toContainText("不代表账号已停用");
  await expect(item).not.toContainText(/来源报告账号停用|封禁|需登录/);
  await item.getByText("用公开帖子确认作者").click();
  await expect(
    item.getByRole("textbox", { name: "@unknown 的公开帖子链接" }),
  ).toBeVisible();
  const reported = row("reported");
  await expect(reported).toContainText("来源报告账号停用");
  await expect(reported).toContainText("本站未独立核实，已保留现有归档");
  await expect(reported).not.toContainText(/来源已将|已封禁|需登录/);
  await reported.getByText("用公开帖子确认作者").click();
  await expect(
    reported.getByRole("textbox", { name: "@reported 的公开帖子链接" }),
  ).toBeVisible();
  await reported.getByRole("button", { name: "重新查询" }).click();
  await expect.poll(() => changes.at(-1)).toBe("/api/jobs/2/retry");
  expect(
    await page.evaluate(() => document.documentElement.scrollWidth),
  ).toBeLessThanOrEqual(320);
});

test("单帖收到作者停用报告时仍能查原帖，不展示账号验证表单", async ({
  page,
}) => {
  const { main } = await dashboard(page, [
    {
      mode: "status",
      target: "8342",
      saved: true,
      state: "paused",
      error: "post_suspended",
      attempts: 1,
    },
  ]);
  const item = main.getByRole("listitem").filter({ hasText: "帖子 8342" });
  await expect(item).toContainText("来源报告原作者账号停用");
  await expect(item).toContainText("本站未独立核实，已保留现有归档");
  await expect(item.getByRole("link")).toHaveAttribute("href", "/posts/8342");
  await expect(item.getByRole("button", { name: "重新查询" })).toBeVisible();
  await expect(item.getByText("用公开帖子确认作者")).toHaveCount(0);
});

test("手机上昵称、保护标志和账号只显示一次，任务详情独占正文宽度", async ({
  page,
}) => {
  await page.setViewportSize({ width: 320, height: 820 });
  const author = {
    id: "42",
    handle: "archive_reader",
    protected: true,
    name: "书架上的长篇连载与插画合集，持续更新中",
  };
  const { row } = await dashboard(page, [
    {
      target: "1234567890123456789",
      mode: "status",
      state: "dead_letter",
      author,
      saved: true,
      attempts: 12,
      error: "http_500",
      pages: 2,
    },
  ]);
  const item = row(author.handle);
  await expect(
    item.getByText("@" + author.handle, { exact: true }),
  ).toHaveCount(1);
  await expect(item.getByRole("img", { name: "受保护账号" })).toHaveCount(1);
  await expect(item.getByRole("link",{name:/archive_reader/})).toHaveAttribute("href","/authors/42");
  await expect(item.getByRole("link",{name:/帖子 1234/})).toHaveAttribute(
    "href",
    "/posts/1234567890123456789",
  );
  await item.getByText("任务详情").click();
  const area = await item.getByText(/本页已尝试/).boundingBox();
  const action = await item
    .getByRole("button", { name: "手动重试" })
    .boundingBox();
  expect(area.y).toBeGreaterThanOrEqual(action.y + action.height);
  expect(area.width).toBeGreaterThan(200);
  expect(
    await page.evaluate(() => document.documentElement.scrollWidth),
  ).toBeLessThanOrEqual(320);
});
