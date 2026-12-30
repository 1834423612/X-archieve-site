import { expect, test } from "./reader-fixture";

async function archive(page, targets, overrides = {}) {
  const requests = [];
  const author = {
    id: "42",
    name: "回复作者",
    handle: "Visitor",
    count: 1,
    ...overrides,
  };
  await page.route("**/api/**", async (route) => {
    const request = route.request();
    const path = new URL(request.url()).pathname;
    const ok = (json) => route.fulfill({ json });
    if (request.method() === "POST") {
      requests.push([path, request.postDataJSON()]);
      if (path === "/api/crawl") {
        targets.push({ handle: "visitor", state: "ready" });
        return ok({ added: 1 });
      }
      if (path === "/api/targets/visitor/pause") {
        targets[0].state = "disabled";
        return ok({ handle: "visitor" });
      }
      if (path === "/api/targets/visitor/resume") {
        targets[0].state = "ready";
        return ok({ handle: "visitor" });
      }
    }
    if (path === "/api/media/test-avatar")
      return route.fulfill({
        contentType: "image/svg+xml",
        body: '<svg xmlns="http://www.w3.org/2000/svg" width="40" height="40"/>',
      });
    if (path === "/api/status")
      return ok({
        posts: 1,
        accounts: 1,
        verifiedMedia: 0,
        discoveredMedia: 0,
        jobs: [],
        targets,
      });
    if (path === "/api/accounts") return ok({ accounts: [author] });
    if (path === "/api/accounts/42") return ok({ account: author });
    if (path === "/api/accounts/42/exports") return ok({ export: null });
    if (path === "/api/feed") return ok({ total: 0, posts: [] });
    requests.push([path, request.method()]);
    await route.fulfill({ status: 404, json: { error: "unexpected request" } });
  });
  return requests;
}

test("侧栏只显示已添加的账号，搜索本地作者不会启动抓取", async ({ page }) => {
  const requests = await archive(page, [
    { handle: "first", state: "syncing" },
    { handle: "second", state: "disabled" },
    { handle: "third", state: "dead_letter" },
  ]);
  await page.goto("/");
  const sidebar = page.getByRole("complementary", { name: "发现更多" });
  const sync = sidebar.getByRole("region", { name: "同步账号" });
  await expect(sync.getByRole("listitem")).toHaveCount(3);
  await expect(sync.getByRole("listitem").nth(0)).toContainText("@first");
  await expect(sync.getByRole("link", { name: /@first/ })).toHaveAttribute(
    "href",
    "/search?author=first&kind=all",
  );
  await expect(sync.getByRole("listitem").nth(1)).toContainText("已暂停");
  await expect(sync.getByRole("listitem").nth(2)).toContainText("重试已用尽");
  await expect(sidebar).not.toContainText(/你可能会喜欢|关注|Visitor/);
  const box = sidebar.getByRole("searchbox");
  await box.focus();
  await expect(sidebar).not.toContainText("Visitor");
  await box.fill("@vis");
  await expect(sidebar.getByRole("search")).toContainText("回复作者");
  await expect(sync).not.toContainText("Visitor");
  expect(requests).toEqual([]);
});

test("查看归档作者不会添加同步，主动加入后可暂停和恢复", async ({ page }) => {
  const requests = await archive(page, []);
  await page.goto("/authors");
  const main = page.getByRole("main");
  await expect(page.getByRole("region", { name: "同步账号" })).toContainText(
    "尚未添加同步账号",
  );
  await expect(main.getByRole("button", { name: /关注|加入同步/ })).toHaveCount(
    0,
  );
  await main.getByRole("link", { name: /回复作者/ }).click();
  const add = main.getByRole("button", { name: "加入同步 @Visitor" });
  await expect(add).toBeVisible();
  expect(requests).toEqual([]);
  await add.click();
  const options = page.getByRole("dialog", { name: "抓取设置 @Visitor" });
  await expect(options.getByRole("button", { name: "定时同步" })).toHaveAttribute("aria-pressed", "true");
  await expect(options.getByRole("button", { name: "仅同步这一次" })).toBeVisible();
  expect(requests).toEqual([]);
  await options.getByRole("button", { name: "加入同步" }).click();
  await main.getByRole("button", { name: "暂停同步 @Visitor" }).click();
  await main.getByRole("button", { name: "恢复同步 @Visitor" }).click();
  await expect(
    main.getByRole("button", { name: "暂停同步 @Visitor" }),
  ).toBeVisible();
  expect(requests).toEqual([
    ["/api/crawl", { text: "@Visitor" }],
    ["/api/targets/visitor/pause", {}],
    ["/api/targets/visitor/resume", {}],
  ]);
});

test("从作者资料单次加入，在确认前不创建抓取任务", async ({ page }) => {
  const requests = await archive(page, []);
  await page.goto("/authors");
  const main = page.getByRole("main");
  await main.getByRole("link", { name: /回复作者/ }).click();
  await main.getByRole("button", { name: "加入同步 @Visitor" }).click();
  const options = page.getByRole("dialog", { name: "抓取设置 @Visitor" });
  await options.getByRole("button", { name: "仅同步这一次" }).click();
  expect(requests).toEqual([]);
  await options.getByRole("button", { name: "开始本次同步" }).click();
  await expect.poll(() => requests).toEqual([
    ["/api/crawl", { text: "@Visitor", strategies: [{ scheduled: false }] }],
  ]);
});

test("归档列表、搜索与侧栏复用作者头像、用户名和唯一保护标记", async ({
  page,
}) => {
  const author = {
    id: "42",
    name: "@Visitor",
    handle: "Visitor",
    avatar: "/api/media/test-avatar",
    protected: true,
  };
  const requests = await archive(
    page,
    [{ handle: "Visitor", author, state: "ready" }],
    author,
  );
  await page.goto("/authors");
  const main = page.getByRole("main");
  const sidebar = page.getByRole("complementary", { name: "发现更多" });
  await sidebar.getByRole("searchbox").fill("@vis");
  for (const entry of [
    main.getByRole("listitem"),
    sidebar.getByRole("listitem"),
    sidebar.locator('a[href="/authors/42"]').first(),
    sidebar.locator('a[href="/authors/42"]').last(),
  ]) {
    await expect(entry.getByRole("img", { name: "受保护账号" })).toHaveCount(1);
    await expect(entry.locator("img")).toHaveJSProperty("naturalWidth", 40);
    expect((await entry.innerText()).match(/@Visitor/g)).toHaveLength(1);
  }
  await page.setViewportSize({ width: 320, height: 680 });
  await expect(main.getByRole("link", { name: /@Visitor/ })).toHaveCount(1);
  await main.getByRole("link", { name: /@Visitor/ }).click();
  await expect(main.getByRole("heading", { name: /@Visitor/ })).toBeVisible();
  expect(requests).toEqual([]);
});
