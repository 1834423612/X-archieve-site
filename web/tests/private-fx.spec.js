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
  postId,
  authorId: "12345",
  observedAt: profile.observedAt,
  lastResult: "ok",
  lastAt: profile.observedAt,
};
const archived = {
  action: "status",
  result: "ok",
  saved: 1,
  more: false,
  authorId: post.authorId,
  postId,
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
      return route.fulfill({ json: archived });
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
    const author = {
      id: post.authorId,
      handle: profile.target,
      name: "Journal",
      count: 1,
    };
    const saved = {
      id: postId,
      author,
      text: "已归档的示例内容",
      kind: "original",
      media: [],
      createdAt: profile.observedAt,
    };
    const pages = {
      ["/api/accounts/" + author.id]: { account: author },
      "/api/feed": { posts: [saved], total: 1 },
      ["/api/posts/" + postId]: { post: saved, replies: [], versions: [] },
    };
    return route.fulfill({
      json: pages[url.pathname] ?? {
        accounts: [],
        targets: [],
        jobs: [],
        posts: 0,
      },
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

test("停用会话仍可直接访问普通归档，无需管理码，关闭查询窗口清空输入", async ({
  page,
}) => {
  await page.setViewportSize({ width: 320, height: 660 });
  const { filter, calls, main, dialog } = await dashboard(page, {
    enabled: false,
  });
  await filter.click();
  const open = main.getByRole("button", { name: "查看帖子 " + postId });
  const href = "/posts/" + postId;
  await expect(
    main.getByRole("link", { name: "查看归档帖子" }),
  ).toHaveAttribute("href", href);
  await open.click();
  await expect(dialog).toContainText("未启用");
  await expect(
    dialog.getByRole("link", { name: "查看归档帖子" }),
  ).toHaveAttribute("href", href);
  await expect(
    dialog.getByRole("button", { name: "读取本地存档" }),
  ).toHaveCount(0);
  const input = dialog.getByLabel("本机管理码", { exact: true });
  await input.fill(code);
  await input.press("Enter");
  expect(calls).toEqual([]);
  expect(
    await dialog.evaluate((el) => el.scrollWidth <= el.clientWidth),
  ).toBeTruthy();
  await page.keyboard.press("Escape");
  await expect(dialog).toHaveCount(0);
  await open.click();
  await expect(input).toHaveValue("");
  expect(calls).toEqual([]);
  expect(
    await page.evaluate(() =>
      JSON.stringify([location.href, localStorage, sessionStorage]),
    ),
  ).not.toContain(code);
});

test("关闭后旧的查询结果不会覆盖下一位作者", async ({ page }) => {
  let finish;
  const pending = new Promise((resolve) => {
    finish = resolve;
  });
  const { main, filter, calls, dialog } = await dashboard(
    page,
    {},
    async (route) => {
      await pending;
      await route.fulfill({ json: archived });
    },
  );
  await filter.click();
  await main.getByRole("button", { name: "查看帖子 " + postId }).click();
  await dialog.getByLabel("本机管理码", { exact: true }).fill(code);
  await dialog.getByRole("button", { name: "查询单帖" }).click();
  await dialog.getByRole("checkbox").check();
  await dialog.getByRole("button", { name: "确认查询一次" }).click();
  await expect.poll(() => calls.length).toBe(1);
  await dialog.getByRole("button", { name: "关闭个人会话" }).click();
  await main.getByRole("button", { name: "查看账号 @journal" }).click();
  const response = page.waitForResponse("**/api/private-fx/query");
  finish();
  await response;
  await expect(dialog).toContainText("@journal");
  await expect(dialog.getByRole("link")).toHaveCount(0);
  await expect(dialog.getByLabel("本机管理码", { exact: true })).toHaveValue(
    "",
  );
});

const limits = {
  interval: 2.4,
  minuteLimit: 25,
  minuteUsed: 1,
  hourlyLimit: 1200,
  hourlyUsed: 2,
  limit: 3000,
  used: 5,
};
const future = "2099-01-01T01:03:00Z";

test("个人会话每次查询都需再确认，验证资料后不自动读取时间线", async ({
  page,
}) => {
  await page.setViewportSize({ width: 320, height: 700 });
  const { calls, main, dialog } = await dashboard(
    page,
    limits,
    (route, call, session) => {
      session.targets = [
        { ...profile, action: "timeline", lastResult: "ok" },
        post,
      ];
      Object.assign(session, {
        blocked: "interval",
        nextAt: future,
        used: 6,
        hourlyUsed: 3,
        minuteUsed: 2,
      });
      return route.fulfill({
        json: {
          result: "ok",
          saved: 0,
          authorId: post.authorId,
          postId: null,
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
  await expect(dialog).toContainText("近 1 分钟已用 1 / 25 次");
  await expect(dialog).toContainText("近 1 小时已用 2 / 1200 次");
  await expect(dialog).toContainText("近 24 小时已用 5 / 3000 次");
  await expect(dialog).toContainText("每次间隔 2.4 秒");
  await expect(dialog).toContainText("全站串行");
  const start = dialog.getByRole("button", { name: "验证账号" });
  await expect(start).toBeDisabled();
  await dialog.getByLabel("本机管理码", { exact: true }).fill(code);
  await start.click();
  await expect(dialog).toContainText("本次仅验证账号");
  await expect(dialog).toContainText("消耗 1 次额度");
  await expect(dialog).toContainText("所有能访问本站的人都可查看");
  await expect(dialog).toContainText("媒体进入现有下载队列");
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
  await expect(
    dialog.getByRole("link", { name: "查看作者主页" }),
  ).toHaveAttribute("href", "/authors/" + post.authorId);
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
    const target =
      action === "status"
        ? { ...post, saved: 0, postId: null, authorId: null }
        : { ...profile, action };
    const { filter, main, dialog, calls } = await dashboard(
      page,
      {
        ...limits,
        targets: [
          { ...target, freeBinding: true },
          { ...post, id: "991", target: "100" },
        ],
      },
      (route, call, session) => {
        Object.assign(session, { blocked: "interval", nextAt: future });
        return route.fulfill({
          json: { ...archived, action, more: action !== "status" },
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
    await expect(dialog).toContainText("消耗 1 次额度");
    await dialog.getByRole("checkbox").check();
    await dialog.getByRole("button", { name: "确认查询一次" }).click();
    await expect(dialog).toContainText("查询成功");
    await expect(dialog).toContainText("已存 1 条");
    await expect(dialog.getByRole("link")).toHaveAttribute(
      "href",
      action === "status" ? "/posts/" + postId : "/authors/" + post.authorId,
    );
    await expect(dialog.getByRole("article")).toHaveCount(0);
    await expect(dialog).toContainText("查询间隔内");
    if (action !== "status")
      await expect(dialog).toContainText("下一页需手动查询");
    await dialog.getByRole("link").click();
    await expect(dialog).toHaveCount(0);
    await expect(main.getByText("已归档的示例内容")).toBeVisible();
    expect(
      await page.evaluate(() =>
        JSON.stringify([location.href, localStorage, sessionStorage]),
      ),
    ).not.toContain(code);
    expect(calls).toEqual([
      [
        "POST",
        "/api/private-fx/query",
        { id: target.id, accessCode: code, action, confirm: true },
      ],
    ]);
  });
}

test("分钟、小时和日额度、会话失效与全局冷却都阻止查询，归档链接仍可访问", async ({
  page,
}) => {
  const { main, filter, dialog, calls, session } = await dashboard(page, {
    ...limits,
    blocked: "quota",
    minuteUsed: 25,
    nextAt: future,
  });
  await filter.click();
  const open = main.getByRole("button", { name: "查看帖子 " + postId });
  for (const [data, reason] of [
    [{}, "已用完 1 分钟额度"],
    [{ minuteUsed: 1, hourlyUsed: 1200 }, "已用完 1 小时额度"],
    [{ hourlyUsed: 1, used: 3000 }, "已用完 24 小时额度"],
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
      dialog.getByRole("link", { name: "查看归档帖子" }),
    ).toHaveAttribute("href", "/posts/" + postId);
    await page.keyboard.press("Escape");
    await expect(dialog).toHaveCount(0);
  }
  expect(calls).toEqual([]);
});

test("线上请求遇到限流只刷新本地状态，不重复提交", async ({ page }) => {
  const { main, filter, dialog, calls } = await dashboard(
    page,
    limits,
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

test("串行等待和间隔结束只刷新看板，不会自行发起查询", async ({ page }) => {
  const { main, filter, dialog, session, calls } = await dashboard(page, {
    ...limits,
    blocked: "busy",
    targets: [{ ...profile, authorId: post.authorId }, post],
  });
  await filter.click();
  await expect(
    main.getByRole("link", { name: "查看作者主页" }),
  ).toHaveAttribute("href", "/authors/" + post.authorId);
  await main.getByRole("button", { name: "查看帖子 " + postId }).click();
  await dialog.getByLabel("本机管理码", { exact: true }).fill(code);
  const query = dialog.getByRole("button", { name: "查询单帖" });
  await expect(query).toBeDisabled();
  await expect(dialog).toContainText("正在处理其他查询");
  Object.assign(session, {
    blocked: "interval",
    nextAt: new Date(Date.now() + 3000).toISOString(),
  });
  await expect(dialog).toContainText("查询间隔内", { timeout: 4000 });
  Object.assign(session, { blocked: null, nextAt: null });
  await expect(query).toBeEnabled({ timeout: 4000 });
  expect(calls).toEqual([]);
});

const firstBinding = {
  ...limits,
  blocked: "quota",
  nextAt: future,
  used: limits.limit,
  bindingBlocked: null,
  bindingNextAt: null,
  targets: [{ ...profile, freeBinding: true }, post],
};

test("额度耗尽仍允许手动首次绑定，失败后重试需占用额度", async ({ page }) => {
  await page.setViewportSize({ width: 320, height: 700 });
  const { filter, main, dialog, calls } = await dashboard(
    page,
    firstBinding,
    (route, call, session) => {
      session.targets = [
        { ...profile, freeBinding: false, lastResult: "failed" },
        post,
      ];
      return route.fulfill({
        json: {
          ...archived,
          action: "profile",
          saved: 0,
          result: "failed",
          authorId: null,
          postId: null,
        },
      });
    },
  );
  await expect(filter).toContainText("可首次绑定");
  await filter.click();
  const open = main.getByRole("button", { name: "查看账号 @journal" });
  await expect(open).toContainText("首次绑定不计入额度");
  await open.click();
  await expect(dialog).toContainText("首次绑定不计入额度");
  await expect(dialog).not.toContainText("消耗 1 次");
  await expect(dialog.locator("time")).toHaveCount(0);
  const start = dialog.getByRole("button", { name: "验证账号" });
  await expect(start).toBeDisabled();
  await dialog.getByLabel("本机管理码", { exact: true }).fill(code);
  await start.click();
  await expect(dialog).toContainText("首次绑定不计入额度");
  await expect(dialog).toContainText("重试");
  await expect(dialog).not.toContainText("消耗 1 次");
  await dialog.getByRole("checkbox").check();
  expect(calls).toEqual([]);
  await dialog.getByRole("button", { name: "确认查询一次" }).click();
  await expect(dialog).toContainText("查询失败");
  await expect(dialog).toContainText("已用完 24 小时额度");
  await expect(dialog).toContainText("消耗 1 次额度");
  await expect(dialog).not.toContainText("首次绑定不计入额度");
  await expect(start).toBeDisabled();
  expect(calls).toEqual([
    [
      "POST",
      "/api/private-fx/query",
      {
        id: profile.id,
        action: "profile",
        accessCode: code,
        confirm: true,
        freeBinding: true,
      },
    ],
  ]);
  expect(
    await dialog.evaluate((el) => el.scrollWidth <= el.clientWidth),
  ).toBeTruthy();
});

test("首次绑定仍需等待个人会话、上游和全站冷却", async ({ page }) => {
  const { main, filter, dialog, calls, session } = await dashboard(
    page,
    firstBinding,
  );
  await filter.click();
  const deadline = "2098-12-31T23:59:59Z";
  for (const [data, reason] of [
    [{ bindingBlocked: "interval", bindingNextAt: deadline }, "查询间隔内"],
    [{ blocked: "rate", bindingBlocked: "rate" }, "个人会话已限流"],
    [{ blocked: "quota", bindingBlocked: "session" }, "重新离线加密"],
    [{ bindingBlocked: "provider" }, "全局限流等待"],
    [
      {
        bindingBlocked: null,
        bindingNextAt: null,
        providerCoolingUntil: deadline,
      },
      "全局限流等待",
    ],
  ]) {
    Object.assign(session, data);
    const refetched = page.waitForResponse(/\/api\/crawl\?/);
    await main.getByRole("button", { name: "刷新抓取状态" }).click();
    await refetched;
    await main.getByRole("button", { name: "查看账号 @journal" }).click();
    await expect(dialog).toContainText(reason);
    await dialog.getByLabel("本机管理码", { exact: true }).fill(code);
    await expect(
      dialog.getByRole("button", { name: "验证账号" }),
    ).toBeDisabled();
    if (session.bindingBlocked === "session")
      await expect(dialog.locator("time")).toHaveCount(0);
    else
      await expect(dialog.locator("time")).toHaveAttribute(
        "datetime",
        deadline,
      );
    await page.keyboard.press("Escape");
    await expect(dialog).toHaveCount(0);
  }
  expect(calls).toEqual([]);
});

test("首次绑定等待解除仅刷新本地看板，不会自动提交", async ({ page }) => {
  const { main, filter, dialog, calls, session } = await dashboard(page, {
    ...firstBinding,
    bindingBlocked: "busy",
  });
  await filter.click();
  await main.getByRole("button", { name: "查看账号 @journal" }).click();
  await dialog.getByLabel("本机管理码", { exact: true }).fill(code);
  const start = dialog.getByRole("button", { name: "验证账号" });
  await expect(dialog).toContainText("正在处理其他查询");
  await expect(start).toBeDisabled();
  Object.assign(session, {
    bindingBlocked: "interval",
    bindingNextAt: new Date(Date.now() + 2700).toISOString(),
  });
  await expect(dialog).toContainText("查询间隔内", { timeout: 4000 });
  Object.assign(session, { bindingBlocked: null, bindingNextAt: null });
  await expect(start).toBeEnabled({ timeout: 3500 });
  expect(calls).toEqual([]);
});
