import { test, expect } from "./reader-fixture";

test("同一作者只预览一次，缺失时接着查，原始链接各自保留策略", async ({ page }) => {
  const calls = [];
  let submission;
  const image = "https://pbs.twimg.com/profile_images/5/small.jpg";
  await page.route(image, (route) => route.fulfill({
    contentType: "image/svg+xml", body: '<svg xmlns="http://www.w3.org/2000/svg" width="32" height="32" />',
  }));
  await page.route("**/api/**", (route) => {
    const request = route.request();
    const path = new URL(request.url()).pathname;
    const ok = (json) => route.fulfill({ json });
    if (path === "/api/crawl/preview") {
      const { text } = request.postDataJSON();
      calls.push(text);
      if (text.endsWith("/10")) return ok({ author: null });
      if (text.endsWith("/33")) return ok({ author: { handle: "other", name: "独立作者" } });
      if (text.endsWith("/34")) return ok({ author: null });
      return ok({ author: { handle: "Alpha", name: "已识别作者", previewAvatar: image } });
    }
    if (path === "/api/crawl" && request.method() === "POST") submission = request.postDataJSON();
    return ok({ jobs: [], targets: [], counts: {}, page: 1, pages: 1 });
  });
  const lines = [
    "https://x.com/alpha/status/10", "https://twitter.com/Alpha/status/11?s=20",
    "x.com/ALPHA/status/12", "x.com/i/status/33", "x.com/i/web/status/34",
  ];
  await page.goto("/crawl");
  await page.getByRole("textbox", { name: "帖子链接或账号" }).fill(lines.join("\n"));
  await page.getByRole("button", { name: "加入队列" }).click();
  const panel = page.getByRole("region", { name: "抓取选项" });
  await expect(panel.getByText("正在获取资料…")).toHaveCount(0);
  expect(calls.sort()).toEqual([lines[0], lines[1].split("?")[0], lines[3], lines[4]].sort());
  await expect(panel.getByText("已识别作者", { exact: true })).toHaveCount(3);
  await expect(panel.locator("img")).toHaveCount(3);
  await expect(panel.getByText("独立作者")).toBeVisible();
  await expect(panel.getByText("暂无资料，可直接提交")).toHaveCount(1);
  await panel.getByRole("group", { name: "post:11" }).getByLabel("评论").click();
  await panel.getByText("确认加入队列").click();
  await expect.poll(() => submission).toEqual({
    text: lines.join("\n"), strategies: [{}, { comments: false }, {}, {}, {}],
  });
});

test("已存作者优先于链接提示，错误用户名不会污染同批的其他帖子", async ({ page }) => {
  const calls = [];
  await page.route("**/api/**", (route) => {
    if (new URL(route.request().url()).pathname === "/api/crawl/preview") {
      const body = route.request().postDataJSON();
      calls.push(body);
      const known = { "83": { id: "9", handle: "actual", name: "已存作者" } };
      return route.fulfill({ json: { known, author: { handle: "ivy", name: "常春藤" } } });
    }
    return route.fulfill({ json: { jobs: [], targets: [], counts: {}, page: 1, pages: 1 } });
  });
  await page.goto("/crawl");
  await page.getByRole("textbox", { name: "帖子链接或账号" })
    .fill("x.com/ivy/status/81\n@Ivy\nx.com/ivy/status/82\nx.com/ivy/status/83");
  await page.getByRole("button", { name: "加入队列" }).click();
  const panel = page.getByRole("region", { name: "抓取选项" });
  await expect(panel.getByText("正在获取资料…")).toHaveCount(0);
  expect(calls).toEqual([{ text: "@Ivy", related: ["81", "82", "83"] }]);
  await expect(panel.getByRole("group", { name: "post:83" })).toContainText("已存作者");
  await expect(panel.getByText("常春藤", { exact: true })).toHaveCount(3);
});

