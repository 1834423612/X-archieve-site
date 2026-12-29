import { expect, signedIn, test } from "./reader-fixture";

const jane = { id: "11", handle: "jane", name: "小简" };
const sky = { id: "22", handle: "sky", name: "蓝天" };
const guest = { id: "33", handle: "guest", name: "访客" };
const note = {
  id: "2100000000000000001",
  author: guest,
  text: "投稿记录",
  kind: "original",
  createdAt: "2026-06-01T02:00:00Z",
  media: [],
};
const reply = {
  ...note,
  id: "2100000000000000002",
  text: "投稿回复",
  kind: "reply",
};
const cursor = "opaque+/2=";
const button = (root, handle) =>
  root.getByRole("button", { name: "清理 @" + handle + " 的帖子" });
const dialog = (page, handle) =>
  page.getByRole("dialog", { name: "清理 @" + handle + " 的帖子" });

async function archive(page) {
  const reads = [],
    writes = [];
  const removed = new Set();
  await page.route("**/api/**", (route) => {
    const request = route.request();
    const { pathname: path, searchParams } = new URL(request.url());
    const ok = (json) => route.fulfill({ json });
    if (request.method() === "POST") {
      const body = request.postDataJSON();
      writes.push({ path, body });
      if (path === "/api/cleanup/preview")
        return ok({
          ids: body.ids,
          token: "test-preview",
          expiresAt: new Date(Date.now() + 60000).toISOString(),
          sharedObjects: 1,
          reclaimableObjects: 0,
          reclaimableBytes: 0,
          affectedExports: 0,
        });
      if (path === "/api/cleanup/confirm") {
        for (const id of body.ids) removed.add(id);
        return ok({ excluded: body.ids });
      }
    }
    if (path === "/api/status")
      return ok({
        posts: 2,
        accounts: 2,
        targets: [],
        jobs: [],
        discoveredMedia: 0,
        verifiedMedia: 0,
      });
    if (path === "/api/accounts")
      return ok({
        accounts: [jane, sky, { name: "未识别", handle: "legacy", id: null }],
      });
    if (path === "/api/accounts/33") return ok({ account: guest });
    if (path === "/api/accounts/33/exports") return ok({ export: null });
    if (path === "/api/feed") {
      const posts = [note, reply].filter((p) => !removed.has(p.id));
      return ok({ posts, total: posts.length, nextCursor: null });
    }
    const author = [jane, sky, guest].find(
      (a) => path === "/api/cleanup/authors/" + a.id,
    );
    if (author) {
      const params = Object.fromEntries(searchParams);
      reads.push({ id: author.id, ...params });
      if (author !== guest) {
        return ok({
          posts: [
            {
              ...note,
              id: "50" + author.id,
              author,
              text: author.name + "的记录",
            },
          ],
          total: 1,
        });
      }
      const posts = [note, reply].filter(
        (p) =>
          !removed.has(p.id) &&
          (!params.kind || p.kind === params.kind) &&
          (!params.q || p.text.includes(params.q)),
      );
      return ok({
        posts: params.cursor
          ? posts.slice(1)
          : [
              ...posts.slice(0, 1),
              { ...note, id: "100", author: jane, text: "他人的原创" },
              { ...note, id: "101", kind: "repost", text: "转来的内容" },
            ],
        total: posts.length,
        nextCursor: !params.cursor && posts.length > 1 ? cursor : null,
      });
    }
    return route.fulfill({ status: 404, json: { error: "未声明接口" } });
  });
  return { reads, writes };
}

