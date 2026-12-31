import { expect, test } from "./reader-fixture";

const author = { id: "7", name: "读书人", handle: "reader", count: 25 };
const job = {
  id: "001",
  accountId: author.id,
  author,
  state: "succeeded",
  expiresAt: "2038-01-01T00:00:00Z",
  createdAt: "2026-02-15T12:00:00Z",
  events: 25,
  bytes: 5242880,
  missingAttachments: 2,
};
async function setup(page) {
  let pending = false,
    count = 0,
    expired = false;
  await page.route("**/api/**", (r) => {
    const { pathname, searchParams } = new URL(r.request().url());
    const ok = (json) => r.fulfill({ json });
    if (pathname === "/api/status")
      return ok({ posts: 25, accounts: 1, targets: [], jobs: [] });
    if (pathname === "/api/accounts")
      return ok({
        accounts: [
          author,
          { id: "81", name: "松风", handle: "pine", count: 14 },
          { id: null, name: "尚未解析" },
          { id: "8", name: "无帖子", count: 0 },
        ],
      });
    if (
      pathname === "/api/accounts/7/exports" &&
      r.request().method() === "POST"
    ) {
      expect(r.request().postDataJSON()).toEqual({ confirm: true });
      count++;
      pending = true;
      return ok({ ...job, id: "002", state: "queued" });
    }
    if (pathname === "/api/exports" && r.request().method() === "POST") {
      expect(r.request().postDataJSON()).toEqual({ accounts: ["7", "81"], confirm: true });
      count++;
      pending = true;
      return ok({ exports: [job], created: 1, reused: 1 });
    }
    if (pathname === "/api/exports") {
      const group = searchParams.get("group");
      if (searchParams.has("cursor"))
        return ok({
          exports: [{ ...job, id: "000", state: "failed", error: "export_daily_calls" }],
          nextCursor: null,
        });
      return ok({
        exports: [
          ...(pending && group !== "history"
            ? [{ ...job, id: "002", state: "queued" }]
            : []),
          ...(group !== "active" ? [job] : []),
        ],
        nextCursor: group === "active" ? null : "001",
      });
    }
    if (pathname === "/api/exports/001")
      return ok(expired ? { ...job, state: "expired" } : job);
    if (pathname === "/api/exports/001/file")
      return r.fulfill({
        contentType: "application/zip",
        body: r.request().method() === "HEAD" ? "" : "PK",
        headers: {
          "Content-Disposition": 'attachment; filename="archive-7.zip"',
        },
      });
    return r.fulfill({ status: 404, json: { error: "不可用" } });
  });
  return { count: () => count, expire: () => (expired = true) };
}

test("离线包按状态分页，下载复核失效保护，在历史页可重试", async ({ page }) => {
  const state = await setup(page);
  await page.goto("/exports");
  const row = page.getByRole("article").first();
  await expect(row).toContainText("5 MB");
  await expect(row).toContainText("2 个附件尚未归档");
  const [download] = await Promise.all([
    page.waitForEvent("download"),
    row.getByRole("button", { name: "下载 ZIP" }).click(),
  ]);
  expect(download.suggestedFilename()).toBe("archive-7.zip");
  state.expire();
  await row.getByRole("button", { name: "下载 ZIP" }).click();
  await expect(row).toContainText("离线包已过期");
  await expect(row.getByRole("button", { name: "下载 ZIP" })).toHaveCount(0);
  await page.getByRole("button", { name: "历史记录", exact: true }).click();
  await page.getByRole("button", { name: "下一页" }).click();
  await expect(row).toContainText("离线包生成失败");
  await expect(row).toContainText("打包请求额度");
  await row.getByRole("button", { name: "重试", exact: true }).click();
  const confirm = page.getByRole("dialog");
  await confirm.getByRole("checkbox").click();
  expect(state.count()).toBe(0);
  await confirm.getByRole("button", { name: /确认生成/ }).click();
  await expect(row).toContainText("离线包已排队");
  expect(state.count()).toBe(1);
});

