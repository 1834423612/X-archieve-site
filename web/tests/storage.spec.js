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

for (const path of ["/media", "/manage"]) {
  test(
    path + " 显示去重后总存量、物理副本与共享节省，统计失败可单独刷新",
    async ({ page }) => {
      await page.setViewportSize({ width: 320, height: 720 });
      let failed = false;
      await page.route("**/api/**", (r) => {
        const key = new URL(r.request().url()).pathname;
        if (key === "/api/storage")
          return failed
            ? r.fulfill({ status: 503, json: { error: "无法读取" } })
            : r.fulfill({ json: stats });
        if (key === "/api/feed")
          return r.fulfill({ json: { posts: [], total: 0, nextCursor: null } });
        if (key === "/api/accounts")
          return r.fulfill({ json: { accounts: [] } });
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
      const summary = panel.locator("summary");
      await expect(summary).toContainText("1.5 GiB");
      await expect(summary).toContainText("1,200");
      await summary.click();
      await expect(panel).toContainText("1.75 GiB");
      await expect(panel).toContainText("128 MiB");
      await expect(panel).toContainText("256 MiB");
      await expect(panel).toContainText("55 份");
      await expect(panel).toContainText("1,431");
      expect(
        await page.evaluate(() => document.documentElement.scrollWidth),
      ).toBe(320);
      failed = true;
      const refresh = panel.getByRole("button", { name: "刷新存储统计" });
      await refresh.click();
      await expect(summary).toContainText("暂时不可用");
      failed = false;
      await refresh.click();
      await expect(summary).toContainText("1.5 GiB");
    },
  );
}
