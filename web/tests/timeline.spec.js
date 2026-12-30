import { expect, test } from "./reader-fixture";

const author = { id: "7", name: "读书人", handle: "reader", bio: "周末读书" };
const original = {
  id: "100",
  author,
  text: "第一章，开始阅读",
  media: [],
  createdAt: "2024-04-01T13:05:00Z",
  kind: "original",
};
const note = {
  ...original,
  id: "200",
  text: "@reader #reading\n" + "正文".repeat(180) + "末尾",
  quoteId: original.id,
};
test.beforeEach(async ({ page }) => {
  await page.route("**/api/**", async (route) => {
    const { pathname } = new URL(route.request().url());
    if (pathname === "/api/status")
      return route.fulfill({
        json: {
          posts: 2,
          accounts: 1,
          targets: [],
          jobs: [],
          discoveredMedia: 0,
          verifiedMedia: 0,
        },
      });
    if (pathname === "/api/accounts")
      return route.fulfill({ json: { accounts: [author] } });
    if (pathname === "/api/feed")
      return route.fulfill({
        json: { posts: [note], nextCursor: null, total: 1 },
      });
    if (pathname === "/api/posts/100")
      return route.fulfill({
        json: { post: original, replies: [], versions: [] },
      });
    if (pathname === "/api/posts/200")
      return route.fulfill({
        json: {
          post: { ...note, quoteId: null, replyTo: "100" },
          replies: [],
          versions: [],
        },
      });
    return route.fulfill({ status: 404, json: { message: "本地无记录" } });
  });
});

test("时间线能原地展开长文，提及、话题与引用均指向本地", async ({ page }) => {
  await page.goto("/");
  const article = page.getByRole("article");
  await expect(
    article.locator('a[href="/search?author=reader"]').filter({hasText:"@reader"}).first(),
  ).toHaveAttribute("href", "/search?author=reader");
  await expect(article.getByRole("link", { name: "#reading" })).toHaveAttribute(
    "href",
    "/search?q=%23reading",
  );
  await expect(article).not.toContainText("末尾");
  await article.getByRole("button", { name: "显示更多" }).click();
  await expect(article).toContainText("末尾");
  await expect(page).toHaveURL(/\/$/);
  await article.getByText(original.text).click();
  await expect(page).toHaveURL(/\/posts\/100$/);
});

test("跨页引用使用内嵌预览，卡片按原站尺寸显示，不读取整条对话", async ({
  page,
}) => {
  const requests = [];
  page.on("request", (r) => {
    if (new URL(r.url()).pathname.startsWith("/api/posts/"))
      requests.push(r.url());
  });
  await page.route("**/api/feed*", (r) =>
    r.fulfill({
      json: {
        posts: [
          { ...note, quote: original, replyTo: "100", parentAuthor: author },
          {
            ...note,
            id: "203",
            quoteId: "999",
            quote: null,
            text: "未归档引用",
          },
        ],
        nextCursor: null,
      },
    }),
  );
  await page.goto("/");
  const q = page.getByRole("link", { name: "查看引用的帖子" });
  await expect(q).toHaveCount(1);
  await expect(q).toContainText(original.text);
  await expect(q).toHaveCSS("padding", "12px");
  await expect(q.locator("span[aria-hidden=true]").first()).toHaveCSS(
    "width",
    "24px",
  );
  await expect(q.locator("..")).toHaveCSS("border-radius", "16px");
  await expect(page.getByText("引用的帖子不可用")).toBeVisible();
  await expect(
    page.getByRole("link", { name: /回复.*@reader/ }),
  ).toHaveAttribute("href", "/posts/100");
  expect(requests).toEqual([]);
  await q.click();
  await expect(page).toHaveURL(/\/posts\/100$/);
});

test("帖子详情呈现上一条消息和未折叠的回复正文", async ({ page }) => {
  await page.goto("/posts/200");
  await expect(page.getByText(original.text)).toBeVisible();
  await expect(page.getByText(/正文.*末尾/)).toBeVisible();
  await expect(page.getByRole("button", { name: "显示更多" })).toHaveCount(0);
});

