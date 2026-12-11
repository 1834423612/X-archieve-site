import { expect, test } from "@playwright/test";

const author = {
  id: "a1",
  handle: "lin",
  name: "林清",
  bio: "记录阅读。",
  avatar: "https://untrusted.invalid/avatar.jpg",
};
const first = {
  id: "100",
  author,
  kind: "original",
  createdAt: "2024-08-12T09:00:00Z",
  text: "夏日阅读笔记",
  bookmarked: false,
  liked: false,
  media: [
    { id: "im1", kind: "image", url: "/api/media/im1", alt: "横线笔记" },
    { id: "vid", kind: "video", url: "/api/media/vid", alt: "笔记视频" },
    { id: "im3", kind: "image", url: "https://untrusted.invalid/third.jpg" },
  ],
};
const second = {
  ...first,
  id: "101",
  kind: "reply",
  media: [],
  text: "第二篇记录",
  replyTo: "100",
};
const history = [{ text: "之前的文字", observedAt: "2024-08-08T12:00:00Z" }];

async function archive(page, { empty = false, pagination = false } = {}) {
  const posts = empty ? [] : structuredClone([first, second]);
  const jobs = [],
    targets = [],
    calls = [],
    outside = [];
  page.on("request", (req) => {
    if (new URL(req.url()).hostname === "untrusted.invalid")
      outside.push(req.url());
  });
  await page.route("**/api/**", async (route) => {
    const request = route.request();
    const { pathname, searchParams: q } = new URL(request.url());
    const path = pathname.slice(4),
      method = request.method();
    const body = request.postDataJSON();
    calls.push({ path, method, body, params: Object.fromEntries(q) });
    const ok = (json) => route.fulfill({ json });
    if (path === "/accounts")
      return ok({ accounts: posts.length ? [author] : [] });
    if (path === "/accounts/a1") return ok({ account: author });
    if (path === "/status")
      return ok({
        posts: posts.length,
        accounts: posts.length ? 1 : 0,
        discoveredMedia: posts.length ? 3 : 0,
        verifiedMedia: posts.length ? 2 : 0,
        jobs,
        targets,
      });
    if (path === "/feed") {
      let entries = posts.filter(
        (p) => !q.get("q") || p.text.includes(q.get("q")),
      );
      if (q.get("kind"))
        entries = entries.filter((p) =>
          q.get("kind") === "media" ? p.media.length : p.kind === q.get("kind"),
        );
      if (q.get("collection"))
        entries = entries.filter((p) => p[q.get("collection")]);
      if (pagination && entries.length > 1)
        return ok(
          q.get("cursor")
            ? { posts: entries.slice(1), nextCursor: null }
            : { posts: entries.slice(0, 1), nextCursor: "page+2" },
        );
      return ok({ posts: entries, nextCursor: null });
    }
    if (method === "PUT" && path.endsWith("/marks")) {
      Object.assign(
        posts.find((p) => p.id === path.split("/")[2]),
        body,
      );
      return ok({ ok: true });
    }
    if (method === "DELETE" && path.startsWith("/posts/")) {
      posts.splice(
        posts.findIndex((p) => p.id === path.split("/")[2]),
        1,
      );
      return ok({ ok: true });
    }
    if (path.startsWith("/posts/")) {
      const post = posts.find((p) => p.id === path.split("/")[2]);
      return ok({
        post,
        replies: posts.filter((p) => p.replyTo === post.id),
        versions: history,
      });
    }
    if (path === "/targets") {
      targets.push({ ...body, source: "manual", state: "active" });
      return ok({ ok: true });
    }
    if (path === "/capture") {
      jobs.push({
        id: "job-1",
        type: "status",
        state: "dead_letter",
        error: "连接失败",
      });
      return ok({ ok: true });
    }
    if (path === "/jobs/job-1/retry") {
      jobs[0].state = "ready";
      jobs[0].error = null;
      return ok({ ok: true });
    }
    if (path === "/organize")
      return ok({ duplicates: [], exclusions: [], rules: [] });
    if (path === "/import") {
      posts.push(...body.posts);
      return ok({ saved: body.posts.length, excluded: 0 });
    }
    if (path === "/media/im1")
      return route.fulfill({
        contentType: "image/png",
        body: Buffer.from(
          "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO+j+RkAAAAASUVORK5CYII=",
          "base64",
        ),
      });
    if (path === "/media/vid")
      return route.fulfill({
        status: 206,
        contentType: "video/mp4",
        body: Buffer.alloc(0),
      });
    return route.fulfill({ status: 404, json: { detail: "未找到" } });
  });
  return { calls, outside };
}

