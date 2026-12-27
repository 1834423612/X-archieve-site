import { expect, test } from "@playwright/test";

const author = { id: "1001", name: "山间阅览室", handle: "library", count: 3 };
const nextAuthor = {
  id: "1002",
  name: "海边咖啡店",
  handle: "coffee",
  count: 1,
};
const one = "2220000000000000001";
const two = "2220000000000000002";
const three = "2220000000000000003";
const posts = [
  {
    id: one,
    text: "读书会预告",
    kind: "original",
    author,
    createdAt: "2026-01-01T02:00:00Z",
    media: [],
    bookmarked: true,
  },
  {
    id: two,
    text: "上次阅读笔记",
    kind: "reply",
    author,
    createdAt: "2026-01-02T02:00:00Z",
    media: [],
    liked: true,
  },
  {
    id: three,
    text: "读书会照片",
    kind: "original",
    author,
    createdAt: "2026-01-03T02:00:00Z",
    media: [{ kind: "image", id: "im", url: "/api/media/im", alt: "照片" }],
  },
];
const invalid = {
  id: "444",
  text: "其他人的内容",
  author: nextAuthor,
  kind: "repost",
  media: [],
};

async function openManage(page, { hash = "", mode = "" } = {}) {
  const previews = [],
    submitted = [],
    queries = [];
  const removed = new Set();
  await page.route("**/api/**", (r) => {
    const url = new URL(r.request().url());
    const path = url.pathname;
    const ok = (json) => r.fulfill({ json });
    if (path === "/api/accounts")
      return ok({
        accounts: [author, nextAuthor, { id: null, name: "未识别作者" }],
      });
    if (path === "/api/storage")
      return ok({ files: 3 - removed.size, bytes: 1024 * (3 - removed.size) });
    if (path === "/api/status")
      return ok({
        accounts: 2,
        posts: 4 - removed.size,
        verifiedMedia: 3,
        discoveredMedia: 3,
        targets: [],
        jobs: [],
      });
    if (path === "/api/media/im")
      return r.fulfill({
        contentType: "image/svg+xml",
        body: '<svg xmlns="http://www.w3.org/2000/svg" width="10" height="10"/>',
      });
    if (path === "/api/accounts/1002/cleanup")
      return ok({
        posts: [{ ...invalid, kind: "original" }],
        total: 1,
        nextCursor: null,
      });
    if (path === "/api/accounts/1001/cleanup") {
      const { q, kind, cursor } = Object.fromEntries(url.searchParams);
      queries.push({ q, kind, cursor });
      const results = posts.filter(
        (p) =>
          !removed.has(p.id) &&
          (!q || p.text.includes(q)) &&
          (!kind || p.kind === kind),
      );
      return ok({
        posts:
          mode === "mismatch"
            ? [...results, invalid]
            : cursor
              ? results.slice(2)
              : results.slice(0, 2),
        total: results.length,
        nextCursor: !cursor && results.length > 2 ? "page+2" : null,
      });
    }
    if (path === "/api/accounts/1001/cleanup/preview") {
      const body = r.request().postDataJSON();
      previews.push(body);
      return ok({
        ids: mode === "wrong" ? [one, three] : body.ids,
        token: "proof-" + previews.length,
        expiresAt: new Date(
          Date.now() + (mode === "expired" ? -60000 : 300000),
        ).toISOString(),
        sharedObjects: 4,
        reclaimableObjects: 3,
        reclaimableBytes: 3145728,
        affectedExports: 2,
      });
    }
    if (path === "/api/accounts/1001/cleanup/confirm") {
      const body = r.request().postDataJSON();
      submitted.push(body);
      if (mode === "conflict" && submitted.length === 1)
        return r.fulfill({
          status: 409,
          json: { error: "附件引用已变化，请重新预览。" },
        });
      for (const id of body.ids) removed.add(id);
      return ok({
        operationId: "111",
        excluded: body.ids,
        cleanup: { ready: 2 },
        sharedObjects: 4,
        reclaimableObjects: 3,
        reclaimableBytes: 3145728,
      });
    }
    return r.fulfill({ status: 404, json: { error: "没有此接口" } });
  });
  await page.goto("/manage" + hash);
  if (!hash) {
    await page.getByText("按作者清理帖子", { exact: true }).click();
    const search = page.getByRole("searchbox", { name: "查找归档作者" });
    await search.fill("@library");
    await expect(page.getByRole("button", { name: /海边咖啡店/ })).toHaveCount(
      0,
    );
    await page.getByRole("button", { name: /山间阅览室/ }).click();
  }
  return { panel: page.locator("#cleanup"), previews, submitted, queries };
}