test("长上文下优先定位目标回复，向上仍可阅读原帖", async ({ page }) => {
  await page.route("**/api/posts/200", (r) =>
    r.fulfill({
      json: {
        post: { ...original, id: "200", text: "目标回复", replyTo: "100" },
        parent: { ...original, text: "原帖内容\n".repeat(16) },
        quote: null,
        replies: [],
        versions: [],
      },
    }),
  );
  await page.goto("/posts/200");
  const focus = page.locator("#focused-post");
  await expect(focus).toContainText("目标回复");
  await expect
    .poll(async () => Math.round((await focus.boundingBox()).y))
    .toBe(53);
  await page.mouse.wheel(0, -600);
  await expect(page.getByText(/原帖内容/)).toBeInViewport();
});

test("作者悬停、操作菜单和 Escape 都留在原帖，标记写入失败恢复原状态", async ({
  page,
}) => {
  await page.goto("/");
  const post = page.getByRole("article");
  const authorButton = post.getByRole("link", { name: "读书人", exact:true });
  await authorButton.hover();
  await expect(page.getByRole("dialog", { name: "作者资料" })).toBeVisible();
  await page.keyboard.press("Escape");
  await expect(page.getByRole("dialog", { name: "作者资料" })).toBeHidden();
  const menu = post.getByRole("button", { name: "更多帖子操作" });
  await menu.click();
  await expect(page.getByRole("dialog", { name: "帖子操作" })).toBeVisible();
  await page.keyboard.press("Escape");
  await expect(menu).toBeFocused();
  const like = post.getByRole("button", { name: "喜欢这条帖子" });
  await like.click();
  await expect(post.getByRole("alert")).toContainText("本地无记录");
  await expect(like).toHaveAttribute("aria-pressed", "false");
  await expect(page).toHaveURL(/\/$/);
});

test("首页分页、更新检查和延后统计都只查主动归档的范围，返回时复用总数", async ({ page }) => {
  let release;
  const blocked = new Promise((resolve) => (release = resolve));
  const calls = [];
  await page.route("**/api/feed*", async (route) => {
    const { searchParams: q } = new URL(route.request().url());
    calls.push(Object.fromEntries(q));
    if (q.has("countOnly")) {
      await blocked;
      return route.fulfill({ json: { total: 42 } });
    }
    if (q.has("checkHead")) return route.fulfill({ json: { unchanged: true } });
    if (q.has("cursor")) return route.fulfill({ json: { posts: [note] } });
    return route.fulfill({ json: { posts: [original], nextCursor: "more", total: null } });
  });
  await page.route("**/api/posts/100/marks", (route) => route.fulfill({ json: { ok: true } }));
  await page.goto("/?kind=reply");
  await expect(page.getByText(original.text, { exact: true })).toBeVisible();
  await expect.poll(() => calls.filter((q) => q.countOnly).length).toBe(1);
  // Saving a like updates the cached page object, not its membership.
  const saved = page.waitForResponse("**/api/posts/100/marks");
  await page.getByRole("button", { name: "喜欢这条帖子" }).click();
  await saved;
  await expect(page.getByRole("button", { name: "取消喜欢" })).toBeVisible();
  release();
  await expect(page.getByRole("status").filter({ hasText: "42 条结果" })).toBeVisible();
  await page.getByRole("button", { name: "加载更多" }).click();
  await expect(page.locator('[data-post-id="200"]')).toBeVisible();
  await page.getByText(original.text, { exact: true }).first().click();
  await expect(page.locator("#focused-post")).toBeVisible();
  await page.goBack();
  await expect(page.getByRole("status").filter({ hasText: "42 条结果" })).toBeVisible();
  await expect.poll(() => calls.some((q) => q.checkHead)).toBe(true);
  expect(calls.every((q) => q.home === "1" && q.includeTotal === "0")).toBe(true);
  expect(calls.filter((q) => q.countOnly)).toHaveLength(1);
  expect(calls.some((q) => q.cursor === "more")).toBe(true);
});

