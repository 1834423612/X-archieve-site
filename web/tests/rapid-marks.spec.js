import { expect, test } from "./reader-fixture";

async function delayedLike(page) {
  const post = {
    id: "61",
    kind: "original",
    text: "傍晚的河岸",
    author: { id: "7", handle: "river", name: "河岸" },
    createdAt: "2026-01-01T12:00:00Z",
    media: [
      {
        id: "90",
        kind: "image",
        width: 400,
        height: 300,
        url: "/api/media/90",
      },
    ],
    liked: false,
    bookmarked: false,
  };
  const hold = Promise.withResolvers();
  let first,
    committed = false;
  await page.route("**/api/**", async (route) => {
    const req = route.request();
    const { pathname } = new URL(req.url());
    if (pathname === "/api/posts/61/marks" && req.method() === "PUT") {
      const changes = req.postDataJSON();
      // Only the first write stalls. If a later write races it, the server
      // will expose the stale value when the first request finally commits.
      if (!first) {
        first = changes;
        await hold.promise;
        committed = true;
      }
      Object.assign(post, changes);
      return route.fulfill({ json: { ok: true } });
    }
    if (pathname === "/api/media/90")
      return route.fulfill({
        contentType: "image/svg+xml",
        body: '<svg xmlns="http://www.w3.org/2000/svg" width="400" height="300"><rect width="400" height="300" fill="teal"/></svg>',
      });
    const data = {
      "/api/posts/61": { post, replies: [], versions: [] },
      "/api/feed": { posts: [post], nextCursor: null, total: 1 },
      "/api/accounts": { accounts: [post.author] },
      "/api/status": { posts: 1, accounts: 1, targets: [], jobs: [] },
    };
    return route.fulfill({ json: data[pathname] ?? {} });
  });
  await page.goto("/");
  return {
    sent: () => first?.liked,
    bookmarkWhileLikePending: () => (committed ? null : post.bookmarked),
    release: hold.resolve,
    saved: () =>
      committed && { liked: post.liked, bookmarked: post.bookmarked },
  };
}

const button = (root, name) => root.getByRole("button", { name, exact: true });

async function exercise(page, touch) {
  const save = await delayedLike(page);
  const press = (element) => (touch ? element.tap() : element.click());
  const viewer = page.getByRole("dialog", { name: "媒体查看器" });
  const actions = touch
    ? viewer.getByRole("group", { name: "帖子操作" })
    : viewer.getByRole("complementary", { name: "帖子和回复" });
  await press(button(page, "查看图片 1"));
  const toggle = (name) => press(button(actions, name));
  const expectFinal = async (root) => {
    await expect(button(root, "喜欢这条帖子")).toHaveAttribute(
      "aria-pressed",
      "false",
    );
    await expect(button(root, touch ? "加入书签" : "移除书签")).toHaveAttribute(
      "aria-pressed",
      String(!touch),
    );
  };
  try {
    await toggle("喜欢这条帖子");
    await expect.poll(save.sent).toBe(true);
    await expect(button(actions, "取消喜欢")).toBeEnabled({ timeout: 1000 });
    await expect(button(actions, "加入书签")).toBeEnabled({ timeout: 1000 });
    await toggle("取消喜欢");
    await expect(button(actions, "喜欢这条帖子")).toHaveAttribute(
      "aria-pressed",
      "false",
    );
    await toggle("加入书签");
    await expect(button(actions, "移除书签")).toHaveAttribute(
      "aria-pressed",
      "true",
    );
    // Check the server's actual writes while the like is still in flight.
    await expect.poll(save.bookmarkWhileLikePending).toBe(true);
    if (touch) {
      await toggle("移除书签");
      await expect.poll(save.bookmarkWhileLikePending).toBe(false);
    }
    await expectFinal(actions);
  } finally {
    save.release();
  }
  await expect.poll(save.saved).toEqual({ liked: false, bookmarked: !touch });
  await expectFinal(actions);
  await press(button(viewer, "关闭媒体"));
  await expect(page).toHaveURL(/\/$/);
  await expectFinal(page.getByRole("article"));
  await page.reload();
  await expectFinal(page.getByRole("article"));
}

test("桌面放大预览在点赞保存中仍可立即撤销并独立加入书签", async ({ page }) => {
  await exercise(page, false);
});

test.describe("触屏放大预览", () => {
  test.use({
    isMobile: true,
    hasTouch: true,
    viewport: { width: 390, height: 844 },
  });
  test("点赞保存中可以撤销点赞、加入再移除书签，刷新后保留最终状态", async ({
    page,
  }) => {
    await exercise(page, true);
  });
});
