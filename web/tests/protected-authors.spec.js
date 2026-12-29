import { expect, test } from "./reader-fixture";
import { join } from "node:path";
import { clip } from "./clip";

const author = {
  id: "10",
  name: "青山与白云".repeat(5),
  handle: "mountain",
  protected: true,
  remoteState: "protected",
  count: 1,
};
const publicAuthor = {
  id: "20",
  name: "公开账号",
  handle: "open",
  protected: false,
  remoteState: "login_required",
};
const quoted = {
  author,
  id: "11",
  kind: "original",
  text: "归档的引用",
  media: [],
  createdAt: "2025-07-01T12:00:00Z",
};
const repost = {
  ...quoted,
  id: "22",
  text: "原作者",
  author: publicAuthor,
  owner: author,
  kind: "repost",
  quoteId: "11",
  quote: quoted,
};
const locks = '[role="img"][aria-label="受保护账号"]';

const shared = {
  ...quoted,
  id: "32",
  kind: "repost",
  owner: author,
  author: { ...publicAuthor, avatar: "/api/media/91" },
  text: "公开原帖的正文",
  eventAt: "2026-01-02T00:00:00Z",
  media: [
    { id: "99", kind: "image", width: 320, height: 250, url: "/api/media/99" },
  ],
};
const legacy = {
  ...shared,
  id: "33",
  author,
  repostAuthor: { name: null, handle: "earlier", avatar: null, id: null },
  text: "仅保存了用户名",
  media: [
    { id: "98", kind: "image", width: 320, height: 250, url: "/api/media/98" },
  ],
};
const withheld = {
  ...legacy,
  id: "34",
  repostAuthor: { name: null, handle: null, avatar: null, id: null },
  text: "原帖不可用，仅保留转推记录。",
  media: [],
};
const identified = {
  ...legacy,
  id: "35",
  repostAuthor: shared.author,
  repostCreatedAt: shared.createdAt,
  text: "已确认原作者的转帖",
  media: [],
};
const firstRepost = { ...shared, eventId: "71" };
const secondRepost = {
  ...shared,
  eventId: "9007199254740993",
  owner: { ...author, id: "21", name: "第二位转帖人", handle: "second" },
};

test("多人转帖共用原帖，站内详情保留所选转帖人，分享只复制原帖", async ({
  page,
  context,
}) => {
  const original = { ...shared, owner: publicAuthor, kind: "original", eventId: "73" };
  const posts = [firstRepost, secondRepost, original];
  const details = [];
  await page.route("**/api/feed*", (route) =>
    route.fulfill({ json: { posts, nextCursor: null } }),
  );
  await page.route("**/api/posts/32*", (route) => {
    const eventId = new URL(route.request().url()).searchParams.get("eventId");
    details.push(eventId);
    const post = posts.find((p) => p.eventId === eventId) ?? original;
    return route.fulfill({ json: { post, replies: [], versions: [] } });
  });
  await page.route("**/api/media/*", (route) =>
    route.fulfill({
      contentType: "image/svg+xml",
      body: '<svg xmlns="http://www.w3.org/2000/svg" width="20" height="20"/>',
    }),
  );
  await context.grantPermissions(["clipboard-read", "clipboard-write"]);
  await page.setViewportSize({ width: 1360, height: 940 });
  await page.goto("/?kind=all");
  const rows = page.locator('article[data-post-id="32"]');
  const second = rows.nth(1);
  const path = "/posts/32?eventId=" + secondRepost.eventId;
  await expect(rows).toHaveCount(3);
  await expect(second.getByText(secondRepost.owner.name)).toBeVisible();
  await expect(second.getByLabel("查看已归档回复")).toHaveAttribute(
    "href", path + "#replies",
  );
  await expect(rows.last().getByLabel("查看已归档回复")).toHaveAttribute(
    "href", "/posts/32#replies",
  );
  await second.getByRole("button", { name: "查看图片 1" }).click();
  const panel = page.getByLabel("帖子和回复");
  await expect(panel.getByText(secondRepost.owner.name)).toBeVisible();
  await expect.poll(() => details).toContain(secondRepost.eventId);
  await panel.getByLabel("打开帖子").click();
  await expect(page).toHaveURL(path);
  const focused = page.locator("#focused-post");
  await expect(focused.getByText(secondRepost.owner.name)).toBeVisible();
  await page.reload();
  await expect(focused.getByText(secondRepost.owner.name)).toBeVisible();
  await focused.getByRole("button", { name: "分享帖子" }).click();
  await page.getByRole("button", { name: "复制本地链接" }).click();
  await expect(page.getByText("本地链接已复制。")).toBeVisible();
  expect(await page.evaluate(() => navigator.clipboard.readText())).toBe(
    new URL("/posts/32", page.url()).href,
  );
  await page.keyboard.press("Escape");
  await page.goBack();
  await rows.first().getByText(shared.text).click();
  await expect(page).toHaveURL("/posts/32?eventId=71");
  await expect(focused.getByText(firstRepost.owner.name)).toBeVisible();
  await expect(focused.getByText(secondRepost.owner.name)).toHaveCount(0);
});