test("首页原帖筛选可清除，最近归档排序保留全部内容", async ({ page }) => {
  await page.goto("/?kind=original");
  await page.getByRole("button", { name: "筛选条件" }).click();
  await page
    .getByRole("dialog", { name: "筛选条件" })
    .getByRole("button", { name: "清除筛选" })
    .click();
  await expect(page).toHaveURL(/[?&]kind=all(&|$)/);
  const archived = page.waitForRequest((request) => {
    const url = new URL(request.url());
    return (
      url.pathname === "/api/feed" &&
      url.searchParams.get("sort") === "archived"
    );
  });
  await page.getByRole("button", { name: "筛选条件" }).click();
  const dialog = page.getByRole("dialog", { name: "筛选条件" });
  await dialog
    .getByRole("combobox", { name: "排列顺序" })
    .selectOption("archived");
  await dialog.getByRole("button", { name: "应用筛选" }).click();
  const query = new URL((await archived).url()).searchParams;
  expect(query.get("kind")).toBeNull();
  expect(query.get("home")).toBe("1");
  expect(query.get("includeTotal")).toBe("0");
  await expect(page).toHaveURL(/[?&]kind=all(&|$)/);
});
test("受限回复在详情和媒体预览中只显示不可点击的提示", async ({ page }) => {
  const requests = [];
  page.on("request", (request) => {
    if (new URL(request.url()).pathname.startsWith("/api/posts/20"))
      requests.push(request.url());
  });
  await page.route("**/api/posts/100", (route) =>
    route.fulfill({
      json: {
        post: {
          ...original,
          media: [{ id: "11", kind: "image", url: "/api/media/11" }],
        },
        replies: ["protected", "deleted", "suspended", "unavailable"].map(
          (unavailable, index) => ({
            id: String(201 + index),
            depth: 1,
            replyTo: "100",
            unavailable,
          }),
        ),
        versions: [],
      },
    }),
  );
  await page.route("**/api/media/11?viewer=1", (route) =>
    route.fulfill({
      contentType: "image/svg+xml",
      body: '<svg xmlns="http://www.w3.org/2000/svg" width="240" height="160"/>',
    }),
  );
  await page.goto("/posts/100");
  const replies = page.locator("#replies");
  for (const label of [
    "该帖子受保护",
    "该帖子已被删除",
    "该账号已停用",
    "该帖子暂不可用",
  ])
    await expect(replies.getByText(label)).toBeVisible();
  await expect(replies.locator("a, button, video, img")).toHaveCount(0);
  await page.getByRole("button", { name: "查看图片 1" }).first().click();
  const viewer = page.getByRole("dialog", { name: "媒体查看器" });
  await expect(viewer.getByText("该帖子受保护")).toBeVisible();
  await expect(viewer.getByText("该帖子暂不可用")).toBeVisible();
  await page.keyboard.press("Escape");
  await page.setViewportSize({ width: 390, height: 844 });
  await page.reload();
  await expect(replies.getByText("该帖子暂不可用")).toBeVisible();
  expect(
    await page.evaluate(() => document.body.scrollWidth),
  ).toBeLessThanOrEqual(390);
  expect(requests).toEqual([]);
});

