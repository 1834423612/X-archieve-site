import { expect, test } from "./reader-fixture";

test("接口冷却按来源和翻页范围显示，任务保留原错误和独立执行时间", async ({
  page,
}) => {
  await page.setViewportSize({ width: 320, height: 760 });
  const until = "2099-10-18T15:10:00Z";
  const later = "2099-10-18T15:40:00Z";
  const past = "2020-01-01T01:02:00Z";
  let providerCoolingUntil = null;
  const original = {
    id: "1",
    mode: "timeline",
    provider: "fxembed",
    target: "pages",
    state: "ready",
    error: "http_500",
    pages: 21,
    attempts: 5,
    maxAttempts: 12,
    autoRetry: true,
    updatedAt: past,
    routeCoolingUntil: until,
    runAfter: later,
  };
  let routeCooldowns = [
    { source: "mirror", route: "media", pagination: false, until: later,
      level: 3, lastError: "timeout" },
    { source: "official", route: "replies", pagination: true, until,
      level: 2, lastError: "http_500" },
    { source: "official", route: "replies", pagination: false, until,
      level: 2, lastError: "http_502" },
    { source: "mirror", route: "articles", pagination: true, until,
      level: 4, lastError: "network" },
    { source: "official", route: "statuses", pagination: true, until: past },
  ];
  await page.route("**/api/**", (route) => {
    if (new URL(route.request().url()).pathname !== "/api/crawl")
      return route.fulfill({
        json: { posts: 0, accounts: [], targets: [], jobs: [] },
      });
    return route.fulfill({
      json: {
        counts: { all: 3, active: 3, paused: 0, done: 0 },
        page: 1,
        pages: 1,
        targets: [],
        interval: 6,
        syncSeconds: 3600,
        pageBudget: 25,
        dualSource: true,
        providerCoolingUntil,
        routeCooldowns,
        jobs: [
          original,
          {
            ...original,
            id: "2",
            target: "scheduled",
            error: "route_cooling",
            attempts: 0,
            autoRetry: false,
          },
          {
            ...original,
            id: "3",
            target: "running",
            routeCoolingUntil: null,
            runAfter: past,
          },
        ],
      },
    });
  });
  await page.goto("/crawl");
  const main = page.getByRole("main");
  const panel = main
    .locator("details")
    .filter({ has: page.locator("summary", { hasText: "本站暂缓" }) });
  await expect(panel.locator("summary")).toContainText("本站暂缓 4 类请求");
  await expect(panel.locator("summary")).not.toContainText(/4 个接口|全局限流/);
  await panel.locator("summary").click();
  await expect(panel).toContainText("等待不消耗重试次数");
  await expect(panel).toContainText("已存内容不变");
  await expect(panel).toContainText("其他接口继续");
  await expect(panel).toContainText("多个账号");
  await expect(panel).toContainText("本站设置");
  await expect(panel).toContainText("首页和翻页");
  await expect(panel.locator("dt")).toHaveCount(4);
  const groups = panel.locator("dl > div");
  await expect(groups.nth(0)).toContainText("HTTP 500");
  await expect(groups.nth(1)).toContainText("官方 · 帖子和回复 · 首页");
  await expect(groups.nth(1)).toContainText("HTTP 502");
  await expect(groups.nth(2)).toContainText("自建 · 文章 · 翻页");
  await expect(groups.nth(2)).toContainText("网络异常");
  await expect(groups.nth(3)).toContainText("请求超时");
  await expect(panel.locator("dt").first()).toContainText(
    "官方 · 帖子和回复 · 翻页",
  );
  await expect(panel.locator("dd time").first()).toHaveAttribute(
    "datetime",
    until,
  );
  await expect(panel.locator("dt").last()).toContainText("自建 · 媒体 · 首页");
  await expect(panel.locator("dd time").last()).toHaveAttribute(
    "datetime",
    later,
  );
  const rows = main.getByRole("listitem");
  const delayed = rows.filter({ hasText: "@pages" });
  await expect(delayed).toContainText("接口冷却中");
  await expect(delayed).not.toContainText(/等待重试|第 6 次尝试|已进入队列/);
  await expect(delayed.locator("time:visible")).toHaveAttribute(
    "datetime",
    later,
  );
  await delayed.getByText("任务详情").click();
  await expect(delayed).toContainText("本页已尝试 5 / 12 次");
  await expect(delayed).toContainText("http_500");
  await expect(delayed.getByRole("button", { name: "暂停" })).toBeVisible();
  const deferred = rows.filter({ hasText: "@scheduled" });
  await expect(deferred).toContainText("接口冷却中");
  await expect(deferred).not.toContainText(/route_cooling|HTTP 500/);
  await expect(rows.filter({ hasText: "@running" })).toContainText(
    "已进入队列",
  );
  expect(
    await page.evaluate(() => document.documentElement.scrollWidth),
  ).toBeLessThanOrEqual(320);

  const refresh = main.getByRole("button", { name: "刷新抓取状态" });
  providerCoolingUntil = "2099-10-18T15:20:00Z";
  await refresh.click();
  const alert = main.getByRole("group", { name: "公开来源状态" });
  await expect(alert).toBeVisible();
  await expect(alert).toContainText("官方 · 限流");
  await expect(alert).toContainText("自建 · 部分接口等待");
  await expect(alert.locator("time")).toHaveAttribute(
    "datetime",
    providerCoolingUntil,
  );
  await expect(alert).toContainText("手动重试");
  await expect(alert).toContainText("自动探测");
  await expect(alert).toContainText("已存内容仍可阅读");
  await expect(main).not.toContainText("其他接口继续");
  await expect(panel).not.toContainText("当前未收到上游");
  // The independent mirror can probe earlier than the official provider.
  await expect(panel.locator("summary time")).toHaveAttribute("datetime", until);
  await expect(groups.first()).toContainText("自建 · 文章 · 翻页");
  await expect(groups.nth(1).locator("time")).toHaveAttribute(
    "datetime",
    providerCoolingUntil,
  );
  await expect(delayed.locator("time:visible")).toHaveAttribute(
    "datetime",
    later,
  );
  const running = rows.filter({ hasText: "@running" });
  await expect(running).not.toContainText(/已进入队列|第 6 次尝试/);
  await expect(running.locator("time:visible")).toHaveAttribute(
    "datetime",
    providerCoolingUntil,
  );
  expect(
    await page.evaluate(() => document.documentElement.scrollWidth),
  ).toBeLessThanOrEqual(320);

  providerCoolingUntil = past;
  await refresh.click();
  await expect(alert).not.toContainText("官方 · 限流");
  await expect(panel.locator("summary")).toBeVisible();
  await expect(running).toContainText("已进入队列");
  routeCooldowns = [
    { ...routeCooldowns[1], probing: true },
    { ...routeCooldowns[0], probing: false },
  ];
  await refresh.click();
  await expect(panel.locator("summary time")).toHaveAttribute("datetime", later);
  await expect(groups.first()).toContainText("探测中");
  await expect(groups.first().locator("time")).toHaveCount(0);
  routeCooldowns = [routeCooldowns[0]];
  await refresh.click();
  await expect(panel.locator("summary")).toContainText("探测中");
  await expect(panel.locator("time")).toHaveCount(0);
  routeCooldowns = [];
  original.routeCoolingUntil = null;
  await refresh.click();
  await expect(panel).toHaveCount(0);
  await expect(delayed).toContainText("第 6 次尝试");
  await expect(delayed).not.toContainText("接口冷却中");
});

