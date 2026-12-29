import { expect, test } from "./reader-fixture";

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

const boundAuthor = {
  id: post.authorId,
  name: "林间日记",
  handle: "journal",
  protected: true,
  avatar: "/api/media/journal-avatar",
};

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

test("收起需登录回到之前的分类，保留当前选项", async ({ page }) => {
  const { main, filter } = await dashboard(page);
  const partial = main.getByRole("button", { name: /^待补齐/ }).first();
  await partial.click();
  await expect(partial).toHaveAttribute("aria-pressed", "true");
  await filter.click();
  await expect(filter).toContainText("收起");
  await filter.click();
  await expect(partial).toHaveAttribute("aria-pressed", "true");
  await expect(filter).toHaveAttribute("aria-pressed", "false");
});

test("补查进度显示本人回复和独立列表，不触发额外授权", async ({ page }) => {
  await page.setViewportSize({ width: 320, height: 790 });
  const { main, filter, calls } = await dashboard(page, {
    targets: [
      {
        ...profile,
        saved: 23,
        savedReplies: 7,
        author: boundAuthor,
        action: "next",
        run: { ...run, listing: "profile_replies", rechecking: true },
      },
      post,
    ],
  });
  await filter.click();
  const row = main.getByRole("listitem").first();
  await expect(row).toContainText("含本人回复 7 条");
  await expect(row).toContainText("备用含回复时间线");
  await expect(row).toContainText("复查本人回复");
  expect(
    await page.evaluate(() => document.documentElement.scrollWidth),
  ).toBeLessThanOrEqual(320);
  expect(calls).toEqual([]);
});
test("普通列表结束后说明回复覆盖范围，查看进度不会重新授权", async ({
  page,
}) => {
  const { main, filter, calls, dialog } = await dashboard(page, {
    targets: [
      {
        ...profile,
        author: boundAuthor,
        action: "next",
        run: { ...run, state: "done", listing: "statuses" },
      },
      post,
    ],
  });
  await filter.click();
  const row = account(main);
  await expect(row).toContainText("待补齐");
  await row.click();
  await expect(dialog).toContainText("优先复查本人回复");
  await expect(dialog).not.toContainText("从下一页继续");
  expect(calls).toEqual([]);
});
const first = { ...profile, freeBinding: true };
test("连续空页保留断点时可以手动继续，不把整份归档标成完成", async ({ page }) => {
  const { main, filter, calls, dialog } = await dashboard(page, {
    targets: [
      {
        ...profile,
        author: boundAuthor,
        action: "next",
        run: { ...run, state: "done", listing: "profile_replies", partial: false },
      },
      post,
    ],
  });
  await filter.click();
  const row = account(main);
  await expect(row).toContainText("已保留断点");
  await row.click();
  await expect(dialog).toContainText("从下一页继续");
  await expect(dialog.getByRole("button", { name: "继续归档" })).toBeEnabled();
  expect(calls).toEqual([]);
});
const run = {
  state: "running",
  requests: 2,
  pages: 1,
  nextAt: null,
  message: null,
};

