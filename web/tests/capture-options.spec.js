import { test, expect } from "./reader-fixture";

for (const width of [360, 1360]) {
  test(
    width + " 抓取前按条目选择，任务及资料页可复用并修改策略",
    async ({ page }) => {
      await page.setViewportSize({ width, height: 760 });
      const author = {
        id: "41",
        handle: "alpha",
        name: "林间",
        profile: { verification: { verified: true, type: "individual" } },
      };
      const targets = [
        { handle: "alpha", state: "waiting", author, source: "fxembed" },
      ];
      let saved;
      await page.route("**/api/**", (r) => {
        const p = new URL(r.request().url()).pathname;
        const respond = (json) => r.fulfill({ json });
        if (p === "/api/status")
          return respond({ posts: 0, accounts: 1, targets, jobs: [] });
        if (p === "/api/crawl/preview")
          return respond({
            author:
              r.request().postDataJSON().text === "@alpha"
                ? author
                : { name: "海岛", handle: "island" },
          });
        if (p === "/api/crawl" && r.request().method() === "POST") {
          saved = r.request().postDataJSON();
          targets[0].capturePolicy = saved.strategies[0];
          return respond({ added: 1, queued: 1, duplicates: 0 });
        }
        if (p === "/api/targets/alpha/policy") {
          targets[0].capturePolicy = r.request().postDataJSON().strategy;
          return respond(targets[0]);
        }
        return respond({
          posts: [],
          jobs: [],
          accounts: [author],
          account: author,
          targets,
          counts: { targets: 1 },
          page: 1,
          pages: 1,
        });
      });
      await page.goto("/crawl");
      await page
        .getByRole("textbox", { name: "帖子链接或账号" })
        .fill("@alpha\n@beta\nhttps://x.com/island/status/45");
      await page.getByRole("button", { name: "加入队列" }).click();
      const panel = page.getByRole("region", { name: "抓取选项" });
      await expect(panel.getByText("林间")).toBeVisible();
      await panel.getByLabel(/全选/).click();
      await expect(panel.getByText("确认加入队列")).toBeDisabled();
      await panel.getByLabel(/全选/).click();
      await panel.getByLabel("选择 @beta").click();
      await panel
        .getByRole("group", { name: "@alpha" })
        .getByLabel("转帖")
        .click();
      await panel
        .getByRole("group", { name: "post:45" })
        .getByLabel("评论")
        .click();
      expect(saved).toBeUndefined();
      await panel.getByText("确认加入队列").click();
      await expect
        .poll(() => saved)
        .toEqual({
          text: "@alpha\nhttps://x.com/island/status/45",
          strategies: [{ repost: false }, { comments: false }],
        });
      await page.goto("/authors/41");
      await page.getByRole("button", { name: "抓取设置 @alpha" }).click();
      const dialog = page.getByRole("dialog", { name: "抓取设置 @alpha" });
      await expect(dialog).toContainText("正在运行的任务会按新范围从断点自动重启");
      await expect(dialog).toContainText("已发出的请求可能完成");
      await expect(dialog).toContainText("已归档内容会保留");
      await expect(dialog).toContainText("私密任务仍限于本轮授权");
      await expect(
        dialog.getByRole("switch", { name: "转帖" }),
      ).not.toBeChecked();
      await dialog.getByRole("switch", { name: "评论" }).click();
      await dialog.getByRole("button", { name: "保存" }).click();
      await expect
        .poll(() => targets[0].capturePolicy)
        .toEqual({ repost: false, comments: false });
      await expect(dialog).toBeHidden();
      await expect
        .poll(() => page.evaluate(() => document.documentElement.scrollWidth))
        .toBe(width);

      targets.length = 0;
      author.protected = true;
      await page.reload();
      await page.getByRole("button", { name: "抓取设置 @alpha" }).click();
      await expect(dialog).toContainText("此账号尚未定期同步");
      await expect(dialog).toContainText("私密内容仍需单独授权");
      await expect(dialog).not.toContainText("重启");
      await expect(dialog.getByRole("button", { name: "加入同步" })).toBeVisible();
    },
  );
}
