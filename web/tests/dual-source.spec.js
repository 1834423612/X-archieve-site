import { expect, test } from "./reader-fixture";

async function openCrawl(page, dualSource, snapshots, limits = {}) {
  const jobs = snapshots.map((mirror, i) => ({
    id: String(i + 1),
    target: mirror?.state === "handoff" ? "83090" : "author" + i,
    mode: mirror?.state === "handoff" ? "status" : "timeline",
    provider: "fxembed",
    state: "ready",
    pages: 2,
    attempts: 1,
    maxAttempts: 5,
    updatedAt: "2026-01-10T16:00:00Z",
    mirror,
  }));
  await page.route("**/api/**", (route) => {
    if (new URL(route.request().url()).pathname === "/api/crawl")
      return route.fulfill({
        json: {
          jobs,
          targets: [],
          counts: { all: jobs.length, active: jobs.length, paused: 0, done: 0 },
          page: 1,
          pages: 1,
          interval: 9,
          syncSeconds: 3600,
          pageBudget: 25,
          dualSource,
          ...limits,
        },
      });
    return route.fulfill({
      json: { posts: 0, accounts: [], targets: [], jobs: [] },
    });
  });
  await page.goto("/crawl");
  return page.getByRole("main");
}

for (const width of [320, 1400]) {
  test("并行来源计数只包括启用的公开节点 " + width, async ({ page }) => {
    await page.setViewportSize({ width, height: 854 });
    const limits = {
      officialEnabled: false,
      sourceWorkers: 7,
      officialInterval: 0.25,
      providerCoolingUntil: "2099-01-01T00:00:00Z",
      poolEnabled: true,
      poolWorkers: 3,
      peerSources: {
        node_123456abcdef: { until: null },
        node_abcdef123456: { until: "2099-01-01T00:00:00Z" },
        "https://untrusted.invalid": { until: null },
      },
    };
    const main = await openCrawl(page, false, [null], limits);
    const pane = main.getByRole("region", { name: "添加抓取任务" }).locator("details");
    await expect(pane.locator("summary")).toContainText("三源并行");
    await pane.locator("summary").click();
    await expect(pane).toContainText("2 个扩展节点");
    await expect(pane).toContainText("直连合计并发上限 7 路");
    await expect(pane).not.toContainText(/官方并发|官方最短间隔|api\.fxtwitter|官方和小号池|untrusted/);
    await expect(main.getByRole("group", { name: "公开来源状态" })).toContainText("官方 · 未启用");
    expect(await page.evaluate(() => document.documentElement.scrollWidth)).toBeLessThanOrEqual(width);
    Object.assign(limits, { officialEnabled: true, dualSource: true });
    await main.getByRole("button", { name: "刷新抓取状态" }).click();
    await expect(pane.locator("summary")).toContainText("5 源并行");
    await expect(pane).toContainText("官方最短间隔 0.25 秒");
    await expect(pane).not.toContainText("官方并发上限 7 路");
    Object.assign(limits, { officialEnabled: false, dualSource: false, peerSources: {} });
    await main.getByRole("button", { name: "刷新抓取状态" }).click();
    await expect(pane.locator("summary")).not.toContainText("并行");
    await expect(pane).not.toContainText(/直连合计|官方并发|官方和小号池|双方空闲/);
    await expect(pane).toContainText("小号池并发上限 3 路");
    Object.assign(limits, { poolEnabled: false });
    await main.getByRole("button", { name: "刷新抓取状态" }).click();
    await expect(pane).toContainText("未启用公开抓取源");
    await expect(pane).not.toContainText(/并发上限|等待恢复|最短间隔/);
  });
}

test("任务详情跟随实际接手节点，忽略已关闭来源的冷却", async ({ page }) => {
  const until = "2099-01-01T00:00:00Z";
  const key = "node_cba3210f1234";
  const main = await openCrawl(page, false, [], {
    officialEnabled: false, poolEnabled: false, providerCoolingUntil: until,
    peerSources: { [key]: { until: null } },
    routeCooldowns: [
      { source: "official", route: "statuses", until },
      { source: key, route: "replies", until },
      { source: "__proto__", route: "status", until },
    ],
    jobs: [{
      id: "101", target: "a", provider: "fxembed", mode: "timeline",
      state: "ready", pages: 1, requestSource: key, routeCoolingUntil: until,
      mirror: { state: "unavailable" },
    }],
  });
  await expect(main).toContainText("本站暂缓 1 类请求");
  const row = main.getByRole("listitem").filter({ hasText: "任务 #101" });
  await row.locator("summary").filter({ hasText: "任务详情" }).click();
  await expect(row).toContainText("节点 CBA321 接手");
  await expect(row).toContainText("节点 CBA321 接口连续出错");
  await expect(row).not.toContainText(/官方|__proto__/);
});