test("窄屏批量设置只改已选条目，保留未选策略并定位缺少帖子类型的账号", async ({ page }) => {
  await page.setViewportSize({ width: 320, height: 690 });
  const previews = [];
  const submissions = [];
  await page.route("**/api/**", (route) => {
    const request = route.request();
    const path = new URL(request.url()).pathname;
    if (path === "/api/crawl/preview") {
      previews.push(request.postDataJSON().text);
      return route.fulfill({ json: { author: null } });
    }
    if (path === "/api/crawl" && request.method() === "POST")
      submissions.push(request.postDataJSON());
    return route.fulfill({ json: { jobs: [], targets: [], counts: {}, page: 1, pages: 1 } });
  });
  await page.goto("/crawl");
  const text = "@alpha\n@beta\n@ALPHA\nhttps://x.com/name/status/55";
  const box = page.getByRole("textbox", { name: "帖子链接或账号" });
  await box.fill(text);
  await page.getByRole("button", { name: "加入队列" }).click();
  const panel = page.getByRole("region", { name: "抓取选项" });
  const batch = panel.getByRole("group", { name: "批量设置" });
  const alpha = panel.getByRole("group", { name: "@alpha" });
  const beta = panel.getByRole("group", { name: "@beta" });
  const reset = batch.getByRole("button", { name: "恢复默认" });
  await expect(panel.getByText("暂无资料，可直接提交")).toHaveCount(3);
  expect(previews).toHaveLength(3);
  await expect(reset).toBeDisabled();
  await expect(panel.getByRole("group", { name: "post:55" }).getByLabel("转帖")).toHaveCount(0);
  await alpha.getByLabel("转帖").click();
  await expect(batch.getByLabel("转帖")).toBeChecked({ indeterminate: true });
  const height = (await alpha.boundingBox()).height;
  await panel.getByLabel("选择 @alpha").click();
  await expect(alpha.getByLabel("转帖")).toBeDisabled();
  expect((await alpha.boundingBox()).height).toBe(height);
  await expect(reset).toBeDisabled();
  for (const type of ["原创", "回复", "转帖", "文章"]) await batch.getByLabel(type).click();
  await panel.getByRole("button", { name: "确认加入队列" }).click();
  await expect(panel.getByRole("alert")).toContainText("@beta");
  await expect(beta.getByLabel("原创")).toBeFocused();
  expect(submissions).toEqual([]);
  await reset.click();
  await expect(panel.getByRole("alert")).toHaveCount(0);
  await expect(beta.getByLabel("转帖")).toBeChecked();
  await panel.getByLabel("选择 @alpha").click();
  await expect(alpha.getByLabel("转帖")).not.toBeChecked();
  expect(await page.evaluate(() => document.documentElement.scrollWidth)).toBe(320);
  await panel.getByRole("button", { name: "返回编辑" }).click();
  await expect(box).toHaveValue(text);
});

for (const width of [320, 1360]) {
  test(width + " 仅同步这一次按账号设置，重复项、批量恢复和单帖互不影响", async ({ page }) => {
    await page.setViewportSize({ width, height: 760 });
    let submitted;
    await page.route("**/api/**", (route) => {
      const request = route.request();
      const path = new URL(request.url()).pathname;
      if (path === "/api/crawl" && request.method() === "POST")
        submitted = request.postDataJSON();
      return route.fulfill({ json: { jobs: [], targets: [], counts: {}, page: 1, pages: 1 } });
    });
    await page.goto("/crawl");
    const text = "@alpha\n@beta\n@ALPHA\nhttps://x.com/view/status/55";
    await page.getByRole("textbox", { name: "帖子链接或账号" }).fill(text);
    await page.getByRole("button", { name: "加入队列" }).click();
    const panel = page.getByRole("region", { name: "抓取选项" });
    const batch = panel.getByRole("group", { name: "批量设置" });
    const alpha = panel.getByRole("group", { name: "@alpha" });
    const beta = panel.getByRole("group", { name: "@beta" });
    const once = (row) => row.getByRole("button", { name: "仅同步这一次" });
    const timer = (row) => row.getByRole("button", { name: "定时同步" });
    await expect(timer(alpha)).toHaveAttribute("aria-pressed", "true");
    await expect(once(panel.getByRole("group", { name: "post:55" }))).toHaveCount(0);
    await once(batch).click();
    await expect(once(beta)).toHaveAttribute("aria-pressed", "true");
    await batch.getByRole("button", { name: "恢复默认" }).click();
    await expect(timer(alpha)).toHaveAttribute("aria-pressed", "true");
    await panel.getByLabel("选择 @beta").click();
    await once(batch).click();
    await expect(once(beta)).toBeDisabled();
    await panel.getByLabel("选择 @beta").click();
    await expect(timer(beta)).toHaveAttribute("aria-pressed", "true");
    await expect(once(alpha)).toHaveAttribute("aria-pressed", "true");
    await expect(timer(batch)).toHaveAttribute("aria-pressed", "false");
    await expect(once(batch)).toHaveAttribute("aria-pressed", "false");
    await alpha.getByLabel("转帖").click();
    expect(await panel.evaluate((e) => e.scrollWidth - e.clientWidth)).toBe(0);
    await panel.getByRole("button", { name: "确认加入队列" }).click();
    const choice = { scheduled: false, repost: false };
    await expect.poll(() => submitted).toEqual({ text, strategies: [choice, {}, choice, {}] });
  });
}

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
      await panel.getByRole("group", { name: "@alpha" }).getByLabel("文章").click();
      await expect(panel.getByRole("group", { name: "post:45" }).getByLabel("文章")).toHaveCount(0);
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
          strategies: [{ repost: false, article: false }, { comments: false }],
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
      const articles = dialog.getByRole("switch", { name: "文章" });
      await expect(articles).not.toBeChecked();
      await articles.click();
      await dialog.getByRole("switch", { name: "评论" }).click();
      await dialog.getByRole("button", { name: "保存" }).click();
      await expect
        .poll(() => targets[0].capturePolicy)
        .toEqual({ repost: false, article: true, comments: false });
      await expect(dialog).toBeHidden();
      await expect
        .poll(() => page.evaluate(() => document.documentElement.scrollWidth))
        .toBe(width);

      targets.length = 0;
      author.protected = true;
      await page.reload();
      await page.getByRole("button", { name: "抓取设置 @alpha" }).click();
      await expect(dialog).toContainText("确认后按所选频率和内容加入队列");
      await expect(dialog).toContainText("私密内容仍需单独授权");
      await expect(dialog).not.toContainText("重启");
      await expect(dialog.getByRole("button", { name: "加入同步" })).toBeVisible();
    },
  );
}