test("普通回复和可能的垃圾信息独立翻页，展开只读一次，收起不丢进度", async ({ page }) => {
  const cursors = [];
  const reply = (id, text, parent = "100") => ({
    ...original, id, text, replyTo: parent, parentAuthor: author, kind: "reply",
  });
  await page.route("**/api/posts/100*", async (route) => {
    const cursor = new URL(route.request().url()).searchParams.get("replyCursor");
    if (cursor) cursors.push(cursor);
    const data = {
      next: { replies: [reply("202", "第二页正常回复")], replyCursor: null },
      folded: {
        replies: [
          { ...reply("203", "@reader 第一条折叠回复"), replyVisibility: "probable_spam" },
          reply("204", "保留跟帖", "203"),
        ],
        replyCursor: "more",
      },
      more: { replies: [reply("205", "另一页折叠回复")], replyCursor: null },
    };
    return route.fulfill({
      json: cursor ? data[cursor] : {
        post: original, versions: [], replies: [reply("201", "排第一的回复")],
        replyCursor: "next", foldedReplyCount: 3, foldedReplyCursor: "folded",
      },
    });
  });
  await page.setViewportSize({ width: 390, height: 844 });
  await page.goto("/posts/100");
  const replies = page.locator("#replies");
  const toggle = replies.getByRole("button", { name: /可能的垃圾信息/ });
  await expect(toggle).toHaveAttribute("aria-expanded", "false");
  await expect(replies.getByText("排第一的回复")).toBeVisible();
  await expect(replies.getByText("第一条折叠回复")).toHaveCount(0);
  expect(cursors).toEqual([]);
  await replies.getByRole("button", { name: "加载更多回复", exact: true }).click();
  await expect(replies.getByText("第二页正常回复")).toBeVisible();
  expect(cursors).toEqual(["next"]);
  await toggle.click();
  await expect(toggle).toHaveAttribute("aria-expanded", "true");
  await expect(replies.getByText("第一条折叠回复", { exact: true })).toBeVisible();
  await expect(replies.getByText("保留跟帖")).toBeVisible();
  await replies.getByRole("button", { name: "加载更多折叠回复" }).click();
  await expect(replies.getByText("另一页折叠回复")).toBeVisible();
  await toggle.click();
  await expect(replies.getByText("第一条折叠回复")).toHaveCount(0);
  await toggle.click();
  await expect(replies.getByText("另一页折叠回复")).toBeVisible();
  expect(cursors).toEqual(["next", "folded", "more"]);
  expect(await page.evaluate(() => document.body.scrollWidth)).toBeLessThanOrEqual(390);
});

test("预览侧栏只在用户展开时加载标记回复，失败可重试", async ({ page }) => {
  let calls = 0;
  await page.route("**/api/posts/100*", (route) => {
    if (route.request().url().includes("replyCursor=")) {
      if (++calls === 1) return route.fulfill({ status: 503, json: { error: "暂时不可用" } });
      return route.fulfill({ json: {
        replies: [{ ...original, id: "211", replyTo: "100", text: "@reader 仅展开后可见", replyVisibility: "probable_spam" }],
        replyCursor: null,
      } });
    }
    return route.fulfill({ json: {
      post: { ...original, media: [{ id: "11", kind: "image", url: "/api/media/11" }] },
      replies: [], foldedReplyCount: 1, foldedReplyCursor: "start", versions: [],
    } });
  });
  await page.route("**/api/media/11?viewer=1", (route) =>
    route.fulfill({ contentType: "image/svg+xml",
      body: '<svg xmlns="http://www.w3.org/2000/svg" width="240" height="160"/>' }),
  );
  await page.goto("/posts/100");
  await page.getByRole("button", { name: "查看图片 1" }).first().click();
  const side = page.getByRole("complementary", { name: "帖子和回复" });
  const toggle = side.getByRole("button", { name: /可能的垃圾信息/ });
  await expect(toggle).toBeVisible();
  await expect(side.getByText("暂无已归档回复")).toHaveCount(0);
  expect(calls).toBe(0);
  await toggle.click();
  await side.getByRole("button", { name: "重试" }).click();
  await expect(side.getByText("仅展开后可见", { exact: true })).toBeVisible();
  await toggle.click();
  await expect(side.getByText("仅展开后可见")).toHaveCount(0);
  expect(calls).toBe(2);
});