test("双源显示每个来源的间隔与补抓结果，任务进度保持独立", async ({ page }) => {
  await page.setViewportSize({ width: 320, height: 760 });
  const main = await openCrawl(page, true, [
    { state: "profile", added: 0 },
    { state: "supplement", added: 3 },
    { state: "supplement", added: 0 },
    { state: "handoff", added: 1 },
    { state: "unavailable", added: 0 },
    { state: "limited", added: 0 },
    null,
  ]);
  await main
    .locator("summary")
    .filter({ hasText: "双源" })
    .click({ timeout: 4000 });
  await expect(main.getByText(/各自间隔 9 秒/)).toBeVisible();
  await expect(main.getByText(/分别限流/)).toBeVisible();
  const rows = main.getByRole("listitem");
  await expect(rows.nth(0)).toContainText("已读取账号资料");
  await expect(rows.nth(1)).toContainText("新增 3 条主帖");
  await expect(rows.nth(2)).toContainText("没有新增主帖");
  await expect(rows.nth(3)).toContainText("已接手单帖");
  await expect(rows.nth(4)).toContainText("交由官方来源处理");
  await expect(rows.nth(5)).toContainText("上次请求受限");
  await expect(rows.nth(6)).not.toContainText("自建");
  await expect(rows.nth(1)).toContainText("排队中");
  await expect(rows.nth(1)).toContainText("已读 2 页");
  await expect(rows.nth(1).getByRole("button", { name: "暂停" })).toBeVisible();
  expect(
    await page.evaluate(() => document.documentElement.scrollWidth),
  ).toBeLessThanOrEqual(320);
});

test("单独列出官方和自建节流，提示剩余额度生效", async ({ page }) => {
  const main = await openCrawl(page, true, [null], {
    sourceWorkers: 4,
    officialInterval: 0.5,
    mirrorInterval: 6,
  });
  await main.locator("summary").filter({ hasText: "双源" }).click();
  await expect(main.getByText(/官方并发上限 4 路/)).toBeVisible();
  await expect(main.getByText(/官方最短间隔 0.5 秒/)).toBeVisible();
  await expect(main.getByText(/自建最短间隔 6 秒/)).toBeVisible();
  await expect(main.getByText(/剩余额度/)).toBeVisible();
});

test("两边分别显示进行中的任务，限流只影响对应来源", async ({ page }) => {
  await page.setViewportSize({ width: 320, height: 760 });
  const first = "2099-01-01T01:30:00Z";
  const second = "2099-01-01T02:00:00Z";
  const settings = {
    activity: { running: 2, queued: 2, retrying: 0 },
    runningSources: { official: 1, mirror: 1 },
    jobs: ["official", "mirror", "official", "mirror"].map((requestSource, index) => ({
      id: String(index + 1), mode: "status", provider: "fxembed", requestSource,
      target: String(100 + index), state: index < 2 ? "leased" : "ready",
      attempts: 1, pages: 2, updatedAt: "2026-01-10T16:00:00Z",
    })),
  };
  const main = await openCrawl(page, true, [], settings);
  const sources = main.getByRole("group", { name: "公开来源状态" });
  await expect(sources).toContainText("官方 · 抓取中 1");
  await expect(sources).toContainText("自建 · 抓取中 1");
  const rows = main.getByRole("listitem");
  const refresh = main.getByRole("button", { name: "刷新抓取状态" });
  settings.providerCoolingUntil = first;
  await refresh.click();
  await expect(sources).toContainText("官方 · 限流");
  await expect(sources).toContainText("自建 · 抓取中 1");
  await expect(rows.nth(2)).toContainText("官方限流");
  await expect(rows.nth(3)).not.toContainText("限流");
  await expect(rows.nth(3)).toContainText("排队中");
  await expect(main).not.toContainText(/全局限流|等待来源恢复|共同等待/);
  settings.mirrorCoolingUntil = second;
  await refresh.click();
  await expect(rows.nth(3)).toContainText("自建限流");
  await expect(rows.nth(2).locator("time:visible")).toHaveAttribute("datetime", first);
  await expect(rows.nth(3).locator("time:visible")).toHaveAttribute("datetime", second);
  await expect(sources.locator("time")).toHaveCount(2);
  settings.providerCoolingUntil = null;
  await refresh.click();
  await expect(rows.nth(2)).toContainText("排队中");
  await expect(rows.nth(2)).not.toContainText("限流");
  await expect(rows.nth(3)).toContainText("自建限流");
  await expect(sources).toContainText("官方 · 抓取中 1");
  expect(await page.evaluate(() => document.documentElement.scrollWidth)).toBeLessThanOrEqual(320);
});

