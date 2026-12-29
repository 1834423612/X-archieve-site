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

async function setup(page, role = "admin", status = counts) {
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
      return route.fulfill({ json: { posts: [], nextCursor: null, total: 0 } });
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