test("真实空库显示入口，手机菜单可以打开作者目录", async ({ page }, info) => {
  await archive(page, { empty: true });
  await page.goto("/");
  await expect(
    page.getByRole("heading", { name: "归档里还没有帖子" }),
  ).toBeVisible();
  await expect(page.getByRole("link", { name: "添加归档" })).toHaveAttribute(
    "href",
    "/manage",
  );
  await page.screenshot({ path: info.outputPath("empty-desktop.png") });
  await page.setViewportSize({ width: 360, height: 780 });
  await expect(page.getByRole("button", { name: "打开菜单" })).toBeVisible();
  expect(
    await page.evaluate(
      () => document.documentElement.scrollWidth <= innerWidth,
    ),
  ).toBe(true);
  await page.screenshot({ path: info.outputPath("empty-mobile.png") });
  await page.getByRole("button", { name: "打开菜单" }).click();
  const menu = page.getByRole("dialog", { name: "导航菜单" });
  await menu.getByRole("link", { name: "归档作者" }).click();
  await expect(menu).not.toBeVisible();
  await expect(
    page.getByRole("heading", { name: "还没有归档作者" }),
  ).toBeVisible();
});

test("分页、标记、作者主页、搜索和日期筛选", async ({ page }) => {
  const { calls } = await archive(page, { pagination: true });
  await page.goto("/");
  await page.getByRole("button", { name: "加载更多" }).click();
  await expect(page.getByText("第二篇记录", { exact: true })).toBeVisible();
  expect(calls.some((c) => c.params.cursor === "page+2")).toBe(true);
  const post = page.getByRole("article").first();
  await post.getByRole("button", { name: "加入书签" }).click();
  await post.getByRole("button", { name: "喜欢这条帖子" }).click();
  await page
    .getByRole("navigation", { name: "主导航" })
    .getByRole("link", { name: "书签" })
    .click();
  await expect(page.getByRole("article")).toHaveCount(1);
  await page.getByRole("button", { name: "移除书签" }).click();
  await expect(page.getByRole("heading", { name: "还没有书签" })).toBeVisible();
  await page
    .getByRole("navigation")
    .getByRole("link", { name: "喜欢" })
    .click();
  await page.getByRole("article").getByRole("link", { name: /林清/ }).click();
  await expect(page.getByRole("heading", { name: "林清" })).toBeVisible();
  await expect
    .poll(() => calls.some((c) => c.params.author === "a1"))
    .toBe(true);
  await page.getByRole("searchbox").fill("夏日");
  await page.getByRole("button", { name: "提交搜索" }).click();
  await expect(page.getByRole("article")).toHaveCount(1);
  await page.getByRole("button", { name: "筛选条件" }).click();
  await page.getByLabel("起始日期").fill("2024-01-01");
  await page.getByLabel("结束日期").fill("2024-12-31");
  await page.getByRole("button", { name: "应用筛选" }).click();
  await expect
    .poll(() =>
      calls.some(
        (c) =>
          c.params.q === "夏日" &&
          c.params.since === "2024-01-01" &&
          c.params.until === "2024-12-31",
      ),
    )
    .toBe(true);
});

test("媒体只读取本地文件，方向键翻页，Esc 关闭并还原焦点", async ({ page }) => {
  const { outside } = await archive(page);
  await page.goto("/media");
  const thumbnail = page.getByRole("button", { name: "查看图片 1" });
  await thumbnail.click();
  const viewer = page.getByRole("dialog", { name: "媒体查看器" });
  await expect(viewer.getByText("图片　1 / 3")).toBeVisible();
  await page.keyboard.press("ArrowRight");
  await expect(viewer.getByText("视频　2 / 3")).toBeVisible();
  await page.keyboard.press("ArrowRight");
  await expect(viewer.getByText("媒体尚未保存")).toBeVisible();
  await viewer.getByRole("button", { name: "下一个媒体" }).click();
  await expect(viewer.getByText("图片　1 / 3")).toBeVisible();
  await page.keyboard.press("ArrowLeft");
  await expect(viewer.getByText("图片　3 / 3")).toBeVisible();
  await page.keyboard.press("Escape");
  await expect(viewer).not.toBeVisible();
  await expect(thumbnail).toBeFocused();
  expect(outside).toEqual([]);
});

test("详情显示回复、版本、删除确认", async ({ page }) => {
  const { calls } = await archive(page);
  await page.goto("/posts/100");
  await expect(
    page.getByRole("heading", { name: "已归档的回复" }),
  ).toBeVisible();
  await expect(page.getByText("第二篇记录", { exact: true })).toBeVisible();
  await page.getByText("历史版本", { exact: false }).click();
  await expect(page.getByText("之前的文字")).toBeVisible();
  await page.getByRole("button", { name: "从归档删除" }).click();
  await page.getByRole("button", { name: "取消", exact: true }).click();
  expect(calls.some((c) => c.method === "DELETE")).toBe(false);
  await page.getByRole("button", { name: "从归档删除" }).click();
  await page.getByRole("button", { name: "确认删除" }).click();
  await expect(page).toHaveURL(/\/$/);
  await expect(page.getByRole("article")).toHaveCount(1);
});

