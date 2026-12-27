import { expect, test } from "@playwright/test";

test("自动重试可单独筛选，保留上游提示、时间和暂停操作", async ({ page }) => {
  await page.setViewportSize({ width: 320, height: 760 });
  const job = {
    id: "84",
    target: "notebook",
    mode: "timeline",
    state: "ready",
    provider: "fxembed",
    pages: 17,
    attempts: 5,
    maxAttempts: 12,
    autoRetry: true,
    error: "http_500",
    updatedAt: "2026-01-10T16:00:00Z",
    runAfter: "2099-01-10T16:16:00Z",
  };
  const blocked = {
    ...job,
    id: "85",
    target: "folio",
    state: "paused",
    autoRetry: false,
    error: "profile_suspended",
  };
  const calls = [];
  await page.route("**/api/**", async (route) => {
    const req = route.request();
    const url = new URL(req.url());
    if (url.pathname === "/api/jobs/84/pause" && req.method() === "POST") {
      calls.push("pause");
      Object.assign(job, {
        state: "paused",
        error: "manual_pause",
        autoRetry: false,
      });
      return route.fulfill({ json: {} });
    }
    if (url.pathname === "/api/crawl") {
      const filter = url.searchParams.get("filter");
      calls.push(filter);
      const retryCount = Number(job.autoRetry);
      return route.fulfill({
        json: {
          counts: {
            all: 2,
            active: retryCount,
            paused: 2 - retryCount,
            done: 0,
          },
          retryCount,
          jobs: filter === "retry" ? (retryCount ? [job] : []) : [blocked, job],
          targets: [],
          page: 1,
          pages: 1,
          interval: 6,
          syncSeconds: 3600,
          pageBudget: 25,
        },
      });
    }
    return route.fulfill({
      json: { posts: 0, accounts: [], targets: [], jobs: [] },
    });
  });
  await page.goto("/crawl");
  const main = page.getByRole("main");
  await expect(main.getByText(/来源报告账号停用/)).toBeVisible();
  await expect(main.getByText("用公开帖子确认作者")).toHaveCount(0);
  const trigger = main.getByRole("button", { name: /自动重试 1 项/ });
  await trigger.click({ timeout: 3000 });
  await expect(trigger).toHaveAttribute("aria-pressed", "true");
  await expect(main.getByText("@folio")).toHaveCount(0);
  const row = main.getByRole("listitem").filter({ hasText: "@notebook" });
  await expect(row).toContainText("等待重试");
  await expect(row).toContainText("HTTP 500");
  await expect(row).toContainText("第 6 次尝试");
  await expect(row.locator("time")).toHaveAttribute("datetime", job.runAfter);
  await expect(row).toContainText("已读 17 页");
  expect(
    await page.evaluate(() => document.documentElement.scrollWidth),
  ).toBeLessThanOrEqual(320);
  await row.getByRole("button", { name: "暂停" }).click();
  await expect(main.getByText("没有等待自动重试的任务")).toBeVisible();
  expect(calls).toContain("retry");
  expect(calls).toContain("pause");
  await main.getByRole("button", { name: "全部", exact: true }).click();
  await expect(row.getByRole("button", { name: "恢复" })).toBeVisible();
});
