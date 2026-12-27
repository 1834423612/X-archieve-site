import { expect, test } from "@playwright/test";

const code = "fixture-admin";
const postId = "2136454419889946890";
const profile = {
  id: "451",
  kind: "timeline",
  target: "journal",
  action: "profile",
  reason: "protected",
  saved: 0,
  observedAt: "2026-11-14T12:54:00Z",
};
const post = {
  id: "452",
  kind: "status",
  target: postId,
  action: "status",
  reason: "login_required",
  saved: 1,
  observedAt: profile.observedAt,
  lastResult: "ok",
  lastAt: profile.observedAt,
};
const record = {
  id: postId,
  handle: "journal",
  text: "仅自己可见 https://external.invalid/secret",
  createdAt: "2026-02-14T12:30:00Z",
  photos: 2,
  videos: 1,
};
const local = {
  action: "status",
  result: "ok",
  saved: 1,
  more: false,
  posts: [record],
};

async function dashboard(page, options = {}, respond) {
  const calls = [];
  const session = {
    enabled: true,
    interval: 600,
    limit: 6,
    used: 2,
    blocked: null,
    nextAt: null,
    targets: [profile, post],
    ...options,
  };
  await page.route("**/api/**", async (route) => {
    const request = route.request();
    const url = new URL(request.url());
    if (request.method() === "POST" || url.pathname.includes("/private-fx")) {
      const call = [request.method(), url.pathname, request.postDataJSON()];
      calls.push(call);
      if (respond) return respond(route, call, session);
      return route.fulfill({ json: local });
    }
    if (url.pathname === "/api/crawl") {
      const jobs = [
        { ...profile, id: "999", target: "Journal" },
        post,
        { ...post, id: "453", target: "908" },
      ].map((row, i) => ({
        id: row.id,
        mode: row.kind,
        state: "paused",
        provider: "fxembed",
        target: row.target,
        pages: 0,
        attempts: 1,
        maxAttempts: 5,
        updatedAt: profile.observedAt,
        error: ["profile_protected", "post_login_required", "post_restricted"][
          i
        ],
      }));
      return route.fulfill({
        json: {
          jobs,
          counts: { all: 3, active: 0, paused: 3, done: 0 },
          targets: [{ handle: "journal", state: "paused", source: "fxembed" }],
          interval: 6,
          syncSeconds: 3600,
          pageBudget: 25,
          pages: 2,
          page: 1,
          privateFx: session,
          providerCoolingUntil: session.providerCoolingUntil,
        },
      });
    }
    return route.fulfill({
      json: { accounts: [], targets: [], jobs: [], posts: 0 },
    });
  });
  await page.goto("/crawl");
  const main = page.getByRole("main");
  const filter = main.getByRole("button", { name: /需登录 2 项/ });
  await expect(filter).toBeVisible();
  return {
    main,
    filter,
    session,
    calls,
    dialog: page.getByRole("dialog", { name: "个人会话" }),
  };
}

test("需登录筛选跨越队列分页，按账号和精确单帖标记，不推断普通受限错误", async ({
  page,
}) => {
  await page.setViewportSize({ width: 320, height: 760 });
  const { main, filter, calls } = await dashboard(page);
  const rows = main.getByRole("listitem");
  await expect(rows.filter({ hasText: "@Journal" })).toContainText("需登录");
  await expect(rows.filter({ hasText: postId })).toContainText("需登录");
  await expect(rows.filter({ hasText: "帖子 908" })).not.toContainText(
    "需登录",
  );
  await main.getByRole("button", { name: "账号", exact: true }).click();
  await expect(rows.filter({ hasText: "@journal" })).toContainText("需登录");
  await filter.click();
  await expect(filter).toHaveAttribute("aria-pressed", "true");
  await expect(main.getByText("近 24 小时已用 2 / 6 次")).toBeVisible();
  await expect(main.getByText(/每次间隔 10 分钟/)).toBeVisible();
  await expect(
    main.getByRole("button", { name: "下一页", exact: true }),
  ).toHaveCount(0);
  await expect(rows).toHaveCount(2);
  await expect(rows.first()).toContainText("受保护");
  await expect(rows.last()).toContainText("已存 1 条");
  await main.getByRole("button", { name: "刷新抓取状态" }).click();
  expect(
    await page.evaluate(() => document.documentElement.scrollWidth),
  ).toBeLessThanOrEqual(320);
  expect(calls).toEqual([]);
});