test("作者列表可就地跨作者加入多选，不会提交删除或跳转", async ({ page }) => {
  const { reads, writes } = await archive(page);
  await page.goto("/authors");
  await expect(button(page, "jane")).toBeVisible();
  await expect(button(page, "legacy")).toHaveCount(0);
  expect(reads).toEqual([]);
  const group = page.getByRole("group", { name: "已选帖子" });
  for (const [index, author] of [jane, sky].entries()) {
    const panel = dialog(page, author.handle);
    await button(page, author.handle).click();
    await expect(panel).toContainText(author.name + "的记录");
    await panel.getByRole("checkbox", { name: "全选本页" }).check();
    await panel.getByRole("button", { name: "加入多选" }).click();
    await expect(panel).toHaveCount(0);
    await expect(group).toContainText("已选 " + (index + 1) + " 条");
  }
  await group.getByRole("button", { name: "取消" }).click();
  await expect(group).toHaveCount(0);
  await expect(page).toHaveURL(/\/authors$/);
  expect(reads).toEqual([{ id: jane.id }, { id: sky.id }]);
  expect(writes).toEqual([]);
});

test("超过跨作者多选上限时留在原窗口并保留已选项", async ({ page }) => {
  const { writes } = await archive(page);
  await page.route("**/api/cleanup/authors/22", (route) =>
    route.fulfill({
      json: {
        posts: Array.from({ length: 100 }, (_, i) => ({
          ...note,
          id: "8" + i,
          author: sky,
        })),
        total: 100,
      },
    }),
  );
  await page.goto("/authors");
  for (const author of [jane, sky]) {
    await button(page, author.handle).click();
    const panel = dialog(page, author.handle);
    await panel.getByRole("checkbox", { name: "全选本页" }).check();
    await panel.getByRole("listitem").last().scrollIntoViewIfNeeded();
    await panel.getByRole("button", { name: "加入多选" }).click();
  }
  const panel = dialog(page, sky.handle);
  await expect(panel.getByRole("alert")).toBeInViewport();
  await expect(panel.getByRole("checkbox", { name: "全选本页" })).toBeChecked();
  await panel.getByRole("button", { name: "关闭帖子清理" }).click();
  await expect(page.getByRole("group", { name: "已选帖子" })).toContainText(
    "已选 1 条",
  );
  expect(writes).toEqual([]);
});

test("非主动归档作者可跨页核对本人发帖，排除转帖和其他作者", async ({
  page,
}) => {
  const { reads, writes } = await archive(page);
  await page.goto("/authors/33");
  await expect(page.getByRole("article")).toHaveCount(2);
  const trigger = button(
    page.getByRole("region", { name: "作者资料" }),
    "guest",
  );
  await trigger.click();
  const panel = dialog(page, "guest");
  const posts = panel.getByRole("list", { name: "作者的帖子" });
  await expect(posts).toContainText(note.text);
  await expect(posts.getByRole("listitem")).toHaveCount(1);
  await panel.getByRole("checkbox", { name: "全选本页" }).check();
  await panel.getByRole("button", { name: "下一页" }).click();
  await expect(posts).toContainText(reply.text);
  expect(reads.at(-1)).toEqual({ id: guest.id, cursor });
  await posts.getByRole("checkbox").check();
  const preview = panel.getByRole("button", { name: "预览删除（2）" });
  await preview.click();
  const review = page.getByRole("dialog", { name: "核对删除内容" });
  const confirm = review.getByRole("button", { name: "确认删除 2 条" });
  await expect(confirm).toBeDisabled();
  const ids = [note.id, reply.id];
  expect(writes).toEqual([{ path: "/api/cleanup/preview", body: { ids } }]);
  await page.keyboard.press("Escape");
  await expect(review).toHaveCount(0);
  await expect(preview).toBeFocused();
  await preview.click();
  await review.getByRole("checkbox").check();
  await confirm.click();
  await expect(panel).toHaveCount(0);
  await expect(page.getByRole("article")).toHaveCount(0);
  await expect(page).toHaveURL(/\/authors\/33$/);
  expect(writes).toHaveLength(3);
  expect(writes.at(-1)).toEqual({
    path: "/api/cleanup/confirm",
    body: { ids, token: "test-preview" },
  });
});