test("按作者跨页清理时保留长 ID，关闭预览不提交，再次核对后才删除", async ({
  page,
}) => {
  const { panel, previews, submitted, queries } = await openManage(page);
  await panel.getByRole("checkbox", { name: /读书会预告/ }).check();
  await panel.getByRole("button", { name: "下一页" }).click();
  await panel.getByRole("checkbox", { name: /读书会照片/ }).check();
  expect(queries.at(-1).cursor).toBe("page+2");
  const preview = panel.getByRole("button", { name: /预览删除/ });
  await preview.click();
  const modal = page.getByRole("dialog", { name: "核对删除内容" });
  await expect(modal).toContainText("3 MiB");
  await expect(modal).toContainText("4 份共享文件");
  await expect(modal).toContainText("2 个离线包");
  await expect(modal).toContainText("读书会照片");
  await expect(modal).toContainText("读书会预告");
  const confirm = modal.getByRole("button", { name: /确认删除/ });
  await expect(confirm).toBeDisabled();
  await page.keyboard.press("Escape");
  await expect(modal).toBeHidden();
  await expect(preview).toBeFocused();
  expect(submitted).toEqual([]);
  await preview.click();
  await modal.getByRole("checkbox").check();
  expect(previews).toEqual([{ ids: [one, three] }, { ids: [one, three] }]);
  await confirm.click();
  await expect(modal).toBeHidden();
  await expect(panel).toContainText("已删除 2 条");
  await expect(panel).toContainText("上次阅读笔记");
  await expect(panel.getByRole("checkbox", { name: /读书会预告/ })).toHaveCount(
    0,
  );
  await expect(page.getByRole("region", { name: "归档存储" })).toContainText(
    "1 KiB",
  );
  expect(submitted).toEqual([{ ids: [one, three], token: "proof-2" }]);
});

test("窄屏清理切换关键词、类型和作者均清空旧选择，不误删转帖或跨作者内容", async ({
  page,
}) => {
  await page.setViewportSize({ width: 320, height: 620 });
  const { panel, submitted, queries } = await openManage(page, {
    hash: "#cleanup-1001",
    mode: "mismatch",
  });
  await expect(
    panel.getByRole("checkbox", { name: /其他人的内容/ }),
  ).toHaveCount(0);
  await panel.getByRole("checkbox", { name: /全选本页/ }).check();
  const preview = panel.getByRole("button", { name: /预览删除/ });
  await expect(preview).toContainText("3");
  await panel.getByRole("searchbox", { name: "搜索帖子正文" }).fill("阅读笔记");
  await panel
    .getByRole("combobox", { name: "筛选帖子类型" })
    .selectOption("reply");
  await panel.getByRole("button", { name: "筛选", exact: true }).click();
  await expect(panel.getByRole("checkbox", { name: /读书会预告/ })).toHaveCount(
    0,
  );
  const note = panel.getByRole("checkbox", { name: /上次阅读笔记/ });
  await expect(note).not.toBeChecked();
  expect(queries.at(-1)).toMatchObject({ q: "阅读笔记", kind: "reply" });
  await note.check();
  await panel.getByRole("button", { name: "更换作者" }).click();
  await panel.getByRole("button", { name: /海边咖啡店/ }).click();
  await expect(
    panel.getByRole("checkbox", { name: /其他人的内容/ }),
  ).not.toBeChecked();
  await expect(preview).toBeDisabled();
  expect(submitted).toEqual([]);
  expect(await page.evaluate(() => document.documentElement.scrollWidth)).toBe(
    320,
  );
});

for (const mode of ["wrong", "expired"]) {
  test(mode + " 预览的范围或有效期不符时拒绝确认", async ({ page }) => {
    const { panel, submitted } = await openManage(page, { mode });
    await panel.getByRole("checkbox", { name: /读书会预告/ }).check();
    await panel.getByRole("button", { name: /预览删除/ }).click();
    const modal = page.getByRole("dialog", { name: "核对删除内容" });
    await expect(modal.getByRole("alert")).toContainText("重新预览");
    await expect(modal.getByRole("checkbox")).toHaveCount(0);
    expect(submitted).toEqual([]);
  });
}

test("单条删除遇到引用变化时，必须重新预览并二次确认", async ({ page }) => {
  await page.setViewportSize({ width: 320, height: 440 });
  const { panel, submitted } = await openManage(page, { mode: "conflict" });
  await panel.getByRole("checkbox", { name: /上次阅读笔记/ }).check();
  await panel.getByRole("button", { name: /预览删除/ }).click();
  const modal = page.getByRole("dialog", { name: "核对删除内容" });
  const confirm = modal.getByRole("button", { name: /确认删除/ });
  await modal.getByRole("checkbox").check();
  await confirm.click();
  await expect(modal.getByRole("alert")).toContainText("附件引用已变化");
  await modal.getByRole("button", { name: "重新预览" }).click();
  await expect(modal.getByRole("checkbox")).not.toBeChecked();
  await expect(confirm).toBeDisabled();
  expect(await modal.evaluate((e) => e.scrollWidth <= e.clientWidth)).toBe(
    true,
  );
  await modal.getByRole("checkbox").check();
  await confirm.click();
  await expect(panel).toContainText("已删除 1 条");
  expect(submitted).toEqual([
    { ids: [two], token: "proof-1" },
    { ids: [two], token: "proof-2" },
  ]);
});