test("待补齐单列，接口记录区分空 500 和限流，窄屏保持可用", async ({
  page,
}) => {
  await page.setViewportSize({ width: 320, height: 700 });
  const main = await openCrawl(page, true, [], {
    counts: { all: 1, active: 0, done: 0, partial: 1, paused: 0 },
    jobs: [
      {
        id: "1",
        target: "reader",
        mode: "timeline",
        provider: "fxembed",
        state: "succeeded",
        pages: 2,
        progress: "posts_only",
        needsCoverage: true,
        nextSync: "2099-01-01T00:00:00Z",
      },
    ],
    timelineRequests: [
      {
        at: "2026-01-10T16:00:00Z",
        source: "official",
        route: "statuses",
        byId: true,
        http: 500,
        code: 500,
        count: 20,
        pagination: true,
        elapsedMs: 1180,
        results: 0,
        hasNext: false,
        limitSignal: false,
      },
      {
        at: "2026-01-10T15:59:50Z",
        source: "mirror",
        route: "statuses",
        byId: true,
        http: 500,
        code: 500,
        count: 20,
        allowPartial: true,
        elapsedMs: 1360,
        reason: "upstream_non_json",
      },
      {
        at: "2026-01-10T15:59:40Z",
        source: "mirror",
        route: "media",
        http: 200,
        code: 200,
        count: 20,
        results: 12,
        allowPartial: true,
        elapsedMs: 655,
        supplement: "statuses",
        reason: "upstream_http",
        upstreamMethod: "UserMedia",
        upstreamStatus: 404,
        results: 0,
        hasNext: false,
        limitSignal: false,
      },
    ],
  });
  const partial = main.getByRole("button", { name: "待补齐", exact: true });
  await partial.click({ timeout: 3500 });
  await expect(partial).toHaveAttribute("aria-pressed", "true");
  await expect(main.getByRole("listitem").first()).toContainText(
    "下次自动补查",
  );
  await main.getByText("请求记录", { exact: true }).click();
  await expect(main).toContainText("HTTP 500");
  await expect(main).toContainText("未收到限流提示");
  await expect(main).toContainText("0 条");
  await expect(main).toContainText("翻页");
  await expect(main).toContainText("上游返回了非 JSON 内容");
  await expect(main).toContainText("UserMedia · 上游 HTTP 404");
  await expect(main).toContainText("已从帖子列表补抓，覆盖不完整");
  await expect(main).toContainText(
    "GET /2/profile/id:…/statuses?count=20&partial=1",
  );
  expect(
    await page.evaluate(() => document.documentElement.scrollWidth),
  ).toBeLessThanOrEqual(320);
});

test("号池显示本地同步数量，区分自动、手动和容量回退", async ({ page }) => {
  await page.setViewportSize({ width: 320, height: 740 });
  const settings = {
    poolEnabled: true, poolWorkers: 30, poolRpm: 3750,
    poolCapacity: { accounts: 5, workersAuto: true, rpmAuto: true, capped: false },
  };
  const main = await openCrawl(page, false, [], settings);
  const refresh = main.getByRole("button", { name: "刷新抓取状态" });
  await main.locator("summary").filter({ hasText: "双源" }).click();
  await expect(main.getByText(/小号池已同步 5 个账号/)).toBeVisible();
  await expect(main).toContainText("并发和每分钟请求上限自动调整");
  await expect(main).toContainText("小号池并发上限 30 路");
  settings.poolCapacity = { ...settings.poolCapacity, accounts: 7, capped: true };
  settings.poolWorkers = 32;
  settings.poolRpm = 5250;
  await refresh.click();
  await expect(main).toContainText("已达本机并发上限");
  expect(await page.evaluate(() => document.documentElement.scrollWidth)).toBeLessThanOrEqual(320);
  settings.poolCapacity = { ...settings.poolCapacity, accounts: null, capped: false, workersAuto: false };
  settings.poolRpm = 200;
  await refresh.click();
  await expect(main).toContainText("容量未同步");
  await expect(main).toContainText("每分钟请求上限暂用保守值");
  await expect(main).not.toContainText("已达本机并发上限");
  settings.poolCapacity = null;
  await refresh.click();
  await expect(main).not.toContainText(/小号池已同步|容量未同步|自动调整/);
});