test("切换页面后返回离线包，恢复历史页，凭据和游标不落盘", async ({ page }) => {
  await setup(page);
  await page.goto("/exports");
  const history = page.getByRole("button", { name: "历史记录", exact: true });
  await history.click();
  await page.getByRole("button", { name: "下一页" }).click();
  const failed = page.getByRole("article").filter({ hasText: "离线包生成失败" });
  await expect(failed).toBeVisible();
  const nav = page.getByRole("navigation", { name: "主导航" });
  await nav.getByRole("link", { name: "归档作者" }).click();
  await expect(page).toHaveURL("/authors");
  await page.goBack();
  await expect(history).toHaveAttribute("aria-current", "page");
  await expect(failed).toBeVisible();
  expect(await page.evaluate(() => JSON.stringify(sessionStorage))).not.toContain("001");
});

test("手机离线包从空队列新建，搜索、关闭、刷新后保留任务", async ({ page }) => {
  const state = await setup(page);
  await page.setViewportSize({ width: 320, height: 650 });
  await page.goto("/exports");
  await page.getByRole("button", { name: "进行中", exact: true }).click();
  await expect(page.getByText("当前没有生成任务")).toBeVisible();
  const create = page.getByRole("button", { name: "新建离线包" });
  await create.click();
  const dialog = page.getByRole("dialog", { name: "新建离线包" });
  await expect(dialog.getByText("读书人")).toBeVisible();
  await expect(dialog.getByText("无帖子")).toHaveCount(0);
  await page.keyboard.press("Escape");
  await expect(dialog).toBeHidden();
  await create.click();
  const search = dialog.getByRole("searchbox");
  await search.fill("unknown");
  await expect(dialog.getByText(/没有匹配/)).toBeVisible();
  await search.fill("@reader");
  const confirm = dialog.getByRole("button", { name: /确认生成/ });
  await expect(confirm).toBeDisabled();
  await dialog.getByRole("checkbox", { name: /读书人/ }).click();
  await search.fill("松风");
  await dialog.getByRole("checkbox", { name: /松风/ }).click();
  await expect(confirm).toContainText("2");
  expect(state.count()).toBe(0);
  await dialog.getByRole("button", { name: "取消" }).click();
  await expect(dialog).toBeHidden();
  expect(state.count()).toBe(0);
  await create.click();
  await expect(confirm).toBeDisabled();
  await dialog.getByRole("checkbox", { name: /读书人/ }).click();
  await dialog.getByRole("checkbox", { name: /松风/ }).click();
  expect(await dialog.evaluate((el) => el.scrollWidth - el.clientWidth)).toBe(0);
  await confirm.click();
  await expect(page.getByText(/已复用 1 个/)).toBeVisible();
  await expect(page.getByText("离线包已排队")).toBeVisible();
  await page.reload();
  await expect(page.getByText("离线包已排队")).toBeVisible();
  expect(state.count()).toBe(1);
  expect(await page.evaluate(() => document.documentElement.scrollWidth)).toBe(
    320,
  );
});


test("管理员按需查看云端打包配额，收起时不查询，末项用满亦提示", async ({page}) => {
  await page.setViewportSize({ width: 340, height: 720 });
  await setup(page);
  let reads = 0;
  await page.route("**/api/exports?*", r => r.fulfill({json:{
    exports: [job], nextCursor: null, cloudUsage: true
  }}));
  await page.route("**/api/exports/usage", r => {
    reads++;
    return r.fulfill({json:{
      day:"2026-12-31", dayCalls:{used:3,limit:400},
      monthCalls:{used:23,limit:2500},monthBytes:{used:5242880,limit:10737418240},
      monthReads:{used:450,limit:20000},monthWrites:{used:reads===1?5000:100,limit:5000}
    }});
  });
  await page.goto("/exports");
  const toggle = page.getByRole("button",{name:"云端打包用量",exact:true});
  await expect(toggle).toBeVisible();
  expect(reads).toBe(0);
  await toggle.click();
  const panel = page.getByRole("region",{name:"打包额度"});
  await expect(panel).toContainText("5 MiB / 10 GiB");
  await expect(panel).toContainText("本月 R2 写入已达上限");
  await expect(panel).toContainText("3 / 400");
  expect(await panel.evaluate(el=>el.scrollWidth-el.clientWidth)).toBe(0);
  await panel.getByRole("button",{name:"刷新用量"}).click();
  await expect(panel).not.toContainText("已达上限");
  await toggle.click();
  await expect(panel).toBeHidden();
  expect(reads).toBe(2);
});