test("同一视频的两条转帖上下切换，转帖人和前往帖子链接同步", async ({ page }) => {
  const media = [{ ...shared.media[0], kind: "video" }];
  const posts = [firstRepost, secondRepost].map((post) => ({ ...post, media }));
  await page.setViewportSize({ width: 390, height: 844 });
  await page.route("**/api/feed*", (route) =>
    route.fulfill({ json: { posts, nextCursor: null } }),
  );
  await page.route("**/api/media/*", (route) =>
    route.fulfill({ contentType: "video/webm", body: clip }),
  );
  await page.goto("/?kind=repost");
  await page.locator("article video").first().hover();
  await page.getByRole("button", { name: "展开视频" }).first().click();
  const viewer = page.getByRole("dialog", { name: "媒体查看器" });
  await expect(viewer.getByText(firstRepost.owner.name)).toBeVisible();
  await page.keyboard.press("ArrowDown");
  await expect(viewer.getByText(secondRepost.owner.name)).toBeVisible();
  const path = "/posts/32?eventId=" + secondRepost.eventId;
  await expect(viewer.getByText(shared.text)).toHaveAttribute("href", path);
  await viewer.getByRole("button", { name: "播放设置" }).click();
  await expect(page.getByRole("link", { name: "前往帖子" })).toHaveAttribute(
    "href", path,
  );
  await page.getByRole("button", { name: "完成", exact: true }).click();
  // Closing settings restores focus to a player control. Arrow keys there
  // operate the control rather than moving to a different video.
  await viewer.focus();
  await page.keyboard.press("ArrowUp");
  await expect(viewer.getByText(firstRepost.owner.name)).toBeVisible();
});

for (const width of [390, 1440]) {
  test(
    "转帖仅在顶部显示转帖人，正文和媒体正确归属原作者 " + width,
    async ({ page }) => {
      await page.setViewportSize({ width, height: 840 });
      await page.route("**/api/media/*", (route) =>
        route.fulfill({
          contentType: "image/svg+xml",
          body: '<svg xmlns="http://www.w3.org/2000/svg" width="20" height="20"/>',
        }),
      );
      await page.route("**/api/feed*", (route) =>
        route.fulfill({
          json: {
            posts: [shared, legacy, withheld, identified],
            nextCursor: null,
          },
        }),
      );
      await page.route("**/api/posts/32*", (route) =>
        route.fulfill({
          json: { post: shared, replies: [], versions: [] },
        }),
      );
      await page.route("**/api/posts/33*", (route) =>
        route.fulfill({
          json: { post: legacy, replies: [], versions: [] },
        }),
      );
      await page.goto("/");
      const card = (id) => page.locator('article[data-post-id="' + id + '"]');
      for (const id of ["32", "33", "34", "35"]) {
        await expect(card(id).locator('a[href="/authors/10"]')).toContainText(
          "已转帖",
        );
        await expect(card(id).locator("header")).not.toContainText(author.name);
      }
      for (const id of ["32", "35"]) {
        const profile = card(id).getByLabel("查看作者主页");
        await expect(profile).toHaveAttribute("href", "/authors/20");
        await expect(profile.locator('img[src*="/api/media/91"]')).toHaveCount(1);
        await expect(card(id).locator("header")).toContainText(publicAuthor.name);
        await expect(card(id).locator("header")).toContainText("@open");
        await expect(card(id).locator("time")).toHaveAttribute(
          "datetime",
          shared.createdAt,
        );
      }
      const legacyHeader = card("33").locator("header");
      await expect(legacyHeader).not.toContainText("原帖作者");
      await expect(
        legacyHeader.getByText("@earlier", { exact: true }),
      ).toHaveCount(1);
      await expect(card("33").getByText("E", { exact: true })).toBeVisible();
      await expect(card("33").locator("time")).toHaveCount(0);
      await expect(card("34").locator("header")).toContainText(
        "原帖作者不可用",
      );
      await expect(card("34").getByText("?", { exact: true })).toBeVisible();
      for (const id of ["33", "34"]) {
        await expect(card(id).getByLabel("查看作者主页")).toHaveCount(0);
        await expect(
          card(id).getByRole("button", { name: /作者资料/ }),
        ).toHaveCount(0);
      }
      await card("32").getByRole("button", { name: "查看图片 1" }).click();
      const viewer = page.getByRole("dialog").filter({ hasText: shared.text });
      await expect(viewer.locator('a[href="/authors/10"]')).toContainText(
        "已转帖",
      );
      await expect(viewer.locator('a[href="/authors/20"]')).toContainText(
        "@open",
      );
      await expect(viewer.locator('img[src*="/api/media/91"]')).toHaveCount(1);
      await viewer.getByLabel("关闭媒体").click();
      await card("33").getByRole("button", { name: "查看图片 1" }).click();
      const older = page.getByRole("dialog").filter({ hasText: legacy.text });
      await expect(older.getByText("@earlier", { exact: true })).toBeVisible();
      await expect(older).not.toContainText("原帖作者");
      await expect(older.getByText("E", { exact: true })).toBeVisible();
      await expect(older.getByRole("link", { name: /earlier/ })).toHaveCount(0);
      await expect(older.locator('a[href="/authors/10"]')).toContainText(
        "已转帖",
      );
      await older.getByLabel("关闭媒体").click();
      await card("33").getByText(legacy.text).click();
      const focused = page.locator("#focused-post header");
      await expect(focused.getByText("@earlier", { exact: true })).toBeVisible();
      await expect(focused).not.toContainText("原帖作者");
      await page.goBack();
      await card("32").getByText(shared.text).click();
      await expect(page).toHaveURL(/\/posts\/32$/);
      await expect(page.locator("#focused-post header")).toContainText("@open");
      await expect(
        page.locator('#focused-post a[href="/authors/10"]'),
      ).toContainText("已转帖");
    },
  );
}

