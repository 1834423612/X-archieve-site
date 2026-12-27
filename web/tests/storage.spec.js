import { expect, test } from "@playwright/test";

const stats = {
  files: 1200,
  bytes: 1610612736,
  references: 1431,
  sharedFiles: 55,
  savedBytes: 134217728,
  replicas: 1214,
  replicaBytes: 1879048192,
  r2Bytes: 1610612736,
  localBytes: 268435456,
  images: 968,
  videos: 232,
};

const estimate = {
  storedBytes: 2147483648,
  reclaimableBytes: 536870912,
  reclaimableFiles: 3,
  billableGB: 3,
  rateUSD: 0.015,
  monthlyUSD: 0.045,
  currency: "USD",
  storageClass: "Standard",
};

async function openStorage(page, path, getStats) {
  await page.route("**/api/**", (r) => {
    const key = new URL(r.request().url()).pathname;
    if (key === "/api/storage") {
      const json = getStats();
      return json
        ? r.fulfill({ json })
        : r.fulfill({ status: 503, json: { error: "无法读取" } });
    }
    if (key === "/api/feed")
      return r.fulfill({ json: { posts: [], total: 0, nextCursor: null } });
    if (key === "/api/accounts") return r.fulfill({ json: { accounts: [] } });
    return r.fulfill({
      json: {
        accounts: 0,
        posts: 0,
        verifiedMedia: 0,
        discoveredMedia: 0,
        jobs: [],
        targets: [],
      },
    });
  });
  await page.goto(path);
  const panel = page.getByRole("region", { name: "归档存储" });
  return {
    panel,
    summary: panel.locator("summary"),
    cost: panel.getByRole("region", { name: "R2 月存储费估算" }),
    refresh: panel.getByRole("button", { name: "刷新存储统计" }),
  };
}

for (const path of ["/media", "/manage"]) {
  test(
    path + " 显示去重后总存量、物理副本与共享节省，统计失败可单独刷新",
    async ({ page }) => {
      await page.setViewportSize({ width: 320, height: 720 });
      let failed = false;
      const { panel, summary, cost, refresh } = await openStorage(
        page,
        path,
        () => (failed ? null : { ...stats, r2Cost: estimate }),
      );
      await expect(summary).toContainText("1.5 GiB");
      await expect(summary).toContainText("1,200");
      await expect(summary).toContainText("R2 估算");
      await expect(summary).toContainText("US$0.045/月");
      await expect(cost).toBeHidden();
      await summary.click();
      await expect(cost).toBeVisible();
      await expect(cost).toContainText("R2 Standard");
      await expect(cost).toContainText("2 GiB");
      await expect(cost).toContainText("2.147483648 GB");
      await expect(cost).toContainText("3 份 · 512 MiB");
      await expect(cost).toContainText("待回收文件释放前仍计费");
      await expect(cost).toContainText("3 GB × US$0.015/GB");
      await expect(cost).toContainText("1 GB = 10 亿字节");
      await expect(cost).toContainText("向上取整");
      await expect(cost).toContainText("一个月");
      await expect(cost).toContainText("未扣除免费额度");
      await expect(cost).toContainText("不含请求费");
      await expect(cost).toContainText("以 Cloudflare 账单为准");
      await expect(panel).toContainText("1.75 GiB");
      await expect(panel).toContainText("128 MiB");
      await expect(panel).toContainText("256 MiB");
      await expect(panel).toContainText("55 份");
      await expect(panel).toContainText("1,431");
      expect(
        await page.evaluate(() => document.documentElement.scrollWidth),
      ).toBe(320);
      failed = true;
      await refresh.click();
      await expect(summary).toContainText("暂时不可用");
      await expect(summary).not.toContainText("US$");
      await expect(cost).toHaveCount(0);
      failed = false;
      await refresh.click();
      await expect(summary).toContainText("1.5 GiB");
      await expect(summary).toContainText("US$0.045/月");
    },
  );
}

test("旧版响应和不完整的估算不显示虚假费用，刷新使用服务端单价并区分零费用", async ({
  page,
}) => {
  let r2Cost;
  const { panel, summary, cost, refresh } = await openStorage(
    page,
    "/media",
    () => ({
      ...stats,
      r2Cost,
      ...(r2Cost?.storedBytes === 0 && {
        r2Bytes: 0,
        localBytes: stats.bytes,
        replicaBytes: stats.bytes,
      }),
    }),
  );
  await expect(summary).toContainText("1.5 GiB");
  await summary.press("Enter");
  await expect(panel).not.toContainText("US$");
  await expect(cost).toHaveCount(0);
  r2Cost = { ...estimate, rateUSD: 0.0185, monthlyUSD: 0.0555 };
  await refresh.click();
  await expect(summary).toContainText("US$0.0555/月");
  await expect(cost).toContainText("3 GB × US$0.0185/GB");
  r2Cost = { ...estimate, monthlyUSD: null };
  await refresh.click();
  await expect(summary).toContainText("1.5 GiB");
  await expect(panel).not.toContainText("US$");
  await expect(cost).toHaveCount(0);
  r2Cost = {
    ...estimate,
    storedBytes: 0,
    reclaimableBytes: 0,
    reclaimableFiles: 0,
    billableGB: 0,
    monthlyUSD: 0,
  };
  await refresh.click();
  await expect(summary).toContainText("US$0.00/月");
  await expect(cost).toContainText("0 GB × US$0.015/GB");
  await expect(cost).not.toContainText("待回收");
});

test("窄屏大容量和四位小数单价保持可读，计费不按 GiB 换算", async ({
  page,
  baseURL,
}) => {
  await page
    .context()
    .addCookies([{ url: baseURL, name: "archive_theme", value: "dark" }]);
  await page.setViewportSize({ width: 320, height: 820 });
  const storedBytes = 128849018880001;
  const { summary, cost } = await openStorage(page, "/media", () => ({
    ...stats,
    files: 18495123,
    bytes: storedBytes,
    r2Bytes: storedBytes,
    replicaBytes: storedBytes,
    localBytes: 0,
    r2Cost: {
      ...estimate,
      storedBytes,
      reclaimableFiles: 0,
      reclaimableBytes: 0,
      billableGB: 128850,
      rateUSD: 0.0185,
      monthlyUSD: 2383.725,
    },
  }));
  await expect(summary).toContainText("US$2,383.725/月");
  await summary.click();
  await expect(cost).toContainText("128,849.018880001 GB");
  const capacity = await cost.getByText(/128,849\.018880001 GB/).boundingBox();
  expect(capacity.height).toBeLessThanOrEqual(24);
  await expect(cost).toContainText("128,850 GB × US$0.0185/GB");
  expect(await page.evaluate(() => document.documentElement.scrollWidth)).toBe(
    320,
  );
});