test("导入验证、账号来源、失败任务重试", async ({ page }) => {
  const { calls } = await archive(page, { empty: true });
  await page.goto("/manage");
  const picker = page.getByLabel("选择 JSON 文件");
  await picker.setInputFiles({
    name: "bad.json",
    mimeType: "application/json",
    buffer: Buffer.from("{}"),
  });
  await page
    .getByRole("button", { name: "导入文件", exact: true })
    .last()
    .click();
  await expect(page.getByRole("main").getByRole("alert")).toContainText(
    "posts 数组",
  );
  expect(calls.some((c) => c.path === "/import")).toBe(false);
  await picker.setInputFiles({
    name: "archive.json",
    mimeType: "application/json",
    buffer: Buffer.from(JSON.stringify({ posts: [first] })),
  });
  await page
    .getByRole("button", { name: "导入文件", exact: true })
    .last()
    .click();
  await expect(
    page.getByRole("status").filter({ hasText: "文件已导入" }),
  ).toBeVisible();
  await page.getByRole("button", { name: "账号来源" }).click();
  await page.getByLabel("X 用户名").fill("@lin");
  await page.getByRole("button", { name: "添加账号" }).click();
  await expect(
    page.getByRole("main").getByRole("list").getByText("@lin"),
  ).toBeVisible();
  await page.getByRole("button", { name: "帖子链接" }).click();
  await page.getByLabel("X 帖子链接").fill("https://x.com/lin/status/100");
  await page.getByRole("button", { name: "保存帖子" }).click();
  await expect(page.getByText("连接失败")).toBeVisible();
  await page.getByRole("button", { name: "重试", exact: true }).click();
  await expect(page.getByText("排队中")).toBeVisible();
});

test("服务不可用时显示错误，重试后恢复", async ({ page }) => {
  await archive(page);
  await page.route(
    "**/api/feed",
    (route) => route.fulfill({ status: 502, body: "Bad Gateway" }),
    { times: 1 },
  );
  await page.goto("/");
  await expect(page.getByRole("main").getByRole("alert")).toContainText(
    "归档服务暂时无法连接",
  );
  await page.getByRole("main").getByRole("button", { name: "重试" }).click();
  await expect(page.getByRole("article")).toHaveCount(2);
});

test("官方收藏原文保留长 ID；重复组跨组选择并确认删除", async ({ page }) => {
  const { calls } = await archive(page);
  const source =
    'window.YTD.like.part0 = [{"like":{"tweetId":"1888888888888888888"}}]';
  await page.route("**/api/import-collection", async (route) => {
    expect(route.request().postDataJSON()).toEqual({
      text: source,
      enrich: false,
    });
    await route.fulfill({ json: { saved: 1, excluded: 0 } });
  });
  let deleted = null;
  await page.route("**/api/organize", async (route) =>
    route.fulfill({
      json: {
        duplicates: deleted
          ? []
          : [
              {
                sha: "a".repeat(64),
                references: 2,
                bytes: 10,
                posts: [first, second],
              },
            ],
        exclusions: deleted
          ? [{ id: "100", excludedAt: "2025-01-01T00:00:00Z" }]
          : [],
        rules: [],
      },
    }),
  );
  await page.route("**/api/organize/delete", async (route) => {
    deleted = route.request().postDataJSON();
    await route.fulfill({ json: { ok: true } });
  });
  await page.goto("/manage");
  await page.getByRole("button", { name: "官方收藏文件" }).click();
  await page
    .getByLabel("选择收藏文件")
    .setInputFiles({
      name: "like.js",
      mimeType: "text/javascript",
      buffer: Buffer.from(source),
    });
  await page.getByRole("button", { name: "导入收藏" }).click();
  await expect(page.getByText("已保存 1 条收藏记录。")).toBeVisible();
  await page.getByText("整理归档", { exact: true }).click();
  await page.getByRole("checkbox", { name: first.text }).check();
  await page.getByRole("button", { name: "删除所选帖子（1）" }).click();
  expect(deleted).toBeNull();
  await page.getByRole("button", { name: "确认删除所选帖子" }).click();
  await expect(page.getByText("帖子 100", { exact: true })).toBeVisible();
  expect(deleted).toEqual({ ids: ["100"] });
  expect(calls.some((c) => c.path === "/import")).toBe(false);
});

test("图片过滤只提交媒体 ID，已有图片继续展示", async ({ page }) => {
  await archive(page);
  let sent = false;
  await page.route("**/api/media/im1/block", async (r) => {
    expect(r.request().postDataJSON()).toEqual({});
    sent = true;
    await r.fulfill({ json: { ok: true } });
  });
  await page.goto("/media");
  await page.getByRole("button", { name: "查看图片 1" }).click();
  await page.getByRole("button", { name: "今后跳过此作者的相同图片" }).click();
  await expect(
    page.getByRole("status").filter({ hasText: "已设置" }),
  ).toBeVisible();
  expect(sent).toBe(true);
  await expect(
    page.getByRole("dialog").getByRole("img", { name: "横线笔记" }),
  ).toBeVisible();
});