test("离线读本的作者和转帖人沿用同一受保护标记", async ({ page }) => {
  await page.setContent(`
    <h1 id="title"></h1>
    <input id="query"/><select id="collection"></select>
    <div id="feed"></div><span id="count"></span><a id="back"></a><button id="more"></button>
  `);
  await page.evaluate(
    (rows) => {
      window.archiveEvents = rows;
      window.archiveTitle = "离线作者";
    },
    [quoted, repost, legacy, withheld, identified],
  );
  await page.addScriptTag({
    path: join(__dirname, "../offline/reader.js"),
  });
  await expect(
    page.locator("article header").first().locator(locks),
  ).toHaveCount(1);
  await expect(
    page.locator("article header").nth(1).locator(locks),
  ).toHaveCount(0);
  await expect(page.locator("article").nth(1).locator(locks)).toHaveCount(1);
  const legacyHeader = page.locator("article header").nth(2);
  await expect(legacyHeader).not.toContainText("原帖作者");
  await expect(
    legacyHeader.getByText("@earlier", { exact: true }),
  ).toHaveCount(1);
  await expect(legacyHeader.getByText("E", { exact: true })).toBeVisible();
  await expect(page.locator("article header").nth(3)).toContainText(
    "原帖作者不可用",
  );
  await expect(
    page.locator("article header").nth(3).locator(locks),
  ).toHaveCount(0);
  await expect(page.locator("article header").nth(4)).toContainText(
    publicAuthor.name + " @open",
  );
});

test.beforeEach(async ({ page }) => {
  await page.route("**/api/**", (route) => {
    const path = new URL(route.request().url()).pathname;
    const result = {
      "/api/status": {
        targets: [],
        jobs: [],
        posts: 2,
        accounts: 2,
        verifiedMedia: 0,
        discoveredMedia: 0,
      },
      "/api/accounts": { accounts: [author, publicAuthor] },
      "/api/accounts/10": { account: author },
      "/api/accounts/10/exports": { export: null },
      "/api/feed": { posts: [quoted, repost], nextCursor: null, total: 2 },
      "/api/posts/11": { post: quoted, replies: [], versions: [] },
    }[path];
    return route.fulfill(result ? { json: result } : { status: 404 });
  });
});

for (const width of [360, 1440]) {
  test(
    "姓名旁显示受保护标记，普通账号没有标记，宽度 " + width,
    async ({ page }) => {
      await page.setViewportSize({ width, height: 820 });
      await page.goto("/authors");
      const main = page.getByRole("main");
      const locked = main.locator('a[href="/authors/10"]').first();
      await expect(locked.locator(locks)).toBeVisible();
      const open = main.locator('a[href="/authors/20"]').first();
      await expect(open).toBeVisible();
      await expect(open.locator(locks)).toHaveCount(0);
      await expect(main.getByText("原账号已设为私密")).toHaveCount(0);
      await page.goto("/authors/10");
      await expect(main.locator("h1").locator(locks)).toBeVisible();
      const original = main.locator("article").first();
      const button = original.getByRole("link", { name: /受保护账号/ }).first();
      await expect(button).toHaveAccessibleName(/受保护账号/);
      const icon = button.locator(locks);
      await expect(icon.locator("svg")).toBeVisible();
      const bounds = await button.boundingBox();
      const badge = await icon.boundingBox();
      expect(badge.x + badge.width).toBeLessThanOrEqual(
        bounds.x + bounds.width + 1,
      );
      const reposted = main.locator("article").nth(1);
      await expect(
        reposted.locator('a[href="/authors/10"]').locator(locks),
      ).toBeVisible();
      await expect(
        reposted.getByLabel("查看引用的帖子").locator(locks),
      ).toBeVisible();
      await expect(
        reposted.getByRole("link", {name:"公开账号",exact:true}).locator(locks),
      ).toHaveCount(0);
      await expect(reposted.getByRole("link", {name:"公开账号",exact:true})).toBeVisible();
      await button.press("ArrowDown");
      await expect(
        page.getByRole("dialog").locator("h3").locator(locks),
      ).toBeVisible();
      expect(
        await page.evaluate(() => document.documentElement.scrollWidth),
      ).toBeLessThanOrEqual(width);
    },
  );
}
