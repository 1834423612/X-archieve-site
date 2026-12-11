import { expect, test } from "@playwright/test";

test("历史搜索在指定日期和明确确认后提交，展示覆盖边界", async ({ page }) => {
  const submitted = [];
  const coverage = [
    {
      scope: "saved-window",
      target: "folio",
      mode: "window",
      provider: "twitterapi",
      requestedFrom: "2025-01-01T00:00:00+00:00",
      requestedUntil: "2025-01-03T00:00:00+00:00",
      observedFrom: "2025-01-01T14:00:00+00:00",
      observedUntil: "2025-01-02T18:00:00+00:00",
      pages: 2,
      state: "page_budget",
      jobState: "paused",
      updatedAt: "2025-01-05T00:00:00Z",
    },
    {
      scope: "unavailable-profile",
      target: "unavailable",
      provider: "fxembed",
      mode: "timeline",
      pages: 0,
      state: "paused",
      jobState: "paused",
      error: "http_404",
      updatedAt: "2025-01-05T00:00:00Z",
    },
  ];
  await page.route("**/api/**", async (route) => {
    const path = new URL(route.request().url()).pathname;
    if (path === "/api/status")
      return route.fulfill({
        json: {
          paidSearchConfigured: true,
          coverage,
          posts: 0,
          accounts: 0,
          discoveredMedia: 0,
          verifiedMedia: 0,
          jobs: [],
          targets: [],
        },
      });
    if (path === "/api/backfill") {
      submitted.push(route.request().postDataJSON());
      return route.fulfill({ json: { id: "71", state: "ready" } });
    }
    return route.fulfill({
      json: {
        accounts: [],
        duplicates: [],
        exclusions: [],
        rules: [],
        posts: [],
        nextCursor: null,
      },
    });
  });
  await page.goto("/manage");
  await expect(page.getByText(/已观察帖子.*2025-01-01 14:00:00/)).toBeVisible();
  await expect(page.getByText(/成功读取 2 页.*已暂停/)).toBeVisible();
  await expect(
    page
      .getByRole("listitem")
      .filter({ hasText: "@unavailable" })
      .getByText("来源返回 HTTP 404"),
  ).toBeVisible();
  await page.getByRole("button", { name: "历史时间段" }).click();
  await page.getByLabel("X 用户名").fill("@folio");
  await page.getByLabel("开始日期（UTC）").fill("2025-01-01");
  await page.getByLabel(/结束日期/).fill("2025-01-03");
  const submit = page.getByRole("button", { name: "提交历史搜索" });
  await expect(submit).toBeDisabled();
  const consent = page.getByRole("checkbox", { name: /我同意/ });
  await consent.check();
  await page.getByLabel(/结束日期/).fill("2025-01-04");
  await expect(consent).not.toBeChecked();
  await consent.check();
  await submit.click();
  await expect(page.getByText("历史搜索任务 71 · 排队中。")).toBeVisible();
  expect(submitted).toEqual([
    {
      handle: "@folio",
      since: "2025-01-01",
      until: "2025-01-04",
      confirmPaid: true,
    },
  ]);
});
