import { expect, test } from "./reader-fixture";
import { clip } from "./clip";

async function media(page) {
  const posts = ["image", "video", "video", "video"].map((kind, index) => ({
    id: String(index + 1),
    kind: "original",
    author: { id: "19", name: "资料馆", handle: "test" },
    createdAt: "2026-02-01T12:00:00Z",
    text: "素材 " + (index + 1),
    media: [
      {
        id: String(101 + index),
        kind,
        width: 400,
        height: 300,
        url: "/api/media/" + (101 + index),
        alt: "画面" + (index + 1),
      },
    ],
  }));
  posts[0].media.push({
    ...posts[0].media[0],
    id: "105",
    url: "/api/media/105",
    alt: "第二张",
  });
  const previews = [],
    removed = [],
    requests = [];
  await page.route("**/api/**", (route) => {
    const req = route.request();
    const path = new URL(req.url()).pathname;
    const ok = (json) => route.fulfill({ json });
    if (req.method() !== "GET") requests.push(path);
    if (path === "/api/feed")
      return ok({
        posts: posts.filter((p) => !removed.includes(p.id)),
        nextCursor: null,
      });
    if (path === "/api/cleanup/preview") {
      const { ids } = req.postDataJSON();
      previews.push(ids);
      return ok({
        ids,
        token: "test-proof",
        expiresAt: new Date(Date.now() + 60000).toISOString(),
        sharedObjects: 0,
        reclaimableObjects: 2,
        reclaimableBytes: 256,
        affectedExports: 0,
      });
    }
    if (path === "/api/cleanup/confirm") {
      const { ids, token } = req.postDataJSON();
      expect(token).toBe("test-proof");
      removed.push(...ids);
      return ok({ excluded: ids, cleanup: { ready: 2 } });
    }
    if (path.startsWith("/api/posts/"))
      return ok({
        post: posts.find((p) => p.id === path.split("/")[3]),
        replies: [],
        versions: [],
      });
    if (path === "/api/media/101" || path === "/api/media/105")
      return route.fulfill({
        contentType: "image/svg+xml",
        body: '<svg xmlns="http://www.w3.org/2000/svg" width="400" height="300"/>',
      });
    if (path.startsWith("/api/media/"))
      return route.fulfill({ contentType: "video/webm", body: clip });
    if (path === "/api/accounts") return ok({ accounts: [] });
    return ok({ accounts: 1, jobs: [], targets: [], posts: 4 });
  });
  await page.goto("/media");
  const tiles = page.locator("article[data-reading-item]");
  await expect(tiles).toHaveCount(4);
  return {
    tiles,
    previews,
    removed,
    requests,
    viewer: page.getByRole("dialog", { name: "媒体查看器" }),
    review: page.getByRole("dialog", { name: "核对删除内容" }),
  };
}

async function manage(scope, action) {
  const trigger = scope.getByRole("button", { name: /管理整条帖子/ });
  await expect(trigger).toBeVisible();
  await trigger.click();
  const menu = scope.page().getByRole("dialog", { name: "管理整条帖子" });
  await menu.getByRole("button", { name: action, exact: true }).click();
}

async function confirm(review, count) {
  const submit = review.getByRole("button", {
    name: "确认删除 " + count + " 条",
  });
  await expect(submit).toBeDisabled();
  await review.getByRole("checkbox").check();
  await submit.click();
  await expect(review).toBeHidden();
}

test("在网格选择整帖后，点击另一格只切换选择，不打开查看器", async ({
  page,
}) => {
  const { tiles, viewer, requests } = await media(page);
  await manage(tiles.first(), "选择整条帖子");
  const boxes = tiles.getByRole("checkbox");
  await expect(boxes).toHaveCount(4);
  await expect(boxes.first()).toBeChecked();
  await tiles.nth(1).click();
  await expect(boxes.nth(1)).toBeChecked();
  await boxes.first().press("Space");
  await expect(boxes.first()).not.toBeChecked();
  await expect(viewer).toBeHidden();
  expect(requests).toEqual([]);
});

