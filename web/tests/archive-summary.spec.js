import { expect, test } from "@playwright/test";

const counts = {
  posts: 21030,
  accounts: 141,
  discoveredMedia: 1200,
  verifiedMedia: 1140,
};
const storage = {
  files: 1004,
  bytes: 1610612736,
  images: 900,
  videos: 104,
  references: 1201,
  sharedFiles: 20,
  savedBytes: 134217728,
  replicas: 1005,
  replicaBytes: 1879048192,
  r2Bytes: 1610612736,
  localBytes: 268435456,
  r2Cost: {
    storedBytes: 2147483648,
    reclaimableBytes: 536870912,
    reclaimableFiles: 3,
    billableGB: 3,
    rateUSD: 0.015,
    monthlyUSD: 0.045,
    currency: "USD",
    storageClass: "Standard",
  },
};

async function setup(page, role = "admin", status = counts, posts = []) {
  const state = { status, storage, calls: [] };
  await page.route("**/api/**", (route) => {
    const path = new URL(route.request().url()).pathname.slice(5);
    state.calls.push(path);
    if (path === "auth/session")
      return route.fulfill({
        json: { user: { id: 1, username: "test", role } },
      });
    if (path === "status" || path === "storage")
      return state[path]
        ? route.fulfill({ json: state[path] })
        : route.fulfill({
            status: 503,
            json: { error: "private server message" },
          });
    if (path.startsWith("accounts"))
      return route.fulfill({ json: { accounts: [] } });
    if (path.startsWith("feed"))
      return route.fulfill({ json: { posts, nextCursor: null, total: posts.length } });
    return route.fulfill({ status: 404, json: {} });
  });
  await page.goto("/");
  if (page.viewportSize().width < 680)
    await page.getByRole("button", { name: "打开导航" }).click();
  else
    await page
      .getByRole("navigation", { name: "主导航" })
      .getByRole("button", { name: "更多", exact: true })
      .click();
  return state;
}

const entry = (page) =>
  page.getByRole("button", { name: "归档统计", exact: true });
const dialog = (page) =>
  page.getByRole("dialog", { name: "归档统计", exact: true });

for (const [width, height] of [
  [1440, 960],
  [320, 650],
  [830, 370],
]) {
  test(
    "归档统计按需读取校验、去重和计费占用，" + width + " × " + height,
    async ({ page }) => {
      await page.setViewportSize({ width, height });
      const state = await setup(page);
      expect(state.calls).not.toContain("storage");
      await entry(page).click();
      const panel = dialog(page);
      await expect(panel).toContainText("21,030");
      await expect(
        panel.getByRole("progressbar", { name: "媒体校验进度" }),
      ).toHaveAttribute("aria-valuenow", "1140");
      for (const text of [
        "95%",
        "1,140",
        "1,200",
        "1.5 GiB",
        "128 MiB",
        "1,004",
        "256 MiB",
        "US$0.045/月",
        "512 MiB",
      ])
        await expect(panel).toContainText(text);
      const close = panel.getByRole("button", { name: "关闭归档统计" });
      await panel.evaluate((el) => (el.scrollTop = el.scrollHeight));
      await expect(close).toBeInViewport();
      expect(
        await panel.evaluate((el) => el.scrollWidth <= el.clientWidth),
      ).toBe(true);
      expect(state.calls.filter((p) => p === "storage")).toHaveLength(1);
      await close.click();
      await expect(panel).toHaveCount(0);
    },
  );
}

test("统计缺失时不伪造百分比和成本，存储失败后只重试容量", async ({ page }) => {
  const state = await setup(page, "admin", { posts: 0, accounts: 1 });
  state.storage = null;
  await entry(page).click();
  const panel = dialog(page);
  await expect(panel).toContainText("存储统计暂时不可用");
  await expect(panel).not.toContainText("private server message");
  await expect(panel.getByRole("progressbar")).toHaveCount(0);
  await expect(panel).not.toContainText("undefined");
  await expect(panel).not.toContainText("NaN");
  const n = state.calls.filter((p) => p === "status").length;
  state.storage = {
    ...storage,
    r2Cost: { ...storage.r2Cost, monthlyUSD: null },
  };
  await panel.getByRole("button", { name: "刷新存储统计" }).click();
  await expect(panel).toContainText("1.5 GiB");
  await expect(panel).not.toContainText("US$");
  expect(state.calls.filter((p) => p === "status")).toHaveLength(n);
});

test("数量请求失败仍展示容量，重新获取空库不展示虚假进度", async ({ page }) => {
  const state = await setup(page, "admin", null);
  await entry(page).click();
  const panel = dialog(page);
  await expect(panel).toContainText("1.5 GiB");
  await expect(panel).not.toContainText("private server message");
  state.status = {
    posts: 0,
    accounts: 0,
    discoveredMedia: 0,
    verifiedMedia: 0,
  };
  await panel.getByRole("button", { name: "重试", exact: true }).click();
  await expect(panel).toContainText("暂无媒体");
  await expect(panel.getByRole("progressbar")).toHaveCount(0);
});

test("统计保持打开时自动更新，不重复读取初始容量", async ({ page }) => {
  await page.clock.install();
  const state = await setup(page);
  await entry(page).click();
  await expect(dialog(page)).toContainText("21,030");
  await expect(dialog(page)).toContainText("1.5 GiB");
  expect(state.calls.filter((p) => p === "storage")).toHaveLength(1);
  state.status = { ...counts, posts: 21031 };
  await page.clock.fastForward(10_100);
  await expect(dialog(page)).toContainText("21,031");
});

test("普通账号不展示统计入口，也不查询全站容量", async ({ page }) => {
  const state = await setup(page, "user");
  await expect(entry(page)).toHaveCount(0);
  expect(state.calls).not.toContain("storage");
  expect(state.calls).not.toContain("status");
});