test("未启用会话时可手动阅读本地记录，关闭清空管理码和正文，不加载外部资源", async ({
  page,
}) => {
  await page.setViewportSize({ width: 320, height: 660 });
  const { filter, calls, main, dialog } = await dashboard(page, {
    enabled: false,
  });
  await filter.click();
  const open = main.getByRole("button", { name: "查看帖子 " + postId });
  await open.click();
  await expect(dialog).toContainText("未启用");
  const input = dialog.getByLabel("本机管理码", { exact: true });
  const read = dialog.getByRole("button", { name: "读取本地存档" });
  await expect(read).toBeDisabled();
  await input.fill(code);
  await input.press("Enter");
  expect(calls).toEqual([]);
  await read.click();
  await expect(dialog).toContainText(record.text);
  await expect(dialog).toContainText("2 张图片");
  await expect(dialog).toContainText("1 段视频");
  await expect(
    dialog.locator("time[datetime='" + record.createdAt + "']"),
  ).toBeVisible();
  await expect(dialog.locator("img,video,a,iframe")).toHaveCount(0);
  expect(
    await dialog.evaluate((el) => el.scrollWidth <= el.clientWidth),
  ).toBeTruthy();
  await page.keyboard.press("Escape");
  await expect(dialog).toHaveCount(0);
  await open.click();
  await expect(input).toHaveValue("");
  await expect(dialog).not.toContainText(record.text);
  expect(calls).toEqual([
    ["POST", "/api/private-fx/read", { id: post.id, accessCode: code }],
  ]);
  expect(
    await page.evaluate(() =>
      JSON.stringify([location.href, localStorage, sessionStorage]),
    ),
  ).not.toContain(code);
});

test("关闭后旧的本地请求不会覆盖下一位作者", async ({ page }) => {
  let finish;
  const pending = new Promise((resolve) => {
    finish = resolve;
  });
  const { main, filter, calls, dialog } = await dashboard(
    page,
    {},
    async (route) => {
      await pending;
      await route.fulfill({ json: local });
    },
  );
  await filter.click();
  await main.getByRole("button", { name: "查看帖子 " + postId }).click();
  await dialog.getByLabel("本机管理码", { exact: true }).fill(code);
  await dialog.getByRole("button", { name: "读取本地存档" }).click();
  await expect.poll(() => calls.length).toBe(1);
  await dialog.getByRole("button", { name: "关闭个人会话" }).click();
  await main.getByRole("button", { name: "查看账号 @journal" }).click();
  const response = page.waitForResponse("**/api/private-fx/read");
  finish();
  await response;
  await expect(dialog).toContainText("@journal");
  await expect(dialog).not.toContainText(record.text);
  await expect(dialog.getByLabel("本机管理码", { exact: true })).toHaveValue(
    "",
  );
});

const hourly = {
  interval: 180,
  limit: 24,
  used: 5,
  hourlyLimit: 6,
  hourlyUsed: 1,
};
const future = "2099-01-01T01:03:00Z";

test("个人会话每次查询都需再确认，验证资料后不自动读取时间线", async ({
  page,
}) => {
  await page.setViewportSize({ width: 320, height: 700 });
  const { calls, main, dialog } = await dashboard(
    page,
    hourly,
    (route, call, session) => {
      session.targets = [
        { ...profile, action: "timeline", lastResult: "ok" },
        post,
      ];
      Object.assign(session, {
        blocked: "interval",
        nextAt: future,
        used: 6,
        hourlyUsed: 2,
      });
      return route.fulfill({
        json: {
          result: "ok",
          saved: 0,
          posts: [],
          more: false,
          action: "profile",
        },
      });
    },
  );
  await main
    .getByRole("listitem")
    .filter({ hasText: "@Journal" })
    .getByRole("button", { name: "需登录" })
    .click();
  await expect(dialog).toContainText("近 1 小时已用 1 / 6 次");
  await expect(dialog).toContainText("近 24 小时已用 5 / 24 次");
  await expect(dialog).toContainText("每次间隔 3 分钟");
  const start = dialog.getByRole("button", { name: "验证账号" });
  await expect(start).toBeDisabled();
  await dialog.getByLabel("本机管理码", { exact: true }).fill(code);
  await start.click();
  await expect(dialog).toContainText("本次仅验证账号");
  const confirm = dialog.getByRole("button", { name: "确认查询一次" });
  await expect(confirm).toBeDisabled();
  await dialog.getByRole("checkbox").check();
  await dialog.getByRole("button", { name: "取消" }).click();
  await start.click();
  await expect(confirm).toBeDisabled();
  expect(calls).toEqual([]);
  await dialog.getByRole("checkbox").check();
  await confirm.click();
  await expect(dialog).toContainText("账号已验证");
  await expect(dialog).toContainText("查询间隔内");
  await expect(
    dialog.getByRole("button", { name: "查询时间线首页" }),
  ).toBeDisabled();
  await expect(dialog.locator("time[datetime='" + future + "']")).toBeVisible();
  expect(
    await dialog.evaluate((el) => el.scrollWidth <= el.clientWidth),
  ).toBeTruthy();
  expect(calls).toEqual([
    [
      "POST",
      "/api/private-fx/query",
      { id: profile.id, accessCode: code, action: "profile", confirm: true },
    ],
  ]);
});

