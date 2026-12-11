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
    if (path === "/accounts/a1/exports") return ok({ export: null });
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
  await expect(page.getByRole("button", { name: "设置" })).toBeVisible();
  expect(
    await page.evaluate(
      () => document.documentElement.scrollWidth <= innerWidth,
    ),
  ).toBe(true);
  await page.screenshot({ path: info.outputPath("empty-mobile.png") });
  await page.getByRole("button", { name: "设置" }).click();
  const menu = page.getByRole("dialog", { name: "设置" });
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
    .getByRole("navigation", { name: "归档集合" })
    .getByRole("link", { name: "书签" })
    .click();
  await expect(page.getByRole("article")).toHaveCount(1);
  await page.getByRole("button", { name: "移除书签" }).click();
  await expect(page.getByRole("heading", { name: "还没有书签" })).toBeVisible();
  await page
    .getByRole("navigation")
    .getByRole("link", { name: "喜欢" })
    .click();
  await page
    .getByRole("article")
    .getByRole("button", { name: "林清的作者资料" })
    .click();
  await page
    .getByRole("dialog", { name: "作者资料" })
    .getByRole("link", { name: "作者主页" })
    .click();
  await expect(page.getByRole("heading", { name: "林清" })).toBeVisible();
  await expect
    .poll(() => calls.some((c) => c.params.owner === "a1"))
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
  await page.locator("#versions summary").click();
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
  await page.getByLabel("选择收藏文件").setInputFiles({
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

test("首页记住标签，分享面板复制本地链接并切换书签", async ({
  page,
  context,
}) => {
  await archive(page);
  await context.grantPermissions(["clipboard-read", "clipboard-write"]);
  await page.goto("/");
  await page.getByRole("link", { name: "媒体", exact: true }).click();
  await expect(page.getByRole("article")).toHaveCount(1);
  await page.goto("/");
  await expect(
    page.getByRole("link", { name: "媒体", exact: true }),
  ).toHaveAttribute("aria-current", "page");
  await expect(page.getByRole("heading", { name: "馆藏概览" })).toHaveCount(0);
  await page
    .getByRole("article")
    .getByRole("button", { name: "分享帖子" })
    .click();
  const share = page.getByRole("dialog", { name: "分享帖子" });
  await share.getByRole("button", { name: "复制本地链接" }).click();
  await expect(share.getByRole("status")).toHaveText("本地链接已复制。");
  expect(await page.evaluate(() => navigator.clipboard.readText())).toBe(
    new URL("/posts/100", page.url()).href,
  );
  await share.getByRole("button", { name: "保存到书签" }).click();
  await expect(share).not.toBeVisible();
  await expect(
    page.getByRole("article").getByRole("button", { name: "移除书签" }),
  ).toHaveAttribute("aria-pressed", "true");
  await page.getByRole("link", { name: "全部帖子", exact: true }).click();
  await page.goto("/");
  await expect(page.getByRole("article")).toHaveCount(2);
});

test("打开第二页帖子空白处再返回，恢复准确滚动位置及分页", async ({ page }) => {
  await archive(page);
  const rows = Array.from({ length: 40 }, (_, i) => ({
    ...first,
    media: [],
    id: String(1000 + i),
    text: "阅读记录 " + i,
  }));
  await page.route("**/api/feed*", (route) => {
    const after = new URL(route.request().url()).searchParams.has("cursor");
    return route.fulfill({
      json: {
        posts: after
          ? [{ ...first, media: [] }, ...rows.slice(24)]
          : rows.slice(0, 24),
        nextCursor: after ? null : "next",
      },
    });
  });
  await page.goto("/");
  await page.getByRole("button", { name: "加载更多" }).click();
  const entry = page.getByRole("article").filter({ hasText: "夏日阅读笔记" });
  await entry.evaluate((el) => el.scrollIntoView({ block: "center" }));
  const before = await page.evaluate(() => window.scrollY);
  expect(before).toBeGreaterThan(1500);
  await entry.click({ position: { x: 5, y: 20 } });
  await expect(page).toHaveURL(/\/posts\/100$/);
  await page.getByRole("link", { name: "返回时间线" }).click();
  await expect(entry).toBeVisible();
  await expect(page.getByRole("article")).toHaveCount(41);
  await expect.poll(() => page.evaluate(() => window.scrollY)).toBe(before);
});

test("触屏滑动媒体，离线图标和未知作者保持可读", async ({ page }) => {
  await archive(page);
  const external = [];
  page.on("request", (r) => {
    if (new URL(r.url()).hostname !== "127.0.0.1") external.push(r.url());
  });
  await page.setViewportSize({ width: 390, height: 844 });
  await page.route("**/api/feed*", (r) =>
    r.fulfill({
      json: {
        posts: [
          { ...first, author: { id: null, handle: null, name: "作者未知" } },
        ],
        nextCursor: null,
      },
    }),
  );
  await page.goto("/");
  await expect(page.getByRole("article").getByText("作者未知")).toBeVisible();
  expect(
    await page.getByRole("article").locator('a[href*="/authors"]').count(),
  ).toBe(0);
  await expect(
    page.getByRole("button", { name: "设置" }).locator("svg path").first(),
  ).toBeAttached();
  await page.getByRole("button", { name: "查看图片 1" }).click();
  const panel = page.getByRole("dialog", { name: "媒体查看器" });
  const cdp = await page.context().newCDPSession(page);
  await cdp.send("Emulation.setTouchEmulationEnabled", {
    enabled: true,
    maxTouchPoints: 1,
  });
  await cdp.send("Input.dispatchTouchEvent", {
    type: "touchStart",
    touchPoints: [{ x: 300, y: 360 }],
  });
  await cdp.send("Input.dispatchTouchEvent", {
    type: "touchMove",
    touchPoints: [{ x: 180, y: 360 }],
  });
  await cdp.send("Input.dispatchTouchEvent", {
    type: "touchMove",
    touchPoints: [{ x: 60, y: 362 }],
  });
  await cdp.send("Input.dispatchTouchEvent", {
    type: "touchEnd",
    touchPoints: [],
  });
  await expect(panel.getByText("视频　2 / 3")).toBeVisible();
  expect(external).toEqual([]);
});

test("桌面与手机时间线在有内容时维持正文对齐", async ({ page }, info) => {
  await archive(page);
  const diary = { id: "a2", handle: "fieldnotes", name: "野外笔记" };
  const texts = [
    "走过河岸时看见水鸟停在旧木桩上。回家翻了图鉴，才认出那是普通鸬鹚。",
    "读书会整理了上周提到的三本书。下次见面前，把最喜欢的一段留在笔记里。",
    "今天修好了那盏旧台灯。拆开才发现，开关旁边藏着一张维修日期的小贴纸。",
    "把旅行时录下的雨声重新听了一遍。城市的声音和记忆里有些不一样。",
    "几点随想，留到周末接着读。",
  ];
  const rows = texts.map((text, i) => ({
    ...first,
    id: String(300 + i),
    text,
    media: [],
    author: i % 2 ? diary : author,
    liked: i === 1,
    bookmarked: i === 2,
    kind: i === 2 ? "repost" : "original",
    owner: diary,
  }));
  await page.route("**/api/feed*", (r) =>
    r.fulfill({ json: { posts: rows, nextCursor: null } }),
  );
  await page.route("**/api/accounts", (r) =>
    r.fulfill({ json: { accounts: [author, diary] } }),
  );
  await page.goto("/");
  await expect(page.getByRole("article")).toHaveCount(5);
  const box = await page.locator("main").boundingBox();
  expect(box.width).toBe(598);
  await page.screenshot({ path: info.outputPath("populated-desktop.png") });
  await page.setViewportSize({ width: 390, height: 844 });
  await expect(
    page.getByRole("navigation", { name: "归档集合" }),
  ).toBeVisible();
  expect(
    await page.evaluate(
      () => document.documentElement.scrollWidth <= innerWidth,
    ),
  ).toBe(true);
  await page.screenshot({ path: info.outputPath("populated-mobile.png") });
});

test("固定上游布局、主题持久化、统计、真实结果总数与排序", async ({
  page,
}, info) => {
  await archive(page);
  await page.route("**/api/feed*", (r) => {
    const oldest =
      new URL(r.request().url()).searchParams.get("sort") === "oldest";
    const recent = {
      ...first,
      createdAt: new Date(Date.now() - 125000).toISOString(),
      media: [],
    };
    return r.fulfill({
      json: {
        total: 87,
        posts: oldest ? [second, recent] : [recent, second],
        nextCursor: "p2",
      },
    });
  });
  await page.goto("/");
  await expect(
    page.getByRole("status").filter({ hasText: "87 条结果" }),
  ).toBeVisible();
  await expect(
    page.getByRole("article").first().getByText("2 分钟前"),
  ).toBeVisible();
  const geometry = async () =>
    page.evaluate(() => {
      const rect = (selector) => {
        const r = document.querySelector(selector).getBoundingClientRect();
        return [r.x, r.y, r.width, r.height];
      };
      return {
        title: rect("header > div"),
        search: rect("form[role=search]"),
        first: rect("article"),
      };
    });
  let positions = await geometry();
  expect(positions.title).toEqual([421, 0, 598, 56]);
  expect(positions.search).toEqual([437, 122, 566, 44]);
  expect(positions.first.slice(0, 3)).toEqual([421, 215, 598]);
  await page.getByRole("combobox", { name: "排列顺序" }).selectOption("oldest");
  await expect(page.getByRole("article").first()).toContainText(second.text);
  await page.getByRole("button", { name: "归档统计" }).click();
  const summary = page.getByRole("dialog", { name: "归档统计" });
  await expect(summary).toContainText("已校验媒体");
  await page.keyboard.press("Escape");
  await expect(summary).not.toBeVisible();
  await page.getByRole("button", { name: "设置" }).click();
  await page.getByRole("button", { name: "经典深色" }).click();
  await page.getByRole("button", { name: "关闭设置" }).click();
  await page.reload();
  await expect(page.locator("html")).toHaveAttribute("data-theme", "dark");
  await expect(page.getByRole("article").first()).toBeVisible();
  await page.setViewportSize({ width: 390, height: 844 });
  positions = await geometry();
  expect(positions.title).toEqual([0, 0, 390, 56]);
  expect(positions.search).toEqual([16, 122, 358, 44]);
  expect(positions.first.slice(0, 3)).toEqual([0, 219, 390]);
  await page.screenshot({ path: info.outputPath("archive-dark-mobile.png") });
});

test("作者离线包排队、轮询、刷新恢复和撤销后的下载检查", async ({ page }) => {
  await archive(page);
  const id = "278ecb3d-3485-451e-bc8e-b09ed66aec3e";
  let stage = null,
    polls = 0,
    submissions = 0,
    downloads = 0;
  const summary = () => ({
    id,
    accountId: "a1",
    state: stage,
    events: 2,
    missingAttachments: 0,
    expiresAt: new Date(Date.now() + 3600000).toISOString(),
  });
  await page.route("**/api/accounts/a1/exports", async (r) => {
    if (r.request().method() === "POST") {
      submissions++;
      stage = "queued";
      return r.fulfill({ status: 202, json: summary() });
    }
    return r.fulfill({ json: { export: stage ? summary() : null } });
  });
  await page.route("**/api/exports/" + id, async (r) => {
    polls++;
    if (stage === "queued") stage = "running";
    else if (stage === "running") stage = "succeeded";
    return r.fulfill({ json: summary() });
  });
  await page.route("**/api/exports/" + id + "/file", async (r) => {
    downloads++;
    return r.fulfill({
      body: "PK",
      headers: {
        "Content-Type": "application/zip",
        "Content-Disposition": 'attachment; filename="archive-a1.zip"',
      },
    });
  });
  await page.goto("/authors/a1");
  const region = page.getByRole("region", { name: "作者离线阅读包" });
  await region.getByRole("button", { name: "生成离线包" }).click();
  await expect(region.getByRole("status")).toHaveText("离线包已排队");
  await expect(
    region.getByRole("button", { name: "生成离线包" }),
  ).toBeDisabled();
  await expect(region.getByRole("status")).toHaveText("正在生成离线包");
  await page.reload();
  await expect(region.getByRole("link", { name: "下载 ZIP" })).toBeVisible();
  await Promise.all([
    page.waitForEvent("download"),
    region.getByRole("link", { name: "下载 ZIP" }).click(),
  ]);
  expect(downloads).toBe(1);
  expect(submissions).toBe(1);
  expect(polls).toBeGreaterThanOrEqual(3);
  stage = "revoked";
  await region.getByRole("link", { name: "下载 ZIP" }).click();
  await expect(region.getByRole("status")).toHaveText(
    "包中有帖子已删除，下载已撤销",
  );
  await expect(region.getByRole("link", { name: "下载 ZIP" })).toHaveCount(0);
  expect(downloads).toBe(1);
});