test("回执范围不一致时保留待核对内容和页面上的帖子", async ({ page }) => {
  await archive(page);
  await page.route("**/api/cleanup/confirm", (route) =>
    route.fulfill({ json: { excluded: [reply.id] } }),
  );
  await page.goto("/authors/33");
  await button(page.getByRole("region", { name: "作者资料" }), "guest").click();
  const panel = dialog(page, "guest");
  await panel.getByRole("checkbox", { name: "全选本页" }).check();
  await panel.getByRole("button", { name: "预览删除（1）" }).click();
  const review = page.getByRole("dialog", { name: "核对删除内容" });
  await review.getByRole("checkbox").check();
  await review.getByRole("button", { name: "确认删除 1 条" }).click();
  await expect(review.getByRole("alert")).toContainText("与选择不符");
  await review.getByRole("button", { name: "取消" }).click();
  await expect(panel.getByRole("checkbox", { name: "全选本页" })).toBeChecked();
  await panel.getByRole("button", { name: "关闭帖子清理" }).click();
  await expect(page.getByRole("article")).toHaveCount(2);
});

test("触屏窄屏筛选只重置当前多选，关闭时返回作者按钮", async ({
  browser,
  baseURL,
}) => {
  const page = await browser.newPage({
    baseURL,
    hasTouch: true,
    viewport: { width: 320, height: 480 },
  });
  await signedIn(page);
  const { reads, writes } = await archive(page);
  await page.route("**/api/cleanup/authors/33", (route) =>
    route.fulfill({
      json: {
        posts: Array.from({ length: 20 }, (_, index) => ({
          ...note,
          id: "600" + index,
          text: "记录 " + index,
        })),
        total: 21,
        nextCursor: cursor,
      },
    }),
  );
  await page.goto("/authors/33");
  const trigger = button(
    page.getByRole("region", { name: "作者资料" }),
    "guest",
  );
  await trigger.tap();
  const panel = dialog(page, "guest");
  const all = panel.getByRole("checkbox", { name: "全选本页" });
  const last = panel.getByRole("checkbox", { name: /记录 19/ });
  await last.tap();
  await panel.getByRole("button", { name: "下一页" }).tap();
  await expect(panel.getByRole("listitem")).toContainText(reply.text);
  await expect(panel.getByRole("searchbox")).toBeInViewport();
  await all.tap();
  await expect(
    panel.getByRole("button", { name: "预览删除（2）" }),
  ).toBeVisible();
  await panel.getByRole("searchbox").fill("投稿");
  await panel.getByLabel("筛选帖子类型").selectOption("reply");
  await panel.getByRole("button", { name: "筛选" }).tap();
  await expect(panel.getByRole("listitem")).toContainText(reply.text);
  await expect
    .poll(() => reads.at(-1))
    .toEqual({ id: guest.id, q: "投稿", kind: "reply" });
  await expect(all).not.toBeChecked();
  await all.check();
  expect(await panel.evaluate((el) => el.scrollWidth <= el.clientWidth)).toBe(
    true,
  );
  await panel.getByRole("button", { name: "关闭帖子清理" }).tap();
  await expect(trigger).toBeFocused();
  expect(writes).toEqual([]);
  await page.close();
});

test("悬浮名片内的清理弹窗在指针移开后仍可操作，Esc 逐层退出", async ({
  page,
}) => {
  const { writes } = await archive(page);
  await page.goto("/");
  await page.getByRole("link", { name: "访客", exact:true }).first().hover();
  const card = page.getByRole("dialog", { name: "作者资料" });
  await button(card, "guest").click();
  const panel = dialog(page, "guest");
  await page.mouse.move(5, 5);
  await expect(panel.getByRole("listitem")).toContainText(note.text);
  await panel.getByRole("checkbox", { name: "全选本页" }).check();
  await panel.getByRole("button", { name: "预览删除（1）" }).click();
  await expect(
    page.getByRole("button", { name: "确认删除 1 条" }),
  ).toBeDisabled();
  await page.keyboard.press("Escape");
  await expect(
    panel.getByRole("button", { name: "预览删除（1）" }),
  ).toBeFocused();
  await page.keyboard.press("Escape");
  await expect(panel).toHaveCount(0);
  await expect(page).toHaveURL(/\/$/);
  expect(writes).toHaveLength(1);
});