for (const action of ["timeline", "next", "status"]) {
  test(action + " 只查一次，更多页面也不自动跟进", async ({ page }) => {
    const target = action === "status" ? post : { ...profile, action };
    const { filter, main, dialog, calls } = await dashboard(
      page,
      { ...hourly, targets: [target, { ...post, id: "991", target: "100" }] },
      (route, call, session) => {
        Object.assign(session, { blocked: "interval", nextAt: future });
        return route.fulfill({
          json: { ...local, action, more: action !== "status" },
        });
      },
    );
    await filter.click();
    await main
      .getByRole("button", {
        name: action === "status" ? "查看帖子 " + postId : "查看账号 @journal",
      })
      .click();
    await dialog.getByLabel("本机管理码", { exact: true }).fill(code);
    await dialog
      .getByRole("button", {
        name: {
          timeline: "查询时间线首页",
          next: "查询下一页",
          status: "查询单帖",
        }[action],
      })
      .click();
    await dialog.getByRole("checkbox").check();
    await dialog.getByRole("button", { name: "确认查询一次" }).click();
    await expect(dialog).toContainText(record.text);
    await expect(dialog).toContainText("查询间隔内");
    if (action !== "status")
      await expect(dialog).toContainText("下一页需手动查询");
    expect(calls).toEqual([
      [
        "POST",
        "/api/private-fx/query",
        { id: target.id, accessCode: code, action, confirm: true },
      ],
    ]);
  });
}

test("按小时、按日、会话失效和全局冷却都阻止线上请求，仍能查看本地存档", async ({
  page,
}) => {
  const { main, filter, dialog, calls, session } = await dashboard(page, {
    ...hourly,
    blocked: "quota",
    hourlyUsed: 6,
    nextAt: future,
  });
  await filter.click();
  const open = main.getByRole("button", { name: "查看帖子 " + postId });
  for (const [data, reason] of [
    [{}, "已用完 1 小时额度"],
    [{ hourlyUsed: 1, used: 24 }, "已用完 24 小时额度"],
    [{ blocked: "session", used: 2 }, "重新离线加密"],
    [{ blocked: null, providerCoolingUntil: future }, "全局限流等待"],
  ]) {
    Object.assign(session, data);
    const refetched = page.waitForResponse(/\/api\/crawl\?/);
    await main.getByRole("button", { name: "刷新抓取状态" }).click();
    await refetched;
    await open.click();
    await expect(dialog).toContainText(reason);
    await dialog.getByLabel("本机管理码", { exact: true }).fill(code);
    await expect(
      dialog.getByRole("button", { name: "查询单帖" }),
    ).toBeDisabled();
    await expect(
      dialog.getByRole("button", { name: "读取本地存档" }),
    ).toBeEnabled();
    await page.keyboard.press("Escape");
    await expect(dialog).toHaveCount(0);
  }
  expect(calls).toEqual([]);
});

test("线上请求遇到限流只刷新本地状态，不重复提交", async ({ page }) => {
  const { main, filter, dialog, calls } = await dashboard(
    page,
    hourly,
    (route, call, session) => {
      Object.assign(session, { blocked: "rate", nextAt: future });
      return route.fulfill({
        status: 429,
        json: { error: "请等待来源恢复。" },
      });
    },
  );
  await filter.click();
  await main.getByRole("button", { name: "查看帖子 " + postId }).click();
  await dialog.getByLabel("本机管理码", { exact: true }).fill(code);
  await dialog.getByRole("button", { name: "查询单帖" }).click();
  await dialog.getByRole("checkbox").check();
  await dialog.getByRole("button", { name: "确认查询一次" }).click();
  await expect(dialog.getByRole("alert")).toContainText("请等待来源恢复。");
  await expect(dialog).toContainText("个人会话已限流");
  await expect(dialog.getByRole("button", { name: "查询单帖" })).toBeDisabled();
  expect(calls).toHaveLength(1);
});
