import { test, expect } from "@playwright/test";

async function fixture(page) {
  let alias = "";
  const account = {
    id: "42",
    name: "海风",
    handle: "writer",
    bio: "现在的简介",
    count: 1,
  };
  const posts = [
    {
      id: "552",
      kind: "original",
      text: "记下今天的海风",
      author: account,
      media: [],
    },
  ];
  const writes = [];
  const reads = [];
  await page.route("**/api/**", async (route) => {
    const request = route.request();
    const url = new URL(request.url());
    if (url.pathname === "/api/auth/session") {
      return route.fulfill({
        json: {
          user: { id: 7, username: "reader", role: "user" },
          authorAliases: alias ? { 42: alias } : {},
        },
      });
    }
    if (url.pathname === "/api/accounts/42/alias") {
      expect(request.method()).toBe("PUT");
      expect(request.headers()["x-archive-user"]).toBe("7");
      writes.push(request.postDataJSON());
      alias = request.postDataJSON().alias;
      return route.fulfill({ json: { id: "42", alias } });
    }
    if (url.pathname === "/api/accounts/42/history") {
      reads.push(url.search);
      const earlier = url.searchParams.has("before");
      return route.fulfill({
        json: {
          versions: [
            {
              version: earlier ? 1 : 2,
              name: earlier ? "笔记本" : account.name,
              bio: earlier ? "<img src=x onerror=alert(1)>" : account.bio,
              observedAt: "2026-01-10T01:00:00Z",
            },
          ],
          next: earlier ? null : 2,
        },
      });
    }
    return route.fulfill({
      json: { account, accounts: [account], posts, total: 1, nextCursor: null },
    });
  });
  await page.goto("/authors/42");
  const profile = page.getByRole("region", { name: "作者资料" });
  await expect(profile.getByText("@writer", { exact: true })).toBeVisible();
  async function choose(action) {
    await profile.getByRole("button", { name: "更多作者操作" }).click();
    await page.getByRole("button", { name: action, exact: true }).click();
  }
  return { profile, reads, writes, choose };
}

test("作者备注跟随登录账号，在资料、帖子与搜索里生效且可移除", async ({ page }) => {
  await page.setViewportSize({ width: 360, height: 760 });
  const { profile, choose, writes, reads } = await fixture(page);
  const title = profile.locator("h1");
  await choose("设置备注");
  const editor = page.getByRole("dialog", { name: "作者备注" });
  await editor.getByLabel("备注昵称").fill("  小海  ");
  await editor.getByRole("button", { name: "保存" }).click();
  await expect(editor).toHaveCount(0);
  await expect(title).toHaveText("小海（海风）");
  await expect(page.locator("article").first()).toContainText("小海（海风）");
  await page.goto("/authors");
  const search = page.getByLabel("查找作者");
  await search.fill("小海");
  const row = page.getByRole("main").getByRole("listitem");
  await expect(row).toContainText("小海（海风）");
  await search.fill("@小海");
  await expect(row).toHaveCount(0);
  await search.fill("海风");
  await row.getByRole("link").first().click();
  await choose("修改备注");
  await editor.getByRole("button", { name: "清空备注" }).click();
  await editor.getByRole("button", { name: "移除备注" }).click();
  await expect(editor).toHaveCount(0);
  await expect(title).toHaveText("海风");
  expect(writes).toEqual([{ alias: "小海" }, { alias: "" }]);
  expect(reads).toEqual([]);
});

test("同一浏览器中作者备注只跟随当前账号，保留手动输入的括号", async ({ page }) => {
  const { profile, choose } = await fixture(page);
  const title = profile.locator("h1");
  await choose("设置备注");
  const editor = page.getByRole("dialog", { name: "作者备注" });
  await editor.getByLabel("备注昵称").fill("[旧友]小海");
  await editor.getByRole("button", { name: "保存" }).click();
  await expect(title).toHaveText("[旧友]小海（海风）");

  const other = (route) => route.fulfill({
    json: { user: { id: 8, username: "reader2", role: "user" } },
  });
  await page.route("**/api/auth/session", other);
  await page.reload();
  await expect(title).toHaveText("海风");
  await expect(page.locator("article").first()).not.toContainText("小海");
  await page.unroute("**/api/auth/session", other);
  await page.reload();
  await expect(title).toHaveText("[旧友]小海（海风）");
});

test("资料历史按需加载，旧简介按纯文本显示，返回后仍在作者页", async ({ page }) => {
  const { profile, choose, reads } = await fixture(page);
  await choose("资料历史");
  const history = page.getByRole("dialog", { name: "资料历史" });
  await expect(history).toContainText("当前版本");
  await history.getByRole("button", { name: "查看更早的版本" }).click();
  await expect(history).toContainText("昵称、简介已更新");
  await expect(history).toContainText("<img src=x onerror=alert(1)>");
  await expect(history.locator("img")).toHaveCount(0);
  expect(reads).toEqual(["", "?before=2"]);
  await page.goBack();
  await expect(history).toHaveCount(0);
  await expect(profile.locator("h1")).toHaveText("海风");
});
