import { expect, test } from "@playwright/test";

test("接口冷却按来源和翻页范围显示，任务保留原错误和独立执行时间", async ({
  page,
}) => {
  await page.setViewportSize({ width: 320, height: 760 });
  const until = "2099-10-18T15:10:00Z";
  const later = "2099-10-18T15:40:00Z";
  const past = "2020-01-01T01:02:00Z";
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
    { source: "mirror", route: "media", pagination: false, until: later },
    { source: "official", route: "replies", pagination: true, until },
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
    .filter({ has: page.locator("summary", { hasText: "接口冷却" }) });
  await expect(panel.locator("summary")).toContainText("2");
  await panel.locator("summary").click();
  await expect(panel).toContainText("等待不消耗重试次数");
  await expect(panel).toContainText("已存内容不变");
  await expect(panel).toContainText("其他接口继续");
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

  routeCooldowns = [];
  original.routeCoolingUntil = null;
  await main.getByRole("button", { name: "刷新抓取状态" }).click();
  await expect(panel).toHaveCount(0);
  await expect(delayed).toContainText("第 6 次尝试");
  await expect(delayed).not.toContainText("接口冷却中");
});
