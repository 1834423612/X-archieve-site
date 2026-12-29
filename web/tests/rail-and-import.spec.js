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
      await popup.getByRole("link", { name: "用户管理" }).focus();
      await page.keyboard.press("End");
      await expect(
        popup.getByRole("button", { name: "固定设置和隐私" }),
      ).toBeFocused();
      await page.keyboard.press("Escape");
      await expect(popup).toBeHidden();
      await more.click();
      await page.mouse.click(width - 12, height / 2);
      await expect(popup).toBeHidden();
    },
  );
}

for (const width of [680, 1440]) {
  test(width + "px 矮屏仅中间的导航列表滚动，已固定的设置和更多留在底部", async ({ page }) => {
    await page.setViewportSize({ width, height: 386 });
    await open(page);
    const rail = page.getByRole("complementary", { name: "站点导航" });
    const nav = rail.getByRole("navigation", { name: "主导航" });
    const more = nav.getByRole("button", { name: "更多", exact: true });
    await expect(more).toBeInViewport({ ratio: 1 });
    await more.click();
    await page.getByRole("button", { name: "固定设置和隐私" }).click();
    const settings = nav.getByRole("button", { name: "设置和隐私", exact: true });
    const fixed = [
      rail.getByRole("link", { name: "备份站首页" }),
      settings,
      more,
      rail.getByRole("button", { name: "备份帖子" }),
      rail.getByRole("button", { name: "账号菜单" }),
    ];
    for (const item of fixed) await expect(item).toBeInViewport({ ratio: 1 });
    const boxes = () => Promise.all(fixed.map((item) => item.boundingBox()));
    const initial = await boxes();
    const home = nav.getByRole("link", { name: "主页", exact: true });
    await home.hover();
    await page.mouse.wheel(0, 840);
    await expect(nav.getByRole("link", { name: "离线包" })).toBeInViewport({ ratio: 1 });
    await expect(home).not.toBeInViewport();
    expect(await boxes()).toEqual(initial);
    expect(await page.evaluate(() => window.scrollY)).toBe(0);
    await settings.click();
    await expect(page.getByRole("dialog", { name: "设置" })).toBeVisible();
    await page.keyboard.press("Escape");
    await more.click();
    const popup = page.getByRole("group", { name: "更多功能" });
    await expect(popup).toBeInViewport({ ratio: 1 });
    await popup.getByRole("button", { name: "取消固定设置和隐私" }).click();
    await expect(settings).toBeHidden();
  });
}

test.describe("触屏设置", () => {
  test.use({ hasTouch: true, isMobile: true, viewport: { width: 360, height: 760 } });
  test("打开设置时搜索框从未抢焦，轻触后仍可搜索", async ({ page }) => {
    await open(page);
    await page.evaluate(() => {
      window.settingsInputs = [];
      document.addEventListener("focusin", ({ target }) => {
        if (target.matches('dialog[aria-label="设置"] input'))
          window.settingsInputs.push(target.type);
      });
    });
    await page.getByRole("button", { name: "打开导航" }).tap();
    await page.getByRole("dialog", { name: "备份站导航" })
      .getByRole("button", { name: "设置", exact: true }).tap();
    const modal = page.getByRole("dialog", { name: "设置" });
    const search = modal.getByRole("searchbox", { name: "搜索设置" });
    await expect(modal).toBeVisible();
    await expect(search).not.toBeFocused();
    expect(await page.evaluate(() => window.settingsInputs)).toEqual([]);
    await search.tap();
    await expect(search).toBeFocused();
    await search.fill("颜色");
    await expect(modal.getByRole("button", { name: "外观", exact: true })).toBeVisible();
  });
});

test("图钉按账号记住一级入口，取消固定后回到更多", async ({ page }) => {
  await open(page);
  const nav = page.getByRole("navigation", { name: "主导航" });
  const more = nav.getByRole("button", { name: "更多", exact: true });
  const link = nav.getByRole("link", { name: "用户管理" });
  await more.click();
  await page.getByRole("button", { name: "固定用户管理", exact: true }).click();
  await expect(more).toHaveAttribute("aria-expanded", "false");
  await expect(link).toBeVisible();
  await page.reload();
  await expect(link).toBeVisible();
  await more.click();
  await page.getByRole("button", { name: "取消固定用户管理" }).click();
  await expect(link).toBeHidden();
  await more.click();
  await expect(link).toBeVisible();
  await page.keyboard.press("Escape");
  await page.getByRole("button", { name: "账号菜单" }).click();
  const account = page.getByRole("group", { name: "当前账号" });
  await expect(account).toContainText("tester");
  await account.getByRole("button", { name: "管理账号" }).click();
  await expect(page.getByRole("dialog", { name: "设置" })).toBeVisible();
});

for (const width of [360, 1440]) {
  test(
    width + "px 在设置中搜索、预览外观、返回和检查密码输入",
    async ({ page }) => {
      await page.setViewportSize({ width, height: 790 });
      await open(page);
      await page.keyboard.press("Shift+?");
      const modal = page.getByRole("dialog", { name: "设置" });
      const search = modal.getByRole("searchbox");
      await search.fill("颜色");
      await search.press("Enter");
      await modal.getByRole("button", { name: "紫色" }).click();
      await expect(page.locator("html")).toHaveAttribute(
        "data-accent",
        "purple",
      );
      await modal.getByRole("slider").press("End");
      await expect(page.locator("html")).toHaveAttribute("data-size", "5");
      await modal.getByRole("button", { name: "安全和访问" }).click();
      await modal.getByRole("button", { name: /更改密码/ }).click();
      await modal.getByLabel("当前密码").fill("old-password-fixture");
      await modal
        .getByLabel("新密码", { exact: true })
        .fill("new-password-fixture");
      await modal.getByLabel("确认新密码").fill("not-same-fixture");
      await modal.getByRole("button", { name: "保存新密码" }).click();
      await expect(modal.getByRole("alert")).toContainText("不一致");
      await modal.getByRole("button", { name: "返回上一级" }).click();
      await expect(
        modal.getByRole("heading", { name: "安全和访问" }),
      ).toBeVisible();
      await page.reload();
      await expect(page.locator("html")).toHaveAttribute("data-size", "5");
      await expect(page.locator("html")).toHaveAttribute(
        "data-accent",
        "purple",
      );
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
