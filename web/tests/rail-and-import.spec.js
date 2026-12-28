import { test, expect } from "./reader-fixture";
import {
  ZipWriter,
  Uint8ArrayWriter,
  TextReader,
} from "@zip.js/zip.js/index-native.js";

async function open(page) {
  const uploads = [];
  await page.route("**/api/**", async (route) => {
    const req = route.request();
    const url = new URL(req.url());
    const ok = (json) => route.fulfill({ json });
    switch (url.pathname) {
      case "/api/status":
        return ok({ posts: 0, accounts: 0, jobs: [], targets: [] });
      case "/api/accounts":
        return ok({ accounts: [] });
      case "/api/personal/bindings":
        return ok({ items: [], requests: [] });
      case "/api/personal/import":
        uploads.push(req.postDataJSON());
        return ok({ added: uploads.at(-1).entries.length, updated: 0 });
      case "/api/personal/library": {
        const account = uploads.at(-1);
        const entries =
          account?.entries.filter(
            (row) =>
              row.kind === url.searchParams.get("kind") &&
              row.text.includes(url.searchParams.get("q") || ""),
          ) || [];
        return ok({
          accounts: account ? [account] : [],
          entries,
          total: entries.length,
          pageSize: 30,
        });
      }
      default:
        return ok({});
    }
  });
  await page.goto("/account-import");
  await expect(
    page.getByRole("button", { name: "选择 X 导出包" }),
  ).toBeVisible();
  return uploads;
}

for (const [width, height] of [
  [1440, 826],
  [1280, 720],
  [680, 386],
]) {
  test(
    width + "px 侧栏更多浮层在视口内，支持键盘与点按外部关闭",
    async ({ page }) => {
      await page.setViewportSize({ width, height });
      await open(page);
      const nav = page.getByRole("navigation", { name: "主导航" });
      const more = nav.getByRole("button", { name: "更多", exact: true });
      const popup = page.getByRole("group", { name: "更多功能" });
      if (width > 680) {
        const home = await nav
          .getByRole("link", { name: "主页" })
          .boundingBox();
        const search = await nav
          .getByRole("link", { name: "探索" })
          .boundingBox();
        expect(search.y - home.y).toBe(48);
        expect(
          Math.round(
            (
              await page
                .getByRole("button", { name: "备份帖子", exact: true })
                .boundingBox()
            ).width,
          ),
        ).toBe(232);
      }
      await more.click();
      await expect(popup).toBeInViewport({ ratio: 1 });
      await expect(more).toHaveAttribute("aria-expanded", "true");
      await popup.getByRole("link", { name: "用户权限" }).focus();
      await page.keyboard.press("End");
      await expect(
        popup.getByRole("button", { name: "设置和隐私" }),
      ).toBeFocused();
      await page.keyboard.press("Escape");
      await expect(popup).toBeHidden();
      await more.click();
      await page.mouse.click(width - 12, height / 2);
      await expect(popup).toBeHidden();
    },
  );
}

for (const width of [360, 1440]) {
  test(
    width + "px 个人 ZIP 先在本地预览，确认后只上传选定记录并可筛选阅读",
    async ({ page }) => {
      await page.setViewportSize({ width, height: 820 });
      const uploads = await open(page);
      const writer = new ZipWriter(new Uint8ArrayWriter(), {
        useWebWorkers: false,
      });
      for (const [key, rows] of [
        [
          "account",
          [
            {
              account: {
                username: "owner",
                accountId: "123",
                accountDisplayName: "小明",
                email: "never-send",
              },
            },
          ],
        ],
        [
          "tweets",
          [{ tweet: { id_str: "100", full_text: "个人导出的一段文字" } }],
        ],
        ["like", [{ like: { tweetId: "200", fullText: "喜欢的文章" } }]],
        ["direct-messages", [{ secret: "never-send" }]],
      ]) {
        await writer.add(
          "data/" + key + ".js",
          new TextReader(
            "window.YTD." + key + ".part0 = " + JSON.stringify(rows),
          ),
        );
      }
      await page
        .locator('input[type="file"]')
        .first()
        .setInputFiles({
          name: "archive.zip",
          mimeType: "application/zip",
          buffer: Buffer.from(await writer.close()),
        });
      await expect(page.getByText(/小明.*@owner/).first()).toBeVisible();
      expect(uploads).toEqual([]);
      await page.getByRole("button", { name: "确认导入" }).click();
      const library = page.getByRole("region", { name: "我的导出记录" });
      await expect(library).toContainText("个人导出的一段文字");
      expect(uploads).toHaveLength(1);
      expect(JSON.stringify(uploads)).not.toContain("never-send");
      await library.getByRole("button", { name: "喜欢", exact: true }).click();
      await expect(library).toContainText("喜欢的文章");
      await library.getByRole("searchbox").fill("别的文字");
      await library.getByRole("searchbox").press("Enter");
      await expect(library).toContainText("没有匹配的记录");
      expect(
        await page.evaluate(() => document.documentElement.scrollWidth),
      ).toBe(width);
    },
  );
}
