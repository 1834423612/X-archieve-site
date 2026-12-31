import { expect, test } from "./reader-fixture";
const make = (n) => ({
  id: String(2100000000000000000n + BigInt(n)),
  eventId: String(n),
  text: "归档内容 " + n,
  kind: "original",
  createdAt: "2026-04-02T10:18:00Z",
  author: { id: String(n + 10), name: "作者 " + n, handle: "writer" + n },
  media: [],
});
const first = make(1),
  second = make(2),
  third = make(3);
async function connect(
  page,
  { series = [first, second, third], conflict = false } = {},
) {
  const requests = [];
  const deleted = new Set();
  await page.route("**/api/**", (r) => {
    const request = r.request(),
      u = new URL(request.url()),
      path = u.pathname.slice(4);
    const send = (json) => r.fulfill({ json });
    if (path === "/accounts") return send({ accounts: [] });
    if (path === "/status")
      return send({
        posts: series.length - deleted.size,
        accounts: 0,
        verifiedMedia: 0,
        discoveredMedia: 0,
        targets: [],
        jobs: [],
      });
    if (path === "/feed") {
      const posts = series.filter((p) => !deleted.has(p.id));
      return send({ posts, total: posts.length, nextCursor: null });
    }
    if (path === "/posts/" + first.id)
      return send({
        post: first,
        replies: [{ ...second, replyTo: first.id, kind: "reply" }],
        versions: [],
      });
    if (path === "/posts/" + third.id)
      return send({ post: third, replies: [], versions: [] });
    if (request.method() !== "GET") {
      const body = request.postDataJSON();
      requests.push({ path, body });
      if (path === "/cleanup/preview")
        return send({
          ids: body.ids,
          token: "proof-" + requests.length,
          expiresAt: new Date(Date.now() + 90000).toISOString(),
          reclaimableObjects: 1,
          sharedObjects: 2,
          reclaimableBytes: 5120,
          affectedExports: 1,
        });
      if (path === "/cleanup/confirm") {
        if (conflict && requests.length === 2)
          return r.fulfill({
            status: 409,
            json: { error: "内容已变化，请重新预览" },
          });
        for (const id of body.ids) deleted.add(id);
        return send({ excluded: body.ids });
      }
    }
    return r.fulfill({ status: 404, json: { error: "missing" } });
  });
  return requests;
}
const post = (page, n) =>
  page.locator('article[data-reading-item="post-' + n + '"]');
const modal = (page) => page.getByRole("dialog", { name: "核对删除内容" });
const begin = async (page, n) => {
  await post(page, n).getByRole("button", { name: "更多帖子操作" }).click();
  await page.getByRole("button", { name: "多选帖子", exact: true }).click();
};
async function accept(page, n) {
  const d = modal(page);
  const send = d.getByRole("button", { name: "确认删除 " + n + " 条" });
  await expect(send).toBeDisabled();
  await d.getByRole("checkbox").check();
  await send.click();
}
test("单条清理保持时间线位置，预览关闭无副作用，移除后仍能读下一帖", async ({
  page,
}) => {
  const requests = await connect(page, {
    series: Array.from({ length: 30 }, (_, i) => make(i + 1)),
  });
  await page.goto("/");
  await post(page, 12).scrollIntoViewIfNeeded();
  const del = post(page, 12).getByRole("button", {
    name: "删除这条帖子",
    exact: true,
  });
  await del.click();
  await expect(post(page,12)).toHaveAttribute("data-selected","true");
  expect(requests).toEqual([]);
  await page.getByRole("button",{name:"删除所选"}).click();
  await expect(modal(page)).toContainText("@writer12");
  await expect(modal(page)).toContainText("保留 2 份共享文件");
  await page.keyboard.press("Escape");
  await expect(modal(page)).toHaveCount(0);
  expect(requests.map((r) => r.path)).toEqual(["/cleanup/preview"]);
  await page.getByRole("button",{name:"删除所选"}).click();
  const y = await post(page, 12).evaluate((e) => e.getBoundingClientRect().top);
  await accept(page, 1);
  await expect(post(page, 12)).toHaveCount(0);
  expect(requests.at(-1)).toEqual({
    path: "/cleanup/confirm",
    body: { ids: [make(12).id], token: "proof-2" },
  });
  await expect(page).toHaveURL(/\/$/);
  await expect(post(page, 13)).toBeInViewport();
  expect(
    Math.abs(
      (await post(page, 13).evaluate((e) => e.getBoundingClientRect().top)) - y,
    ),
  ).toBeLessThan(8);
});
test("手机多选不同作者，按帖子去重，冲突后重新核对才能提交", async ({
  page,
}) => {
  await page.setViewportSize({ width: 320, height: 730 });
  const requests = await connect(page, {
    series: [
      first,
      second,
      third,
      { ...first, eventId: "44", kind: "repost", owner: third.author },
    ],
    conflict: true,
  });
  await page.goto("/?kind=all");
  const compose = page.getByRole("button", { name: "备份帖子", exact: true });
  await expect(compose).toBeVisible();
  await begin(page, 1);
  await expect(compose).toBeHidden();
  const bar = page.getByRole("group", { name: "已选帖子" });
  await expect(bar).toContainText("已选 1 条");
  await post(page, 2).getByText(second.text).click();
  await expect(bar).toContainText("已选 2 条");
  await post(page, 44).getByRole("button", { name: "取消选择帖子" }).click();
  await expect(bar).toContainText("已选 1 条");
  await post(page, 1).getByRole("button", { name: "选择帖子" }).click();
  await bar.getByRole("button", { name: /删除所选/ }).click();
  await expect(modal(page)).toContainText("@writer2");
  await expect(modal(page)).toContainText("@writer1");
  expect(
    await page.evaluate(() => document.documentElement.scrollWidth),
  ).toBeLessThanOrEqual(320);
  await accept(page, 2);
  await expect(modal(page).getByRole("alert")).toContainText("内容已变化");
  await expect(post(page, 1)).toHaveCount(1);
  await modal(page).getByRole("button", { name: "重新预览" }).click();
  await accept(page, 2);
  await expect(page.locator("main article")).toHaveCount(1);
  await expect(post(page, 3)).toBeVisible();
  await expect(bar).toHaveCount(0);
  await expect(compose).toBeVisible();
  expect(requests.at(-1)).toEqual({
    path: "/cleanup/confirm",
    body: { ids: [second.id, first.id], token: "proof-3" },
  });
});
test("在详情里就地清理回复或被引用的单帖不影响主帖", async ({ page }) => {
  const requests = await connect(page);
  await page.goto("/posts/" + first.id);
  await post(page, 2)
    .getByRole("button", { name: "删除这条帖子", exact: true })
    .click();
  await page.getByRole("button",{name:"删除所选"}).click();
  await accept(page, 1);
  await expect(post(page, 2)).toHaveCount(0);
  await expect(post(page, 1)).toBeVisible();
  await expect(page).toHaveURL(new RegExp(first.id + "$"));
  expect(requests.at(-1).body.ids).toEqual([second.id]);
});
test("引用操作只针对被引帖，多选取消后没有写入", async ({ page }) => {
  const calls = await connect(page, {
    series: [{ ...first, quoteId: third.id }, third],
  });
  await page.goto("/");
  await begin(page, 1);
  await page
    .getByRole("group", { name: "已选帖子" })
    .getByRole("button", { name: "取消" })
    .click();
  expect(calls).toEqual([]);
  await post(page, 1).getByRole("button", { name: "删除引用的帖子" }).click();
  await page.getByRole("button",{name:"删除所选"}).click();
  await accept(page, 1);
  await expect(post(page, 1)).toContainText("引用的帖子不可用");
  await expect(post(page, 3)).toHaveCount(0);
  expect(calls.at(-1).body.ids).toEqual([third.id]);
});