test("小号池按接口展示等待，不能把评论等待误报为全池或官方连续失败", async ({ page }) => {
  await page.setViewportSize({ width: 320, height: 760 });
  const at = (seconds) => new Date(Date.now()+seconds*1000).toISOString();
  const until = at(320);
  const rows = [
    { source: "pool", route: "conversation", until, pacing:false },
    { source: "pool", route: "media", until:at(35), pacing:true },
    { source: "pool", route: "statuses", until:at(-413), pacing:false },
    { source: "official", route: "articles", until:at(500), pagination:true },
  ];
  await page.route("**/api/**", (route) =>route.fulfill({
    json:new URL(route.request().url()).pathname === "/api/crawl" ? {
      counts:{all:0, active:0, paused:0, done:0}, page:1,pages:1, targets:[], jobs:[],
      interval:6,syncSeconds:3600, pageBudget:25,poolEnabled:true,routeCooldowns:rows,currentWork:{},
      providerCoolingUntil:at(610),
    } : { posts:0,accounts:[],targets:[],jobs:[] },
  }));
  await page.goto("/crawl");
  const panel = page.getByRole("group",{name:"公开来源状态"});
  await expect(panel).toContainText("小号池 · 部分等待");
  await expect(panel).toContainText("评论额度已用完");
  await expect(panel).toContainText("媒体按剩余额度调速");
  await expect(panel).not.toContainText(/小号池 · 冷却|帖子额度已用完/);
  await expect(panel.locator('time[datetime="'+until+'"]')).toHaveCount(1);
  await expect(page.getByText("本站暂缓 1 类请求")).toBeVisible();
  expect(await page.evaluate(() => document.documentElement.scrollWidth)).toBe(320);
});