test("从回复返回时有新回复，先保留已翻页的内容，接受提示后才换页", async ({ page }) => {
  let reads = 0;
  const reply = (id, text) => ({
    ...original, id, text, replyTo: "100", parentAuthor: author, kind: "reply",
  });
  await page.route("**/api/posts/100*", async (route) => {
    if (route.request().url().includes("replyCursor="))
      return route.fulfill({ json: { replies: [reply("200", "原先翻到这里")], replyCursor: null } });
    reads++;
    return route.fulfill({ json: {
      post: original, versions: [],
      replies: reads === 1 ? [reply("201", "早先回复")] : [reply("202", "刚归档的新回复")],
      replyCursor: reads === 1 ? "first" : "changed",
    }});
  });
  await page.goto("/posts/100");
  const list = page.locator("#replies");
  await list.getByRole("button", { name: "加载更多回复" }).click();
  await list.getByText("原先翻到这里").click();
  await expect(page).toHaveURL(/posts\/200/);
  await page.goBack();
  const notice = page.getByRole("button", { name: /显示 1 条回复/ });
  await expect(notice).toBeVisible();
  await expect(list.getByText("原先翻到这里")).toBeVisible({ timeout: 1500 });
  await expect(list.getByText("刚归档的新回复")).toHaveCount(0);
  await notice.click();
  await expect(list.getByText("刚归档的新回复")).toBeVisible();
  await expect(list.getByText("原先翻到这里")).toHaveCount(0);
});

test("续页遇到权限撤回时清除整帖内容", async ({ page }) => {
  await page.route("**/api/posts/100*", async (route) =>
    route.request().url().includes("replyCursor=")
      ? route.fulfill({ status: 403, json: { message: "当前账号无权访问" } })
      : route.fulfill({ json: {
          post: original, versions: [], replies: [], foldedReplyCount: 1, foldedReplyCursor: "first",
        } }),
  );
  await page.goto("/posts/100");
  const root = page.locator("#focused-post");
  await expect(root).toContainText(original.text);
  await page.getByRole("button", { name: /可能的垃圾信息/ }).click();
  await expect(root).toHaveCount(0);
  await expect(page.getByText(original.text)).toHaveCount(0);
});

test("多级回复保留父帖链接，历史版本展示文章与本地媒体", async ({ page }) => {
  const reply = {
    ...original,
    id: "201",
    replyTo: "100",
    text: "第一条评论",
    depth: 1,
  };
  const nested = {
    ...reply,
    id: "202",
    replyTo: "201",
    text: "嵌套回复内容",
    depth: 2,
  };
  await page.route("**/api/posts/100", (route) =>
    route.fulfill({
      json: {
        post: original,
        parent: null,
        quote: null,
        replies: [reply, nested],
        foldedReplyCursor: "first",
        foldedReplyCount: 1,
        versions: [
          {
            id: "v1",
            text: "旧版本",
            observedAt: "2024-03-28T12:00:00Z",
            article: "旧版文章内容",
            selected: false,
            media: [
              {
                id: "local",
                kind: "image",
                url: "/api/media/local",
                alt: "旧图",
              },
            ],
          },
        ],
      },
    }),
  );
  await page.goto("/posts/100");
  const replies = page.locator("#replies");
  await expect(replies.getByRole("article")).toHaveCount(2);
  const direct = replies.getByRole("article").first();
  const child = replies.getByRole("article").last();
  await expect(direct.locator("a[aria-hidden=true]")).toHaveCount(0);
  await expect(child.locator("a[aria-hidden=true]")).toHaveCSS("width", "2px");
  await expect(direct.getByRole("link", { name: /回复.*@reader/ })).toHaveCSS(
    "width",
    "1px",
  );
  await expect(
    replies
      .getByRole("article")
      .last()
      .getByRole("link", { name: /回复.*@reader/ }),
  ).toHaveAttribute("href", "/posts/201");
  await expect(replies.getByRole("button", { name: /显示可能的垃圾信息/ })).toBeVisible();
  await expect(page.locator("#versions img, #versions video")).toHaveCount(0);
  await page.getByRole("link", { name: "查看帖子历史" }).first().click();
  const history = page.locator("#versions");
  await expect(history.getByText("旧版文章内容")).toBeVisible();
  await expect(
    history.getByRole("button", { name: "查看图片 1" }),
  ).toBeVisible();
});
