import { test, expect } from "./reader-fixture";
import { createHash } from "node:crypto";
import {
  ZipWriter,
  Uint8ArrayReader,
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
      case "/api/feed":
        return ok({ posts: [], total: 0, nextCursor: null });
      case "/api/personal/bindings":
        return ok({ items: [], requests: [] });
      case "/api/personal/import/checkpoint":
        return ok({ resume: null });
      case "/api/personal/import/progress":
        return ok({ batches: [], media: [] });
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

const chunkSize = 4 * 1024 * 1024;

async function mediaArchive() {
  const writer = new ZipWriter(new Uint8ArrayWriter(), {
    useWebWorkers: false,
  });
  await writer.add(
    "data/account.js",
    new TextReader(
      JSON.stringify([
        {
          account: {
            username: "owner",
            accountId: "123",
            accountDisplayName: "小明",
          },
        },
      ]),
    ),
  );
  await writer.add(
    "data/tweets.js",
    new TextReader(
      JSON.stringify([
        { tweet: { id_str: "100", full_text: "可重复读取的导出" } },
      ]),
    ),
  );
  await writer.add(
    "data/tweets_media/100-video.mp4",
    new Uint8ArrayReader(new Uint8Array(chunkSize + 12)),
  );
  return {
    name: "archive.zip",
    mimeType: "application/zip",
    buffer: Buffer.from(await writer.close()),
  };
}

for (const reload of [false, true]) {
  test(
    "ZIP 暂停会中止请求，" +
      (reload ? "无 Web Crypto 时刷新后重选" : "保留预览后继续") +
      "只发送未完成的分片",
    async ({ page }) => {
      if (reload) {
        await page.addInitScript(() => {
          Object.defineProperty(window.crypto, "subtle", { value: undefined });
        });
      }
      const uploads = await open(page);
      const file = await mediaArchive();
      const offsets = [];
      let digest, upload;
      const completions = [];
      await page.route("**/api/personal/**", async (route) => {
        const req = route.request();
        const { pathname, searchParams } = new URL(req.url());
        if (pathname === "/api/personal/import/checkpoint") {
          const completed = completions.length > 0;
          return route.fulfill({
            json: {
              resume: upload
                ? {
                    uid: "123",
                    handle: "owner",
                    records: 15,
                    files: completed ? 3 : 2,
                    bytes: 8000000,
                    partialBytes: completed ? 0 : chunkSize,
                    updatedAt: "2026-01-01T12:00:00Z",
                    completed,
                  }
                : null,
            },
          });
        }
        if (pathname === "/api/personal/import/complete") {
          completions.push(req.postDataJSON());
          return route.fulfill({ json: { ok: true } });
        }
        if (pathname === "/api/personal/import/progress") {
          const body = req.postDataJSON();
          return route.fulfill({
            json: {
              batches: body.batches.filter((key) => key === digest),
              media: upload
                ? body.media.map(({ post, slot }) => ({
                    post,
                    slot,
                    upload,
                    received: [0],
                    complete: false,
                  }))
                : [],
            },
          });
        }
        if (pathname === "/api/personal/import") {
          digest = createHash("sha256")
            .update(req.postDataBuffer())
            .digest("hex");
        }
        if (pathname.startsWith("/api/personal/media/")) {
          const offset = Number(searchParams.get("offset"));
          offsets.push(offset);
          upload = searchParams.get("upload");
          expect(upload).toMatch(/^[0-9a-f]{64}$/);
          expect(searchParams.get("part")).toEqual(
            createHash("sha256")
              .update(Buffer.alloc(offset === 0 ? chunkSize : 12))
              .digest("hex"),
          );
          return route.fulfill({ json: { complete: offset === chunkSize } });
        }
        return route.fallback();
      });
      // Hold only the first attempt at the second chunk. A pause must actually
      // abort the transport, not merely hide the progress indicator.
      await page.evaluate((size) => {
        const fetch = window.fetch;
        window.fetch = (input, init) => {
          const url = new URL(input, location.href);
          if (
            !window.heldPart &&
            url.pathname.startsWith("/api/personal/media/") &&
            url.searchParams.get("offset") === String(size)
          ) {
            window.heldPart = true;
            return new Promise((_, reject) => {
              init.signal.addEventListener(
                "abort",
                () => {
                  window.partAborted = true;
                  reject(init.signal.reason);
                },
                { once: true },
              );
            });
          }
          return fetch.call(window, input, init);
        };
      }, chunkSize);
      const input = page.locator('input[type="file"]').first();
      const confirm = page.getByRole("button", { name: "确认导入" });
      await input.setInputFiles(file);
      await confirm.click();
      await expect.poll(() => offsets).toEqual([0]);
      await expect.poll(() => page.evaluate(() => window.heldPart)).toBe(true);
      const bar = page.getByRole("progressbar", { name: "导入进度" });
      await expect(bar).toBeVisible();
      const leaveGuard = () =>
        page.evaluate(
          () =>
            !window.dispatchEvent(
              new Event("beforeunload", { cancelable: true }),
            ),
        );
      expect(await leaveGuard()).toBe(true);
      if (!reload) {
        const pageErrors = [];
        page.on("pageerror", (error) => pageErrors.push(error.message));
        await page
          .getByRole("navigation", { name: "主导航" })
          .getByRole("link", { name: "喜欢" })
          .click();
        await page.waitForURL("**/likes");
        await expect(bar).toHaveCount(0);
        expect(await leaveGuard()).toBe(true);
        await page.goBack();
        await expect(bar).toBeVisible();
        expect(await page.evaluate(() => window.partAborted)).toBeFalsy();
        expect(pageErrors).toEqual([]);
      }
      await page.getByRole("button", { name: "暂停", exact: true }).click();
      const resume = page.getByRole("button", { name: "继续导入" });
      await expect(resume).toBeVisible();
      expect(await page.evaluate(() => window.partAborted)).toBe(true);
      expect(await leaveGuard()).toBe(false);
      expect(completions).toEqual([]);
      await expect(page.getByText(/小明.*@owner/).first()).toBeVisible();
      if (reload) {
        await page.reload();
        const saved = page.getByRole("region", { name: "最近导入" });
        await expect(saved).toContainText("@owner");
        await expect(saved).toContainText("15 条记录");
        await expect(saved).toContainText("2 个媒体");
        await expect(saved).toContainText("4 MiB");
        const chooser = page.waitForEvent("filechooser");
        await saved.getByRole("button", { name: "继续上次导入" }).click();
        await (await chooser).setFiles(file);
        await page.getByRole("button", { name: "确认续传" }).click();
      } else {
        await resume.click();
      }
      await expect(bar).toHaveAttribute("aria-valuenow", "100");
      await expect(page.getByText(/已导入 @owner.*复用 1 个/)).toBeVisible();
      expect(uploads).toHaveLength(1);
      expect(offsets).toEqual([0, chunkSize]);
      await expect.poll(() => completions).toEqual([{ uid: "123" }]);
      if (reload) {
        await page.reload();
        const saved = page.getByRole("region", { name: "最近导入" });
        await expect(saved).toContainText("上次已导入");
        await expect(saved).toContainText("3 个媒体");
        await expect(
          saved.getByRole("button", { name: "继续上次导入" }),
        ).toHaveCount(0);
      }
    },
  );
}

test("取消预览不上传，进度查询失败后原地重试", async ({ page }) => {
  const uploads = await open(page);
  const file = await mediaArchive();
  const input = page.locator('input[type="file"]').first();
  const select = page.getByRole("button", { name: "选择 X 导出包" });
  await input.setInputFiles(file);
  const confirm = page.getByRole("button", { name: "确认导入" });
  await expect(confirm).toBeVisible();
  await page.getByRole("button", { name: "取消", exact: true }).click();
  await expect(select).toBeVisible();
  expect(uploads).toHaveLength(0);
  await input.setInputFiles(file);
  await page.getByRole("checkbox", { name: /同时导入/ }).uncheck();
  await page.route(
    "**/api/personal/import/progress",
    (route) =>
      route.fulfill({ status: 403, json: { error: "暂时不能查询导入进度" } }),
    { times: 1 },
  );
  await confirm.click();
  await expect(page.getByRole("main").getByRole("alert")).toContainText(
    "暂时不能查询导入进度",
  );
  expect(uploads).toHaveLength(0);
  await page.getByRole("button", { name: "重试导入" }).click();
  await expect(page.getByText(/已导入 @owner/)).toBeVisible();
  expect(uploads).toHaveLength(1);
});

test("切网后连续复查失败先隐藏资料，原账号恢复后无需重选 ZIP", async ({ page }) => {
  await open(page);
  await page.route("**/api/personal/media/**", (route) =>
    route.fulfill({ json: { complete: true } }),
  );
  await page.evaluate(() => {
    const fetch = window.fetch;
    window.offlineCheck = true;
    window.fetch = (input, init) => {
      if (input === "/api/auth/session" && window.offlineCheck)
        return Promise.resolve(Response.json({}, { status: 503 }));
      if (input === "/api/personal/import/progress" && window.offlineCheck) {
        window.uploadPending = true;
        return new Promise((_, reject) => {
          init.signal.addEventListener("abort", () => {
            window.uploadAborted = true;
            reject(init.signal.reason);
          }, { once: true });
        });
      }
      return fetch.call(window, input, init);
    };
  });
  await page.locator('input[type="file"]').first().setInputFiles(await mediaArchive());
  await page.getByRole("button", { name: "确认导入" }).click();
  await expect.poll(() => page.evaluate(() => window.uploadPending)).toBe(true);
  await page.evaluate(() => document.dispatchEvent(new Event("visibilitychange")));
  await expect(page.getByText(/无法确认登录状态/)).toBeVisible();
  await expect(page.getByRole("progressbar")).toHaveCount(0);
  await expect.poll(() => page.evaluate(() => window.uploadAborted)).toBe(true);
  await page.evaluate(() => {
    window.offlineCheck = false;
    window.dispatchEvent(new Event("online"));
  });
  await expect(page.getByRole("button", { name: "继续导入" })).toBeVisible();
  await page.getByRole("button", { name: "继续导入" }).click();
  await expect(page.getByText(/已导入 @owner/)).toBeVisible();
});

test("上传中登录复查短暂故障不会卸载，明确失效时停止并移除离开提示", async ({
  page,
}) => {
  await open(page);
  await page.evaluate(() => {
    const fetch = window.fetch;
    window.rechecks = 0;
    window.fetch = (input, init) => {
      if (input === "/api/auth/session") {
        if (++window.rechecks === 1)
          return Promise.resolve(
            Response.json({ error: "暂时不可用" }, { status: 503 }),
          );
      }
      if (input === "/api/personal/import/progress") {
        window.pendingImport = true;
        return new Promise((_, reject) => {
          init.signal.addEventListener(
            "abort",
            () => {
              window.importStopped = true;
              reject(init.signal.reason);
            },
            { once: true },
          );
        });
      }
      return fetch.call(window, input, init);
    };
  });
  await page
    .locator('input[type="file"]')
    .first()
    .setInputFiles(await mediaArchive());
  await page.getByRole("button", { name: "确认导入" }).click();
  await expect.poll(() => page.evaluate(() => window.pendingImport)).toBe(true);
  await page.evaluate(() =>
    document.dispatchEvent(new Event("visibilitychange")),
  );
  await expect.poll(() => page.evaluate(() => window.rechecks)).toBe(2);
  expect(await page.evaluate(() => window.importStopped)).toBeFalsy();
  const bar = page.getByRole("progressbar", { name: "导入进度" });
  await expect(bar).toBeVisible();
  await page.evaluate(() =>
    window.dispatchEvent(new Event("archive-session-expired")),
  );
  await expect(bar).toHaveCount(0);
  await expect.poll(() => page.evaluate(() => window.importStopped)).toBe(true);
  expect(
    await page.evaluate(() =>
      window.dispatchEvent(new Event("beforeunload", { cancelable: true })),
    ),
  ).toBe(true);
});