async function dashboard(page, options = {}, control = {}) {
  const calls = [];
  const checks = [];
  const session = {
    enabled: true,
    ...limits,
    blocked: null,
    nextAt: null,
    bindingBlocked: null,
    bindingNextAt: null,
    activeId: null,
    targets: [first, post],
    ...options,
  };
  await page.route("**/api/**", async (route) => {
    const request = route.request();
    const url = new URL(request.url());
    if (url.pathname.startsWith("/api/private-fx/")) {
      expect(request.headers()["x-archive-user"]).toBe("1");
      if (request.method() === "GET") checks.push(url.pathname);
    }
    if (request.method() === "POST" || url.pathname.includes("/private-fx")) {
      const body = request.postDataJSON();
      calls.push([request.method(), url.pathname, body]);
      if (control.respond) return control.respond(route, session);
      if (url.pathname === "/api/private-fx/run") {
        session.activeId = body.id;
        session.targets = session.targets.map((item) =>
          item.id === body.id
            ? {
                ...item,
                run: { ...run, state: "queued", pages: 0, requests: 0 },
              }
            : item,
        );
        return route.fulfill({
          status: 202,
          json: { id: body.id, state: "queued" },
        });
      }
      if (url.pathname === "/api/private-fx/stop") {
        session.targets = session.targets.map((item) =>
          item.id === (body.id ?? session.activeId)
            ? { ...item, run: { ...item.run, state: "stopped" } }
            : item,
        );
        if (!body.id || body.id === session.activeId) session.activeId = null;
        return route.fulfill({ json: { id: body.id, state: "stopped" } });
      }
      return route.fulfill({ status: 404, json: { error: "未预期的请求" } });
    }
    if (url.pathname === boundAuthor.avatar)
      return route.fulfill({
        contentType: "image/svg+xml",
        body: '<svg xmlns="http://www.w3.org/2000/svg" width="40" height="40"><circle fill="blue" cx="20" cy="20" r="20"/></svg>',
      });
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
  const filter = main.getByRole("button", { name: /需登录 2 项|待核实 1 项/ });
  await expect(filter).toBeVisible();
  return {
    main,
    filter,
    session,
    calls,
    checks,
    control,
    dialog: page.getByRole("dialog", { name: "个人会话" }),
  };
}

test("多源 403 仅为待核实，查看不授权，确认时绑定该次观察", async ({
  page,
}) => {
  await page.setViewportSize({ width: 320, height: 740 });
  const { main, filter, calls, dialog } = await dashboard(page, {
    targets: [
      { ...first, reason: "sources_forbidden", canRetryPublic: true },
      { ...post, author: { ...boundAuthor, protected: false }, run },
    ],
  });
  await expect(filter).toContainText("需登录 1 项");
  await expect(filter).toContainText("待核实 1 项");
  await filter.click();
  const row = account(main);
  await expect(row).toContainText("多源 403 · 待核实");
  await expect(row).not.toContainText("受保护");
  await expect(status(main)).toContainText("原帖需登录");
  await row.click();
  await expect(dialog).toContainText("多源 403 · 待核实");
  await expect(dialog).toContainText("无法判断");
  await expect(dialog).toContainText("仍可能无法读取");
  expect(calls).toEqual([]);
  await dialog.getByRole("button", { name: "确认归档", exact: true }).click();
  await expect(dialog.getByRole("button", { name: "停止任务" })).toBeVisible();
  expect(calls).toEqual([
    [
      "POST",
      "/api/private-fx/run",
      {
        id: first.id,
        action: "profile",
        confirm: true,
        freeBinding: true,
        reviewedAt: first.observedAt,
      },
    ],
  ]);
  await page.keyboard.press("Escape");
  await expect(main.getByRole("button", { name: /公开重试/ })).toHaveCount(0);
  expect(
    await page.evaluate(() => document.documentElement.scrollWidth),
  ).toBeLessThanOrEqual(320);
});

test("未启用个人会话时可单独公开重试多源 403 的原帖", async ({ page }) => {
  const { main, filter, calls } = await dashboard(
    page,
    {
      enabled: false,
      targets: [
        first,
        {
          ...post,
          saved: 0,
          lastResult: null,
          reason: "sources_forbidden",
          canRetryPublic: true,
        },
      ],
    },
    {
      respond: (route, session) => {
        session.targets = [first];
        return route.fulfill({ json: { queued: post.id } });
      },
    },
  );
  await filter.click();
  await main.getByRole("button", { name: /公开重试/ }).click();
  await expect(status(main)).toHaveCount(0);
  expect(calls).toEqual([["POST", "/api/jobs/" + post.id + "/retry", {}]]);
});

test("需登录筛选跨越队列分页，按账号和精确单帖标记，不推断普通受限错误", async ({
  page,
}) => {
  await page.setViewportSize({ width: 320, height: 760 });
  const { main, filter, calls, checks } = await dashboard(page, {
    activeId: undefined,
  });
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
  await expect(main.getByText("近 24 小时已用 5 / 3000 次")).toBeVisible();
  await expect(main.getByText(/每次间隔 2.4 秒/)).toBeVisible();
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
  expect(checks).toEqual([]);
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
  await expect(dialog.getByLabel("本机管理码")).toHaveCount(0);
  await expect(
    dialog.getByRole("button", { name: "确认归档", exact: true }),
  ).toHaveCount(0);
  await dialog.getByRole("link", { name: "查看归档帖子" }).click();
  await expect(main.getByText("已归档的示例内容")).toBeVisible();
  expect(calls).toEqual([]);
});

const account = (main) =>
  main.getByRole("button", { name: "查看账号 @journal" });
const status = (main) =>
  main.getByRole("button", { name: "查看帖子 " + postId });
const confirm = (dialog) =>
  dialog.getByRole("button", { name: "确认归档", exact: true });
const runCall = [
  "POST",
  "/api/private-fx/run",
  { id: profile.id, action: "profile", confirm: true, freeBinding: true },
];

test("账号策略关闭转帖时，私密确认页不可重新授权转帖", async ({ page }) => {
  const { main, filter, dialog, calls } = await dashboard(page, {
    targets: [{ ...first, capturePolicy: { repost: false } }, post],
  });
  await filter.click();
  await account(main).click();
  const toggle = dialog.getByRole("switch", { name: "包含转推" });
  await expect(toggle).toBeDisabled();
  await expect(toggle).not.toBeChecked();
  await expect(toggle).toContainText("按账号抓取设置跳过转帖");
  await confirm(dialog).click();
  await expect(dialog.getByRole("button", { name: "停止任务" })).toBeVisible();
  expect(calls).toEqual([runCall]);
});

test("账号仅抓取转帖时必须先主动授权，未授权不提交", async ({ page }) => {
  const { main, filter, dialog, calls } = await dashboard(page, {
    targets: [
      { ...first, capturePolicy: { original: false, reply: false } },
      post,
    ],
  });
  await filter.click();
  await account(main).click();
  const toggle = dialog.getByRole("switch", { name: "包含转推" });
  await expect(toggle).not.toBeChecked();
  await expect(confirm(dialog)).toBeDisabled();
  await expect(dialog).toContainText("请先开启「包含转推」");
  await toggle.click();
  await expect(confirm(dialog)).toBeEnabled();
  await expect(dialog).not.toContainText("请先开启「包含转推」");
  expect(calls).toEqual([]);
  await confirm(dialog).click();
  await expect(dialog.getByRole("button", { name: "停止任务" })).toBeVisible();
  expect(calls).toEqual([
    [...runCall.slice(0, 2), { ...runCall[2], includeReposts: true }],
  ]);
});

test("账号策略变更后私密列表与弹窗显示实际范围、累计已存和连续无新增页数", async ({
  page,
}) => {
  await page.setViewportSize({ width: 320, height: 740 });
  const message = "已保留断点，继续检查更早的帖子。";
  const { main, filter, dialog, calls, session } = await dashboard(page, {
    activeId: first.id,
    targets: [
      {
        ...profile,
        action: "next",
        capturePolicy: { repost: false },
        includeReposts: false,
        saved: 83,
        run: { ...run, pages: 10, includeReposts: true, noGrowthPages: 6, message },
      },
      post,
    ],
  });
  await filter.click();
  const row = account(main);
  await row.click();
  for (const scope of [row, dialog]) {
    await expect(scope).toContainText("累计已存 83 条");
    await expect(scope).toContainText("按账号抓取设置跳过转帖");
    await expect(scope).not.toContainText("包含转推");
    await expect(scope).toContainText(message);
    expect((await scope.textContent()).match(/连续 6 页无新增/g)).toHaveLength(1);
  }
  session.targets[0] = {
    ...session.targets[0],
    capturePolicy: {},
    includeReposts: true,
    saved: 84,
    run: { ...run, includeReposts: true, noGrowthPages: 0 },
  };
  await page.evaluate(() => window.dispatchEvent(new Event("focus")));
  await expect(dialog).toContainText("累计已存 84 条");
  await expect(dialog).toContainText("包含转推");
  await expect(dialog).not.toContainText("无新增");
  await expect(dialog.getByRole("button", { name: "停止任务" })).toBeEnabled();
  expect(calls).toEqual([]);
});

test("转推只对当前账号生效，重新打开可取消，单帖没有这个选项", async ({
  page,
}) => {
  await page.setViewportSize({ width: 375, height: 720 });
  const { main, filter, dialog, calls, session } = await dashboard(page);
  await filter.click();
  await account(main).click();
  const toggle = dialog.getByRole("switch", { name: "包含转推" });
  await expect(toggle).not.toBeChecked();
  await toggle.click();
  await expect(toggle).toBeChecked();
  await expect(dialog).toContainText("转帖");
  expect(calls).toEqual([]);
  session.targets[0] = {
    ...session.targets[0],
    includeReposts: true,
    repostsToRepair: 54,
  };
  await confirm(dialog).click();
  await dialog.getByRole("button", { name: "停止任务" }).click();
  await expect(dialog).toContainText("已停止");
  await page.keyboard.press("Escape");
  await status(main).click();
  await expect(toggle).toHaveCount(0);
  await page.keyboard.press("Escape");
  await account(main).click();
  await expect(toggle).toBeChecked();
  await expect(dialog).toContainText("54 条旧转帖待核对");
  await toggle.click();
  await expect(dialog).not.toContainText("旧转帖待核对");
  await confirm(dialog).click();
  await expect.poll(() => calls.length).toBe(3);
  expect(calls[0][2]).toEqual({ ...runCall[2], includeReposts: true });
  expect(calls[2][2]).toEqual({ ...runCall[2], includeReposts: false });
});

test("站内管理员无额外登录，确认一次即可交给后台", async ({ page }) => {
  await page.setViewportSize({ width: 320, height: 730 });
  const { main, filter, session, calls, checks, dialog } =
    await dashboard(page);
  expect(checks).toEqual([]);
  await filter.click();
  await expect(main.getByText("近 1 分钟已用 1 / 25 次")).toBeVisible();
  await expect(main.getByText("近 1 小时已用 2 / 1200 次")).toBeVisible();
  await expect(main.getByText("近 24 小时已用 5 / 3000 次")).toBeVisible();
  await expect(main).toContainText("全站串行");
  await page.reload();
  await expect(filter).toHaveAttribute("aria-pressed", "true");
  await expect(main.getByLabel("本机管理码")).toHaveCount(0);
  await expect(main.getByRole("button", { name: "退出登录" })).toHaveCount(0);
  await account(main).click();
  await expect(dialog.getByLabel("本机管理码")).toHaveCount(0);
  await expect(dialog.getByRole("checkbox")).toHaveCount(0);
  await expect(dialog).toContainText("首次绑定不计入额度");
  await expect(dialog.locator("img")).toHaveCount(0);
  await expect(dialog).toContainText("每页");
  await expect(dialog).toContainText(
    "受保护内容仅管理员和获得对应访问权限的用户可见",
  );
  await expect(dialog).toContainText("媒体进入现有下载队列");
  await expect(dialog).toContainText("关闭页面");
  await expect(confirm(dialog)).toBeEnabled();
  expect(calls).toEqual([]);
  await confirm(dialog).click();
  await expect(dialog).toContainText("已排队");
  await expect(confirm(dialog)).toHaveCount(0);
  expect(calls).toEqual([runCall]);
  session.targets = [
    {
      ...profile,
      authorId: post.authorId,
      author: boundAuthor,
      saved: 37,
      action: "next",
      run: {
        ...run,
        pages: 3,
        requests: 4,
        state: "waiting",
        message: "等待来源恢复",
        nextAt: future,
      },
    },
    post,
  ];
  await expect(dialog).toContainText("等待来源恢复", { timeout: 4500 });
  await expect(dialog).toContainText("4 次请求");
  await expect(dialog).toContainText("自动继续");
  for (const scope of [
    dialog,
    account(main).locator("xpath=ancestor::li[1]"),
  ]) {
    await expect(scope).toContainText(boundAuthor.name);
    await expect(scope).toContainText("@journal");
    await expect(
      scope.getByRole("img", { name: "受保护账号", includeHidden: true }),
    ).toHaveCount(1);
    await expect(scope.locator("img")).toHaveAttribute(
      "src",
      boundAuthor.avatar + "?viewer=1",
    );
    await expect(scope.locator("img")).toHaveJSProperty("naturalWidth", 40);
  }
  await expect(dialog.locator("time[datetime='" + future + "']")).toHaveCount(
    1,
  );
  await expect(dialog).toContainText("3 页");
  await expect(dialog).toContainText("已存 37 条");
  await expect(
    dialog.locator("time[datetime='" + future + "']").first(),
  ).toBeVisible();
  expect(
    await dialog.evaluate((el) => el.scrollWidth <= el.clientWidth),
  ).toBeTruthy();
  await page.keyboard.press("Escape");
  await expect(dialog).toHaveCount(0);
  await expect(account(main)).toContainText("3 页");
  await status(main).click();
  await expect(dialog).toContainText("已有任务");
  await expect(confirm(dialog)).toBeDisabled();
  await page.keyboard.press("Escape");
  session.activeId = null;
  session.targets = [
    {
      ...session.targets[0],
      run: { ...run, pages: 4, requests: 5, state: "done" },
    },
    post,
  ];
  await expect(account(main)).toContainText("已完成", { timeout: 4500 });
  await account(main).click();
  await dialog.getByRole("link", { name: "查看作者主页" }).click();
  await expect(main.getByText("已归档的示例内容")).toBeVisible();
  expect(calls).toEqual([runCall]);
  expect(checks).toEqual([]);
});

test("打开单帖不触发请求，确认后可以手动停止任务", async ({ page }) => {
  const { main, filter, calls, dialog } = await dashboard(page);
  await filter.click();
  await status(main).click();
  await expect(confirm(dialog)).toBeEnabled();
  await expect(dialog).toContainText("仅查询这条帖子");
  await expect(dialog).not.toContainText("首次绑定");
  expect(calls).toEqual([]);
  await confirm(dialog).click();
  await dialog.getByRole("button", { name: "停止任务" }).click();
  await expect(dialog).toContainText("已停止");
  await expect(confirm(dialog)).toBeEnabled();
  expect(calls).toEqual([
    [
      "POST",
      "/api/private-fx/run",
      { id: post.id, action: "status", confirm: true },
    ],
    ["POST", "/api/private-fx/stop", { id: post.id }],
  ]);
});

test("请求未返回时立即反馈并防连点，旧轮询不重开已确认的任务", async ({
  page,
}) => {
  let release;
  const pause = new Promise((resolve) => {
    release = resolve;
  });
  const { main, filter, calls, dialog } = await dashboard(
    page,
    {},
    {
      async respond(route) {
        await pause;
        await route.fulfill({
          status: 202,
          json: { id: profile.id, state: "queued", runId: "5" },
        });
      },
    },
  );
  await filter.click();
  await account(main).click();
  await confirm(dialog).evaluate((el) => {
    el.click();
    el.click();
  });
  await expect(dialog.getByText("正在提交…", { exact: true })).toBeVisible();
  await expect.poll(() => calls.length).toBe(1);
  const refreshed = page.waitForResponse(/\/api\/crawl\?/);
  release();
  await expect(dialog).toContainText("已排队");
  await refreshed;
  await expect(confirm(dialog)).toHaveCount(0);
  await page.keyboard.press("Escape");
  await account(main).click();
  await expect(confirm(dialog)).toHaveCount(0);
  expect(calls).toEqual([runCall]);
});

test("归档在刷新前已查明零帖子，显示本轮结束，不再补发", async ({ page }) => {
  const { main, filter, calls, dialog } = await dashboard(
    page,
    {},
    {
      async respond(route, session) {
        session.targets[0] = {
          ...first,
          action: "timeline",
          run: {
            ...run,
            state: "done",
            runId: "6",
            pages: 0,
            requests: 1,
            message: "账号资料显示当前帖子数为 0，本轮结束。",
          },
        };
        await route.fulfill({
          status: 202,
          json: { id: profile.id, state: "queued", runId: "6" },
        });
      },
    },
  );
  await filter.click();
  await account(main).click();
  await confirm(dialog).click();
  await expect(dialog).toContainText("账号资料显示当前帖子数为 0，本轮结束。");
  await expect(dialog).not.toContainText("自动重试");
  await expect(dialog.getByRole("button", { name: "再次归档" })).toBeEnabled();
  expect(calls).toEqual([runCall]);
});

test("提交失败显示原因，不自动发送第二次", async ({ page }) => {
  const { main, filter, calls, dialog } = await dashboard(
    page,
    {},
    {
      respond: (route) =>
        route.fulfill({ status: 403, json: { error: "没有权限" } }),
    },
  );
  await filter.click();
  await account(main).click();
  await confirm(dialog).click();
  await expect(dialog.getByRole("alert")).toContainText("没有权限");
  expect(calls).toEqual([runCall]);
});

test("额度耗尽仍可首次绑定，常规查询禁止提交，短间隔允许排队", async ({
  page,
}) => {
  const { main, filter, calls, dialog, session } = await dashboard(page, {
    blocked: "quota",
    nextAt: future,
    used: 3000,
  });
  await expect(filter).toContainText("可首次绑定");
  await filter.click();
  await expect(account(main)).toContainText("首次绑定不计入额度");
  await account(main).click();
  await expect(dialog).toContainText("首次绑定不计入额度");
  await expect(dialog).not.toContainText("已用完");
  await expect(dialog).toContainText("仅能绑定");
  await expect(confirm(dialog)).toBeEnabled();
  await page.keyboard.press("Escape");
  for (const [data, reason] of [
    [{}, "已用完 24 小时额度"],
    [{ used: 1500, hourlyUsed: 1200 }, "已用完 1 小时额度"],
    [{ hourlyUsed: 80, minuteUsed: 25 }, "已用完 1 分钟额度"],
    [{ blocked: "interval", minuteUsed: 1 }, "查询间隔内"],
  ]) {
    Object.assign(session, data);
    const refetched = page.waitForResponse(/\/api\/crawl\?/);
    await main.getByRole("button", { name: "刷新抓取状态" }).click();
    await refetched;
    await status(main).click();
    await expect(dialog).toContainText(reason);
    if (session.blocked === "interval") {
      await expect(dialog).toContainText("排队等待");
      await expect(dialog).toContainText("自动开始");
      await expect(confirm(dialog)).toBeEnabled();
    } else {
      await expect(dialog).not.toContainText("自动开始");
      await expect(confirm(dialog)).toBeDisabled();
    }
    await page.keyboard.press("Escape");
  }
  expect(calls).toEqual([]);
});

test("首次绑定遵守上游、全局和会话保护，明确拒绝后提示处理原因", async ({
  page,
}) => {
  const { main, filter, calls, dialog, session } = await dashboard(page, {
    blocked: "quota",
    nextAt: future,
    used: 3000,
  });
  await filter.click();
  const deadline = "2098-12-31T23:59:59Z";
  for (const [data, reason] of [
    [{ bindingBlocked: "busy" }, "正在处理其他查询"],
    [
      { blocked: "rate", bindingBlocked: "rate", bindingNextAt: deadline },
      "个人会话已限流",
    ],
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
    await account(main).click();
    await expect(dialog).toContainText(reason);
    await expect(confirm(dialog)).toBeDisabled();
    if (session.bindingBlocked === "rate")
      await expect(
        dialog.locator("time[datetime='" + deadline + "']"),
      ).toBeVisible();
    await page.keyboard.press("Escape");
    await expect(dialog).toHaveCount(0);
  }
  Object.assign(session, {
    providerCoolingUntil: null,
    blocked: null,
    used: 31,
    nextAt: null,
    targets: [
      {
        ...profile,
        freeBinding: false,
        run: { ...run, state: "failed", message: "当前账号没有查看权限。" },
      },
      post,
    ],
  });
  await main.getByRole("button", { name: "刷新抓取状态" }).click();
  await expect(account(main)).toContainText("需处理");
  await account(main).click();
  await expect(dialog).not.toContainText("首次绑定不计入额度");
  await expect(dialog).toContainText("验证计入 1 次");
  await expect(dialog).toContainText("当前账号没有查看权限");
  await expect(dialog).not.toContainText("请重新确认");
  const restart = dialog.getByRole("button", { name: "重新启动" });
  await expect(restart).toBeEnabled();
  expect(calls).toEqual([]);
  await restart.click();
  await expect(dialog).toContainText("已排队");
  expect(calls).toEqual([
    [
      "POST",
      "/api/private-fx/run",
      { id: profile.id, action: "profile", confirm: true },
    ],
  ]);
});
for (const action of ["timeline", "next"]) {
  test(
    action + " 一次确认自动处理剩余页面，限流只显示失败，不重复提交",
    async ({ page }) => {
      const { main, filter, calls, dialog } = await dashboard(
        page,
        { targets: [{ ...first, action }, post] },
        {
          respond: (route, session) => {
            Object.assign(session, { blocked: "rate", nextAt: future });
            return route.fulfill({
              status: 429,
              json: { error: "请等待来源恢复。" },
            });
          },
        },
      );
      await filter.click();
      await account(main).click();
      await expect(dialog).not.toContainText("首次绑定不计入额度");
      await expect(dialog).toContainText("每页");
      await confirm(dialog).click();
      await expect(dialog.getByRole("alert")).toContainText("请等待来源恢复。");
      await expect(dialog).toContainText("个人会话已限流");
      await expect(confirm(dialog)).toBeDisabled();
      expect(calls).toEqual([
        [
          "POST",
          "/api/private-fx/run",
          { id: profile.id, action, confirm: true },
        ],
      ]);
    },
  );
}

test("提交后立即切换账号，旧请求反馈不会串到新目标", async ({ page }) => {
  let complete;
  const pending = new Promise((resolve) => {
    complete = resolve;
  });
  const { main, filter, dialog, calls } = await dashboard(
    page,
    {},
    {
      respond: async (route, session) => {
        await pending;
        session.activeId = profile.id;
        await route.fulfill({
          status: 202,
          json: { id: profile.id, state: "queued" },
        });
      },
    },
  );
  await filter.click();
  await account(main).click();
  await confirm(dialog).click();
  await expect.poll(() => calls.length).toBe(1);
  await page.keyboard.press("Escape");
  await status(main).click();
  await expect(dialog).toContainText(postId);
  complete();
  await expect(dialog).toContainText("已有任务");
  await expect(confirm(dialog)).toBeDisabled();
  await expect(dialog).not.toContainText("已排队");
  expect(calls).toEqual([runCall]);
});

test("已绑定的账号和单帖区分作者和帖子编号，外部头像显示占位，窄屏保留受保护标记", async ({
  page,
}) => {
  await page.setViewportSize({ width: 320, height: 760 });
  const nickname = "万水千山".repeat(20);
  const { main, filter, calls, dialog } = await dashboard(page, {
    targets: [
      {
        ...profile,
        action: "timeline",
        author: {
          ...boundAuthor,
          name: nickname,
          avatar: "https://external.invalid/private",
        },
        run: {
          ...run,
          state: "failed",
          nextAt: future,
          message: "接口拒绝访问。",
        },
      },
      {
        ...post,
        author: {
          ...boundAuthor,
          name: "普通作者",
          protected: false,
          handle: "owner",
        },
        run: { ...run, state: "done", nextAt: future },
      },
    ],
  });
  await filter.click();
  const row = account(main).locator("xpath=ancestor::li[1]");
  await expect(row.getByRole("link", { name: /@journal/ })).toHaveAttribute(
    "href",
    "/authors/" + boundAuthor.id,
  );
  await expect(row).toContainText(nickname);
  await expect(row).toContainText("@journal");
  await expect(row).toContainText("需处理");
  await expect(row.locator("img")).toHaveCount(0);
  await expect(row.getByRole("img", { name: "受保护账号" })).toBeVisible();
  await expect(row.locator("time")).toHaveCount(0);
  await expect(row).not.toContainText("自动继续");
  await account(main).click();
  await expect(dialog).toContainText(nickname);
  await expect(dialog.getByRole("img", { name: "受保护账号" })).toHaveCount(1);
  await expect(dialog).toContainText("接口拒绝访问");
  await expect(dialog).toContainText("需处理");
  await expect(dialog.locator("time")).toHaveCount(0);
  expect(
    await dialog.evaluate((el) => el.scrollWidth <= el.clientWidth),
  ).toBeTruthy();
  await page.keyboard.press("Escape");
  await status(main).click();
  for (const scope of [dialog, status(main).locator("xpath=ancestor::li[1]")]) {
    await expect(scope).toContainText("普通作者");
    await expect(scope).toContainText("@owner");
    await expect(scope).toContainText("帖子 " + postId);
    await expect(scope).toContainText("已完成");
    await expect(scope.locator("time")).toHaveCount(0);
    await expect(scope.locator("img")).toHaveAttribute(
      "src",
      boundAuthor.avatar + "?viewer=1",
    );
    await expect(scope.locator('[aria-label="受保护账号"]')).toHaveCount(0);
  }
  expect(
    await page.evaluate(() => document.documentElement.scrollWidth),
  ).toBeLessThanOrEqual(320);
  expect(calls).toEqual([]);
});

test("排队和运行显示下一步，停止后没有自动恢复承诺", async ({ page }) => {
  const { main, filter, calls, dialog, session } = await dashboard(page, {
    activeId: profile.id,
    blocked: "interval",
    nextAt: future,
    targets: [
      {
        ...profile,
        action: "next",
        author: boundAuthor,
        run: { ...run, state: "queued", nextAt: future },
      },
      post,
    ],
  });
  await filter.click();
  await account(main).click();
  await expect(dialog).toContainText("已排队");
  await expect(dialog).toContainText("自动继续");
  await expect(dialog.locator("time[datetime='" + future + "']")).toHaveCount(
    1,
  );
  Object.assign(session, {
    nextAt: null,
    blocked: "busy",
    targets: [{ ...session.targets[0], run }, post],
  });
  await expect(dialog).toContainText("正在归档", { timeout: 4500 });
  await expect(dialog).not.toContainText("正在处理其他查询");
  await expect(dialog.locator("time")).toHaveCount(0);
  await dialog.getByRole("button", { name: "停止任务" }).click();
  await expect(dialog).toContainText("已停止");
  await expect(dialog).not.toContainText("自动继续");
  expect(calls).toEqual([["POST", "/api/private-fx/stop", { id: profile.id }]]);
});

test("刚绑定但没有帖子时也显示作者资料，不误用其他同名任务的作者", async ({
  page,
}) => {
  const { main, filter, calls, dialog } = await dashboard(page, {
    targets: [
      {
        ...profile,
        action: "timeline",
        author: boundAuthor,
        saved: 0,
        authorId: null,
        lastResult: "ok",
      },
      { ...post, author: null, authorId: boundAuthor.id },
    ],
  });
  await filter.click();
  const row = account(main);
  const author = row.locator("xpath=ancestor::li[1]").getByRole("link", {name: /@journal/});
  await expect(author).toHaveAttribute("href", "/authors/" + boundAuthor.id);
  await expect(author.locator("img")).toHaveAttribute(
    "src",
    boundAuthor.avatar + "?viewer=1",
  );
  await expect(row).toHaveAccessibleDescription(/林间日记.*受保护账号/);
  await expect(row).toContainText("已存 0 条");
  const postRow = status(main).locator("xpath=ancestor::li[1]");
  await expect(postRow).not.toContainText(boundAuthor.name);
  await expect(postRow.locator("img")).toHaveCount(0);
  await row.click();
  await expect(dialog).toContainText(boundAuthor.name);
  await expect(dialog).toContainText("@journal");
  await expect(
    dialog.getByRole("link", { name: "查看作者主页" }),
  ).toHaveAttribute("href", "/authors/" + boundAuthor.id);
  await expect(dialog.getByRole("img", { name: "受保护账号" })).toHaveCount(1);
  expect(calls).toEqual([]);
});

const retryItem = {
  ...profile,
  action: "next",
  saved: 27,
  author: boundAuthor,
  run: {
    ...run,
    state: "retry",
    nextAt: future,
    retries: 3,
    message: "上游暂时不可用。",
  },
};

test("暂时失败进入自动重试，等待期间可处理另一个目标，停止只影响指定任务", async ({
  page,
}) => {
  await page.setViewportSize({ width: 320, height: 740 });
  const { main, filter, calls, dialog, session } = await dashboard(page, {
    targets: [retryItem, post],
  });
  await expect(filter).toContainText("自动重试");
  await filter.click();
  await expect(account(main)).toContainText("自动重试");
  await expect(account(main)).toContainText("上游暂时不可用");
  await account(main).click();
  await expect(dialog).toContainText("自动重试");
  await expect(dialog).toContainText("等待第 3 次重试");
  await expect(dialog).toContainText("无需再次确认");
  await expect(dialog.locator("time")).toHaveAttribute("datetime", future);
  await expect(confirm(dialog)).toHaveCount(0);
  await expect(dialog.getByRole("button", { name: "停止任务" })).toBeEnabled();
  expect(
    await dialog.evaluate((el) => el.scrollWidth <= el.clientWidth),
  ).toBeTruthy();
  await page.keyboard.press("Escape");
  await status(main).click();
  await expect(confirm(dialog)).toBeEnabled();
  expect(calls).toEqual([]);
  await confirm(dialog).click();
  await expect(dialog).toContainText("已排队");
  await page.keyboard.press("Escape");
  await account(main).click();
  await dialog.getByRole("button", { name: "停止任务" }).click();
  await expect(dialog).toContainText("已停止");
  await expect(dialog).toContainText("已有任务");
  await expect(dialog).not.toContainText("无需再次确认");
  expect(session.activeId).toEqual(post.id);
  expect(calls).toEqual([
    [
      "POST",
      "/api/private-fx/run",
      { id: post.id, action: "status", confirm: true },
    ],
    ["POST", "/api/private-fx/stop", { id: profile.id }],
  ]);
});

test("上游冷却期间无需再次授权，管理员能直接停止任务", async ({ page }) => {
  const { main, filter, calls, dialog } = await dashboard(page, {
    targets: [
      {
        ...retryItem,
        run: {
          ...run,
          state: "waiting",
          message: "等待来源恢复",
          nextAt: "2098-01-01T00:00:00Z",
        },
      },
      post,
    ],
    blocked: "rate",
    nextAt: future,
    providerCoolingUntil: future,
    activeId: profile.id,
  });
  await filter.click();
  await account(main).click();
  await expect(dialog.getByLabel("本机管理码")).toHaveCount(0);
  await expect(dialog).toContainText("自动继续");
  await expect(dialog.locator("time")).toHaveAttribute("datetime", future);
  await expect(dialog).not.toContainText("最早确认");
  await expect(dialog).toContainText("无需再次确认");
  await expect(confirm(dialog)).toHaveCount(0);
  await expect(dialog.getByRole("button", { name: "停止任务" })).toBeEnabled();
  expect(calls).toEqual([]);
});

test("额度停止保留断点，恢复后需手动继续，页面不代发请求", async ({ page }) => {
  const { main, filter, calls, dialog, session } = await dashboard(page, {
    targets: [
      { ...retryItem, run: { ...run, state: "quota", nextAt: future } },
      post,
    ],
    blocked: "quota",
    used: 3000,
    nextAt: future,
  });
  await expect(filter).toContainText("额度已用完");
  await filter.click();
  await expect(account(main)).toContainText("手动继续");
  await account(main).click();
  await expect(dialog).toContainText("已保存进度");
  await expect(dialog).toContainText("已存 27 条");
  await expect(dialog).not.toContainText("自动继续");
  await expect(dialog.locator("time")).toHaveAttribute("datetime", future);
  const resume = dialog.getByRole("button", { name: "继续归档" });
  await expect(resume).toBeDisabled();
  await page.keyboard.press("Escape");
  Object.assign(session, { blocked: null, used: 2999, nextAt: null });
  const refreshed = page.waitForResponse(/\/api\/crawl\?/);
  await main.getByRole("button", { name: "刷新抓取状态" }).click();
  await refreshed;
  await account(main).click();
  await expect(dialog.locator("time")).toHaveAttribute("datetime", future);
  await expect(resume).toBeDisabled();
  await page.keyboard.press("Escape");
  session.targets[0].run.nextAt = "2001-01-01T00:00:00Z";
  await main.getByRole("button", { name: "刷新抓取状态" }).click();
  await expect(account(main)).toContainText("可手动继续");
  await account(main).click();
  await expect(dialog.locator("time")).toHaveCount(0);
  await expect(resume).toBeEnabled();
  expect(calls).toEqual([]);
  await resume.click();
  await expect(dialog).toContainText("已排队");
  expect(calls).toEqual([
    [
      "POST",
      "/api/private-fx/run",
      { id: profile.id, action: "next", confirm: true },
    ],
  ]);
});