test("从单条预览切到多选，再复核时重新取得新凭据", async ({ page }) => {
  const calls = await connect(page);
  await page.goto("/");
  await post(page, 1)
    .getByRole("button", { name: "删除这条帖子", exact: true })
    .click();
  await page.getByRole("button",{name:"删除所选"}).click();
  await page.keyboard.press("Escape");
  await expect(modal(page)).toHaveCount(0);
  await post(page, 2).getByRole("button", { name: "选择帖子" }).click();
  await page
    .getByRole("group", { name: "已选帖子" })
    .getByRole("button", { name: "删除所选" })
    .click();
  await accept(page, 2);
  await expect(page.locator("main article")).toHaveCount(1);
  expect(calls.at(-1)).toEqual({
    path: "/cleanup/confirm",
    body: { ids: [first.id, second.id], token: "proof-2" },
  });
});


test("多选时头像、昵称、话题、提及、图片与操作按钮只切换整帖，取消立即恢复", async ({ page }) => {
  const calls = await connect(page, { series: [first, {
    ...second, text: "游记 #晴天 @writer1", media: [
      { id: "18", kind: "image", url: "/api/media/18", width: 400, height: 135 },
      { id: "19", kind: "image", url: "/api/media/19", width: 400, height: 135 },
    ],
  }] });
  await page.goto("/");
  await begin(page, 1);
  const row = post(page, 2);
  const tag = row.getByText("#晴天", { exact: true });
  let selected = false;
  for (const target of [
    tag, row.getByText("@writer1", { exact: true }),
    row.locator('a[href="/authors/12"]').first(), row.getByText("作者 2", { exact: true }),
    row.getByRole("button", { name: "查看图片 1" }),
    row.getByRole("button", { name: "更多帖子操作" }),
  ]) {
    await target.click();
    selected = !selected;
    await expect(row).toHaveAttribute("data-selected", String(selected), { timeout: 1500 });
    await expect(page.locator("dialog[open]")).toHaveCount(0);
    await expect(page).toHaveURL(/\/$/);
  }
  await tag.click({ button: "middle" });
  await tag.press("Enter");
  await expect(row).toHaveAttribute("data-selected", "true");
  await expect(page.getByRole("group", { name: "已选帖子" })).toContainText("已选 2 条");
  expect(page.context().pages()).toHaveLength(1);
  await page.keyboard.press("Escape");
  await expect(row).toHaveAttribute("data-selected", "false");
  await tag.click();
  await expect(page).toHaveURL(/\/search\?q=/);
  expect(calls).toEqual([]);
});
