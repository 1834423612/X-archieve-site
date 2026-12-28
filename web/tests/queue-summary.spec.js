import { expect, test } from "./reader-fixture";

test("区分正在执行、初次排队和等待重试，时间是最早开始时间", async ({
  page,
}) => {
  const later = new Date(Date.now() + 2 * 60 * 1000).toISOString();
  const dashboard = {
    counts: { all: 80, active: 69, paused: 1, done: 10 },
    retryCount: 33,
    page: 1,
    pages: 3,
    jobs: [],
    targets: [],
    dualSource: true,
    pageBudget: 25,
    interval: 6,
    syncSeconds: 3600,
    activity: {
      running: 1,
      queued: 35,
      retrying: 33,
      nextRetryAt: later,
      nextQueuedAt: later,
    },
    routeCooldowns: [
      { source: "official", route: "statuses", pagination: true, until: later },
    ],
  };
  const filters = [];
  await page.route("**/api/**", async (route) => {
    const url = new URL(route.request().url());
    if (url.pathname === "/api/crawl") {
      filters.push(url.searchParams.get("filter"));
      return route.fulfill({ json: dashboard });
    }
    return route.fulfill({
      json: { posts: 0, accounts: [], jobs: [], targets: [] },
    });
  });
  await page.setViewportSize({ width: 320, height: 740 });
  await page.goto("/crawl");
  const main = page.getByRole("main");
  const activity = main.getByRole("group", { name: "公开抓取进度" });
  await expect(activity).toContainText(/1\s*抓取中/);
  await expect(activity).toContainText(/35\s*排队中/);
  await expect(activity).toContainText(/33\s*等待重试/);
  const retry = activity.getByRole("button", { name: /自动重试 33 项/ });
  await retry.click();
  await expect(retry).toHaveAttribute("aria-pressed", "true");
  await expect(activity).toContainText("无需手动重试");
  await expect(activity.locator("time")).toHaveAttribute("datetime", later);
  expect(filters).toContain("retry");
  const info = main.locator("details").filter({ hasText: "本站暂缓" });
  await info.locator("summary").click();
  await expect(info).toContainText("其他接口继续");
  await expect(info).toContainText("最早探测");
  await expect(info).toContainText("本站设置");
  await expect(info).not.toContainText(/HTTP|undefined|null|第 0 级/);
  expect(
    await page.evaluate(() => document.documentElement.scrollWidth),
  ).toBeLessThanOrEqual(320);
  dashboard.providerCoolingUntil = later;
  dashboard.activity.running = 0;
  await main.getByRole("button", { name: "刷新抓取状态" }).click();
  const sources = main.getByRole("group", { name: "公开来源状态" });
  await expect(sources).toContainText("官方 · 限流");
  await expect(sources).toContainText("自建 · 待命");
  await expect(sources).toContainText("另一来源仍可抓取");
  await expect(activity).not.toContainText("等待来源恢复");
  await expect(activity).toContainText("自动重试");
  dashboard.mirrorCoolingUntil = later;
  await main.getByRole("button", { name: "刷新抓取状态" }).click();
  await expect(sources).toContainText("自建 · 限流");
  await expect(activity).toContainText("等待来源恢复");
  await expect(sources).not.toContainText("另一来源仍可抓取");
  expect(
    await page.evaluate(() => document.documentElement.scrollWidth),
  ).toBeLessThanOrEqual(320);
});