test("小号池只分担公开查询，独立显示运行、冷却和未启用", async ({ page }) => {
  await page.setViewportSize({ width: 320, height: 740 });
  const pool = "2099-06-12T15:10:00Z";
  const settings = {
    poolEnabled: false,
    poolArticles: true,
    sourceWorkers: 3,
    officialInterval: 0.375,
    poolWorkers: 5,
    poolRpm: 270,
    activity: { running: 0, queued: 1, retrying: 0 },
    runningSources: { official: 0, mirror: 0, pool: 0 },
    jobs: [{
      id: "91", target: "91", provider: "fxembed", mode: "status",
      state: "ready", requestSource: "official", pages: 0,
    }],
  };
  const main = await openCrawl(page, true, [], settings);
  const refresh = main.getByRole("button", { name: "刷新抓取状态" });
  const sources = main.getByRole("group", { name: "公开来源状态" });
  const activity = main.getByRole("group", { name: "公开抓取进度" });
  const row = main.getByRole("listitem");
  await expect(sources).toContainText("小号池 · 未启用");
  await expect(main).not.toContainText(/小号池并发上限|全池每分钟|补抓公开文章/);
  settings.poolEnabled = true;
  await refresh.click();
  await expect(sources).toContainText("小号池 · 就绪");
  await main.locator("summary").filter({ hasText: "三源" }).click();
  const scope = main.getByText(/帖子、媒体和评论都能翻页/);
  await expect(scope).toBeVisible();
  await expect(main.getByText(/官方和小号池共享公开任务/)).toBeVisible();
  await expect(scope).toContainText("也可补抓公开文章");
  await expect(main.getByText(/官方最短间隔 0.375 秒/)).toBeVisible();
  await expect(main.getByText(/官方并发上限 3 路/)).toBeVisible();
  await expect(main.getByText(/小号池并发上限 5 路/)).toBeVisible();
  await expect(main.getByText(/全池每分钟最多 270 次请求/)).toBeVisible();
  await expect(main).not.toContainText(/自建最短间隔|最多两路并行/);
  await expect(scope).toContainText("各自的断点");
  await expect(scope).toContainText("旧版号池");
  await expect(main).not.toContainText(/会话只读取第一页|同批任务错开/);
  settings.poolArticles = false;
  settings.activity = { running: 1, queued: 0, retrying: 0 };
  settings.runningSources.pool = 1;
  Object.assign(settings.jobs[0], { state: "leased", requestSource: "pool" });
  await refresh.click();
  await expect(sources).toContainText("官方 · 待命");
  await expect(sources).toContainText("自建 · 待命");
  await expect(sources).toContainText("小号池 · 抓取中 1");
  await expect(scope).not.toContainText("补抓公开文章");
  await expect(row).toContainText("小号池抓取中");
  settings.providerCoolingUntil = "2099-06-12T15:12:00Z";
  settings.mirrorCoolingUntil = "2099-06-12T15:14:00Z";
  await refresh.click();
  await expect(sources).toContainText("小号池 · 抓取中 1");
  await expect(row).toContainText("小号池抓取中");
  await expect(row).not.toContainText(/官方|自建|限流/);
  await expect(activity).not.toContainText("等待来源恢复");
  await expect(sources).not.toContainText(/两边都|全局限流/);
  settings.activity = { running: 0, queued: 1, retrying: 0 };
  settings.runningSources.pool = 0;
  Object.assign(settings.jobs[0], { state: "ready", requestSource: "official" });
  settings.poolCoolingUntil = pool;
  await refresh.click();
  await expect(sources).toContainText("小号池 · 冷却");
  await expect(sources.locator("time").last()).toHaveAttribute("datetime", pool);
  await expect(activity).toContainText("等待来源恢复");
  await expect(row).toContainText("官方限流");
  await expect(row).not.toContainText("小号池");
  expect(await page.evaluate(() => document.documentElement.scrollWidth)).toBeLessThanOrEqual(320);
  settings.providerCoolingUntil = null;
  settings.mirrorCoolingUntil = null;
  await refresh.click();
  await expect(sources).toContainText("官方 · 待命");
  await expect(sources).toContainText("自建 · 待命");
  await expect(row).toContainText("排队中");
  await expect(activity).not.toContainText("等待来源恢复");
});

