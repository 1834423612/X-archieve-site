import { expect, test } from "@playwright/test";

const author = { id: "7", handle: "lin", name: "林清" };
const post = {
  id: "100",
  author,
  kind: "original",
  createdAt: "2024-08-12T09:00:00Z",
  text: "夏日记录",
  media: [],
};

test.beforeEach(async ({ page }) => {
  await page.route("**/api/**", (route) => {
    const path = new URL(route.request().url()).pathname;
    const data = {
      "/api/feed": { posts: [post] },
      "/api/accounts": { accounts: [author] },
      "/api/accounts/7": { account: author },
      "/api/posts/100": { post, replies: [], versions: [] },
      "/api/status": { posts: 1, accounts: 1, jobs: [], targets: [] },
    };
    return route.fulfill({ json: data[path] || {} });
  });
});

for (const origin of ["时间线", "已关闭的弹窗"]) {
  test(origin + "的提交完成时保留新草稿", async ({ page }) => {
    const { promise, resolve } = Promise.withResolvers();
    await page.route("**/api/crawl", async (route) => {
      await promise;
      await route.fulfill({ json: { queued: 1 } });
    });
    await page.goto("/");
    await expect(page.getByRole("article")).toBeVisible();
    const capture = page.getByRole("button", { name: "备份帖子" });
    const modal = page.getByRole("dialog", { name: "备份帖子" });
    const inline = origin === "时间线";
    if (!inline) await capture.click();
    const first = inline ? page.getByRole("main") : modal;
    await first.getByRole("textbox").fill("@first");
    const submitted = page.waitForRequest("**/api/crawl");
    await first.getByRole("button", { name: "加入队列" }).click();
    await submitted;
    if (!inline) {
      await page.keyboard.press("Escape");
      await expect(modal).toBeHidden();
    }
    await capture.click();
    await modal.getByRole("textbox").fill("@second");
    resolve();
    await expect(page.locator(".archive-toast")).toContainText(
      "已加入 1 个抓取任务",
    );
    await expect(modal.getByRole("textbox")).toHaveValue("@second");
    await modal.getByRole("button", { name: "加入队列" }).click();
    await expect(modal).toBeHidden();
  });
}