test("第二张图删除的是整帖，取消后仍在原图，确认后继续相邻帖", async ({
  page,
}) => {
  const { tiles, viewer, review, removed, previews } = await media(page);
  await tiles.first().getByRole("button", { name: "查看图片 1" }).click();
  await page.keyboard.press("ArrowRight");
  await expect(page).toHaveURL(/#media-1-2$/);
  await manage(viewer, "删除整条帖子");
  await expect(review.getByText(/2 个附件/)).toBeVisible();
  await page.keyboard.press("Escape");
  await expect(review).toBeHidden();
  await expect(viewer).toBeVisible();
  await expect(page).toHaveURL(/#media-1-2$/);
  expect(removed).toEqual([]);
  await manage(viewer, "删除整条帖子");
  await confirm(review, 1);
  expect(previews).toEqual([["1"], ["1"]]);
  expect(removed).toEqual(["1"]);
  await expect(page).toHaveURL(/#media-2-1$/);
  await expect(viewer.locator("video")).toHaveAttribute(
    "src",
    "/api/media/102?viewer=1",
  );
  await page.goBack();
  await expect(viewer).toBeHidden();
  await expect(page).toHaveURL(/\/media$/);
  await expect(tiles).toHaveCount(3);
});

test("切换视频后多选使用当前帖，批量删除跳过全部选中项", async ({ page }) => {
  await page.setViewportSize({ width: 320, height: 680 });
  const { tiles, viewer, review, removed, previews } = await media(page);
  await tiles.nth(1).getByRole("button", { name: "查看视频 1" }).click();
  await manage(viewer, "选择整条帖子");
  await page.keyboard.press("ArrowDown");
  await expect(page).toHaveURL(/#media-3-1$/);
  await manage(viewer, "选择整条帖子");
  await manage(viewer, "删除所选 2 条帖子");
  await confirm(review, 2);
  expect(previews).toEqual([["2", "3"]]);
  expect(removed).toEqual(["2", "3"]);
  await expect(page).toHaveURL(/#media-4-1$/);
  await expect(viewer.locator("video")).toHaveAttribute(
    "src",
    "/api/media/104?viewer=1",
  );
  expect(await viewer.evaluate((el) => el.scrollWidth)).toBe(320);
  await page.keyboard.press("Escape");
  await expect(viewer).toBeHidden();
  await expect(tiles).toHaveCount(2);
});

test("从前一个视频翻到末帖删除后，回到原来视频并只需返回一次", async ({
  page,
}) => {
  const { tiles, viewer, review, removed } = await media(page);
  await tiles.nth(2).getByRole("button", { name: "查看视频 1" }).click();
  await page.keyboard.press("ArrowDown");
  await expect(page).toHaveURL(/#media-4-1$/);
  await viewer.getByRole("button", { name: "管理整条帖子" }).click();
  await page.keyboard.press("Escape");
  await expect(viewer).toBeVisible();
  await manage(viewer, "删除整条帖子");
  await confirm(review, 1);
  expect(removed).toEqual(["4"]);
  await expect(viewer).toBeVisible();
  await expect(page).toHaveURL(/#media-3-1$/);
  await page.goBack();
  await expect(viewer).toBeHidden();
  await expect(page).toHaveURL(/\/media$/);
});

test("确认请求进行中 Escape 不关闭确认框或下层图片，也不重复提交", async ({
  page,
}) => {
  const { tiles, viewer, review, requests } = await media(page);
  let release;
  const hold = new Promise((resolve) => {
    release = resolve;
  });
  await page.route("**/api/cleanup/confirm", async (route) => {
    await hold;
    return route.fallback();
  });
  await tiles.first().getByRole("button", { name: "查看图片 1" }).click();
  await manage(viewer, "删除整条帖子");
  try {
    await review.getByRole("checkbox").check();
    await review.getByRole("button", { name: "确认删除 1 条" }).click();
    await expect(review.getByText(/正在提交/)).toBeVisible();
    await page.keyboard.press("Escape");
    await expect(review).toBeVisible();
    await expect(page.locator("dialog.archive-viewer[open]")).toHaveCount(1);
    await expect(page).toHaveURL(/#media-1-1$/);
  } finally {
    release();
  }
  await expect(review).toBeHidden();
  await expect(viewer).toBeVisible();
  await expect(page).toHaveURL(/#media-2-1$/);
  expect(requests).toEqual(["/api/cleanup/preview", "/api/cleanup/confirm"]);
});