test("归档统计将失败部分从等待中分出来，能定位出错帖子", async ({ page }) => {
  await page.setViewportSize({ width: 360, height: 740 });
  await setup(page, "admin", {
    ...counts,
    discoveredMedia: 100004, verifiedMedia: 100000,
    mediaProgress: {
      failed: 2, queued: 0, downloading: 1, retrying: 1,
      issues: [
        { id: "17", kind: "video", role: "attachment", reason: "too_large", postId: "712", status: "too_large" },
        { id: "16", kind: "image", role: "avatar", reason: "upstream_404", userId: "8", status: "paused" },
        { id: "15", kind: "video", role: "attachment", reason: "worker_limit", postId: "710", status: "retrying" },
      ],
    },
  });
  await entry(page).click();
  const panel = dialog(page);
  await expect(panel.getByText("失败 2", { exact: true })).toBeVisible();
  await expect(panel).toContainText("下载中 1");
  await expect(panel).toContainText("等待重试 1");
  await expect(panel).not.toContainText("100%");
  const bar = panel.getByRole("progressbar");
  await expect(bar).toHaveAttribute("aria-valuenow", "100000");
  expect((await bar.locator('[data-segment="failed"]').boundingBox()).width).toBeGreaterThanOrEqual(3);
  await panel.getByRole("button", { name: /查看原因/ }).click();
  await expect(panel).toContainText("超过抓取大小上限");
  await expect(panel).toContainText("X 媒体源返回 404");
  await expect(panel).toContainText("Worker 资源超限");
  await expect(panel.locator('a[href="/authors/8"]')).toBeVisible();
  expect(await panel.evaluate((el) => el.scrollWidth <= el.clientWidth)).toBe(true);
  await panel.locator('a[href="/posts/712"]').click();
  await expect(page).toHaveURL(/\/posts\/712$/);
  await expect(panel).toHaveCount(0);
});

test("区分同帖多个附件，续页后只重试对应失败项一次", async ({ page }) => {
  await page.setViewportSize({ width: 360, height: 740 });
  const item = { kind: "image", role: "attachment", postId: "2130069683518362607",
    reason: "upstream_403", status: "paused", attempts: 1 };
  await setup(page, "admin", { ...counts, discoveredMedia: 2, verifiedMedia: 0, mediaProgress: {
    failed: 2, issues: [{ ...item, id: "16", slotIndex: 1, retryId: "46" }], next: "16",
  } });
  const calls = [];
  await page.route("**/api/media-issues?before=16", (r) => r.fulfill({ json: { next: null,
    issues: [{ ...item, id: "15", slotIndex: 0, retryId: "45" }] } }));
  await page.route("**/api/jobs/*/retry", (r) => {
    calls.push(r.request().method() + " " + new URL(r.request().url()).pathname);
    return r.fulfill({ json: {} });
  });
  await entry(page).click();
  const panel = dialog(page);
  await panel.getByRole("button", { name: /查看原因/ }).click();
  await panel.getByRole("button", { name: "显示更多" }).click();
  await expect(panel.getByRole("link", { name: /图片 1 · 帖子/ })).toBeVisible();
  await expect(panel.getByRole("link", { name: /图片 2 · 帖子/ })).toBeVisible();
  expect(await panel.evaluate((el) => el.scrollWidth <= el.clientWidth)).toBe(true);
  const retry = panel.getByRole("button", { name: /重试图片 2/ });
  await retry.dblclick();
  await expect(retry).toBeDisabled();
  expect(calls).toEqual(["POST /api/jobs/46/retry"]);
  await expect(panel.getByRole("link", { name: /图片 1 · 帖子/ })).toBeVisible();
});

test("只唤醒手动重试的附件，原帖原位恢复且校验后停止读状态", async ({ page }) => {
  await page.setViewportSize({ width: 390, height: 820 });
  await page.clock.install();
  const calls = [];
  const post = {
    id: "123", author: { id: "1", handle: "reader", name: "读者" }, kind: "original",
    text: "演示", createdAt: "2024-04-01T13:05:00Z",
    media: ["15", "16"].map(id => ({ id, kind: "photo", status: "paused", issue: "upstream_403" })),
  };
  const item = { id: "15", role: "attachment", postId: post.id, slotIndex: 0, retryId: "45",
    reason: "upstream_403", status: "paused", attempts: 1 };
  await setup(page, "admin", { ...counts, discoveredMedia: 2, verifiedMedia: 0, mediaProgress: {
    failed: 2, issues: [item], next: null,
  } }, [post]);
  await page.route("**/api/jobs/45/retry", (route) => route.fulfill({ json: { queued: "45" } }));
  await page.route("**/api/media-status?*", (route) => {
    calls.push(new URL(route.request().url()).searchParams.get("ids"));
    return route.fulfill({ json: { media: [{ id: "15", status: "ready", url: "/api/media/15" }] } });
  });
  await page.route("**/api/media/15*", (r) => r.fulfill({
    contentType: "image/svg+xml", body: '<svg xmlns="http://www.w3.org/2000/svg" width="16" height="16"/>',
  }));
  await page.clock.fastForward(30000);
  expect(calls).toEqual([]);
  await entry(page).click();
  const panel = dialog(page);
  await panel.getByRole("button", { name: /查看原因/ }).click();
  await panel.getByRole("button", { name: /重试图片 1/ }).click();
  await expect(panel.getByText("已重新排队")).toBeVisible();
  await page.clock.fastForward(3500);
  await expect(page.locator('article img[src^="/api/media/15"]')).toHaveCount(1, { timeout: 2500 });
  await page.clock.fastForward(60000);
  expect(calls).toEqual(["15"]);
});
