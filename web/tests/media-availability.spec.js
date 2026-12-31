import { expect, test } from "./reader-fixture";
import { clip } from "./clip";

const attachment = (id, status, kind = "video") => ({
  id: String(id),
  kind,
  status,
  url: null,
  width: 32,
  height: 18,
});

async function show(page, attachments, reply) {
  const author = { id: "1", handle: "reader", name: "读者" };
  const posts = attachments.map((item, i) => ({
    author,
    kind: "original",
    id: String(i + 10),
    text: "本地片段 " + i,
    createdAt: "2024-04-01T13:05:00Z",
    media: [item],
  }));
  const calls = [];
  await page.clock.install();
  await page.route("**/api/**", (route) => {
    const { pathname, searchParams } = new URL(route.request().url());
    if (pathname === "/api/feed")
      return route.fulfill({
        json: { posts, nextCursor: null, total: posts.length },
      });
    if (pathname === "/api/accounts")
      return route.fulfill({ json: { accounts: [author] } });
    if (pathname === "/api/media-status") {
      const ids = searchParams.get("ids").split(",");
      calls.push(ids);
      return route.fulfill(reply(calls.length, ids));
    }
    if (pathname.startsWith("/api/media/"))
      return route.fulfill({ contentType: "video/webm", body: clip });
    return route.fulfill({
      json: { accounts: 1, posts: posts.length, jobs: [], targets: [] },
    });
  });
  await page.goto("/");
  await expect(page.getByRole("article").first()).toBeVisible();
  return calls;
}

test("一批去重查询等待项，媒体保存后在原位置播放且不再查询", async ({
  page,
}) => {
  const calls = await show(
    page,
    [
      attachment(11, "queued"),
      attachment(11, "queued"),
      attachment(12, "retrying", "image"),
      attachment(13, "failed"),
      attachment(14, "paused"),
      attachment(15, "unavailable"),
      attachment(16, "SECRET"),
      { ...attachment(17, "queued"), url: "/api/media/17" },
    ],
    () => ({
      json: {
        media: [
          {
            id: "11",
            url: "/api/media/11",
            status: "ready",
            width: 32,
            height: 18,
            duration: 15,
          },
          { id: "12", status: "failed", url: "https://invalid.example/SECRET" },
        ],
      },
    }),
  );
  await expect(page.getByText("等待下载")).toHaveCount(2);
  await expect(page.getByText("等待重试")).toHaveCount(1);
  await expect(page.getByText("媒体尚未保存")).toHaveCount(1);
  await page.clock.fastForward(2500);
  await expect(page.locator('video[src="/api/media/11?viewer=1"]')).toHaveCount(2);
  await expect(page.getByText("保存失败")).toHaveCount(2);
  await expect(page.locator("body")).not.toContainText("SECRET");
  await expect(page.locator('[src*="invalid.example"]')).toHaveCount(0);
  await page.clock.fastForward(120000);
  expect(calls).toEqual([["11", "12"]]);
});

test("隐藏页面暂停所有查询，恢复后按间隔重试，错误地址不作播放源", async ({
  page,
}) => {
  const calls = await show(page, [attachment(123, "queued")], (n) =>
    n === 1
      ? { status: 503, json: { error: "SECRET" } }
      : {
          json: {
            media: [{ id: "123", status: "ready", url: "/api/media/999" }],
          },
        },
  );
  const visibility = (hidden) =>
    page.evaluate((value) => {
      Object.defineProperty(document, "hidden", { configurable: true, value });
      document.dispatchEvent(new Event("visibilitychange"));
    }, hidden);
  await visibility(true);
  await page.clock.fastForward(90000);
  expect(calls).toEqual([]);
  await visibility(false);
  const response = page.waitForResponse("**/api/media-status?*");
  await page.clock.fastForward(2500);
  await response;
  await expect.poll(() => calls.length).toBe(1);
  await page.clock.fastForward(5000);
  expect(calls).toHaveLength(1);
  await page.clock.fastForward(120000);
  await expect.poll(() => calls.length).toBe(2);
  await expect(page.getByText("媒体尚未保存")).toBeVisible();
  await expect(page.locator("video")).toHaveCount(0);
  await expect(page.locator("body")).not.toContainText("SECRET");
  await page.clock.fastForward(120000);
  expect(calls).toHaveLength(2);
});

test("已保存的媒体无法播放时明确标为预览错误，不重复提交抓取", async ({ page }) => {
  const calls = await show(page, [{ ...attachment(728, "ready"), url: "/api/media/728" }], () => {
    throw new Error("不应查询下载任务");
  });
  const post = page.getByRole("article").first();
  const video = post.locator("video");
  await expect(video).toHaveJSProperty("paused", false);
  await video.evaluate((v) => {
    v.src = "/api/not-a-video";
    v.load();
  });
  await expect(post).toContainText("已归档 · 预览读取失败");
  await page.clock.fastForward(120000);
  expect(calls).toEqual([]);
});

test("长列表分批限频查询，排在后面的媒体也能更新", async ({ page }) => {
  const items = Array.from({ length: 68 }, (_, i) =>
    attachment(500 + i, "queued"),
  );
  const calls = await show(page, items, (_, ids) => ({
    json: { media: ids.map((id) => ({ id, status: "downloading" })) },
  }));
  await expect(page.getByText("等待下载")).toHaveCount(68);
  await page.clock.fastForward(2500);
  await expect(page.getByText("正在保存")).toHaveCount(64);
  expect(calls).toHaveLength(1);
  await page.clock.fastForward(2500);
  await expect(page.getByText("正在保存")).toHaveCount(68);
  expect(calls.map((batch) => batch.length)).toEqual([64, 4]);
  expect(new Set(calls.flat()).size).toBe(68);
  await page.clock.fastForward(8000);
  expect(calls).toHaveLength(2);
});

test("同一附件重试原因更新并在暂停后停止轮询，只显示已知原因", async ({ page }) => {
  const calls = await show(page, [attachment(722, "queued")], (n) => ({
    json: { media: [{ id: "722", status: n < 3 ? "retrying" : "paused",
      issue: ["upstream_403", "worker_limit", "https://secret.invalid"][n - 1],
    }] },
  }));
  const post = page.getByRole("article").first();
  await page.clock.fastForward(2500);
  await expect(post).toContainText("X 媒体源拒绝访问");
  await page.clock.fastForward(16000);
  await expect(post).toContainText("Worker 资源超限");
  await page.clock.fastForward(16000);
  await expect(post).toContainText("保存已暂停");
  await expect(post).not.toContainText("secret.invalid");
  await page.clock.fastForward(60000);
  expect(calls).toHaveLength(3);
});