test("未开启自建来源也能独立使用小号池", async ({ page }) => {
  const main = await openCrawl(page, false, [null], {
    poolEnabled: true,
    providerCoolingUntil: "2099-01-01T00:00:00Z",
    poolCoolingUntil: "2001-01-01T00:00:00Z",
  });
  const sources = main.getByRole("group", { name: "公开来源状态" });
  await expect(sources).toContainText("官方 · 限流");
  await expect(sources).toContainText("小号池 · 就绪");
  await main.locator("summary").filter({ hasText: "双源" }).click();
  await expect(main.getByText(/双方空闲时尽量平分新任务/)).toBeVisible();
  await expect(main.getByText(/另一方可接手/)).toBeVisible();
  await expect(main).not.toContainText("同批任务错开");
  await expect(main).not.toContainText(/最多两路并行|并发上限|全池每分钟|补抓公开文章|undefined|NaN/);
  await expect(main).not.toContainText(/全局限流|自建/);
});

test("单源批量提交也立即排队，解释翻页轮转和同步频率", async ({ page }) => {
  const main = await openCrawl(page, false, [null]);
  await main.getByText("公开来源与隐私").click();
  await expect(main.getByText(/首次添加的账号和单帖优先/)).toBeVisible();
  await expect(main.getByText(/复查任务保存当前页后让位/)).toBeVisible();
  await expect(main.getByText(/每 25 页轮转/)).toContainText("60 分钟");
  await expect(main).not.toContainText(/错开|共享公开任务|旧版号池/);
  await expect(main).not.toContainText("双源");
});

test("已完成的单次同步不显示下次时间或来源冷却，改回定时同步保留范围", async ({ page }) => {
  await page.setViewportSize({ width: 320, height: 685 });
  const later = "2099-01-01T00:00:00Z";
  const main = await openCrawl(page, false, [], {
    poolEnabled: true, providerCoolingUntil: later, poolCoolingUntil: later,
    targets: [{
      handle: "solo", source: "fxembed", state: "waiting",
      capturePolicy: { scheduled: false, reply: false },
      nextSync: later, lastSuccess: "2026-12-01T01:00:00Z",
    }],
  });
  await main.getByRole("button", { name: "账号", exact: true }).click();
  const target = main.locator('[data-reading-item="crawl-account-solo"]');
  await expect(target).toContainText("单次同步");
  await expect(target).not.toContainText(/限流|下次同步|暂停同步/);
  await expect(target.getByRole("button", { name: "立即同步" })).toBeEnabled();
  await target.getByRole("button", { name: "抓取设置 @solo" }).click();
  const dialog = page.getByRole("dialog", { name: "抓取设置 @solo" });
  await expect(dialog.getByRole("button", { name: "仅同步这一次" })).toHaveAttribute("aria-pressed", "true");
  await dialog.getByRole("button", { name: "定时同步" }).click();
  const save = page.waitForRequest("**/api/targets/solo/policy");
  await dialog.getByRole("button", { name: "保存", exact: true }).click();
  expect((await save).postDataJSON()).toEqual({ strategy: { scheduled: true, reply: false } });
});

test("只为可接手的任务显示共享来源，单源冷却保留账号同步入口", async ({ page }) => {
  await page.setViewportSize({ width: 320, height: 760 });
  const first = "2099-01-01T00:00:00Z";
  const settings = {
    poolEnabled: true,
    providerCoolingUntil: first,
    runningSources: { official: 0, mirror: 0, pool: 0 },
    activity: { running: 0, queued: 2, retrying: 0 },
    targets: [{ handle: "fresh", source: "fxembed", state: "waiting" }],
    jobs: [
      {
        id: "10", mode: "timeline", target: "fresh", provider: "fxembed",
        state: "ready", queueStage: "new", requestSource: "pool", readySources: ["pool"],
      },
      {
        id: "11", mode: "status", target: "101", provider: "fxembed",
        state: "ready", queueStage: "cooling", requestSource: "official",
        targetLimited: true, readySources: [], runAfter: first,
      },
    ],
  };
  const main = await openCrawl(page, false, [], settings);
  const fresh = main.locator('[data-job-id="10"]');
  await expect(fresh).toContainText("排队中");
  await expect(fresh).toContainText("小号池可接手");
  await expect(fresh).not.toContainText(/抓取中|限流/);
  const held = main.locator('[data-job-id="11"]');
  await expect(held).toContainText("恢复后自动继续");
  await expect(held).not.toContainText("可接手");
  await main.getByRole("button", { name: "账号", exact: true }).click();
  const target = main.locator('[data-reading-item="crawl-account-fresh"]');
  await expect(target).not.toContainText("限流");
  await expect(target.getByRole("button", { name: "立即同步" })).toBeEnabled();
  settings.poolCoolingUntil = "2099-01-01T02:00:00Z";
  await main.getByRole("button", { name: "刷新抓取状态" }).click();
  await expect(target).toContainText("全局限流");
  await expect(target.locator("time:visible")).toHaveAttribute("datetime", first);
});
