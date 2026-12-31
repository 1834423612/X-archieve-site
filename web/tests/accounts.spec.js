import { test, expect } from "@playwright/test";

const admin = { id: 1, role: "admin", username: "keeper" };
const member = {
  id: 2, role: "user", username: "reader",
  canCaptureAccount: false, canCapturePost: false,
  canDeletePost: false, canDeleteMedia: false, canViewProtected: false,
};
const sample = {
  id: "854", kind: "original", text: "账号独有的样例帖子",
  author: { id: "50", name: "书房", handle: "writer" },
  createdAt: "2026-01-10T10:00:00Z",
  media: [{ id: "102", kind: "photo", url: "/api/media/102", width: 300, height: 250 }],
};

async function mock(page, initial) {
  const state = { user: initial ?? null, calls: [], member: { ...member }, posts: [sample] };
  const bindings = [
    { id: 73, handle: "to_accept", state: "pending" },
    { id: 74, handle: "to_decline", state: "pending" },
    { id: 75, handle: "old", state: "approved" },
  ];
  await page.route("**/api/**", async (route) => {
    const req = route.request();
    const path = new URL(req.url()).pathname.slice(4);
    const ok = (json) => route.fulfill({ json });
    const denied = () => route.fulfill({ status: 401, json: { error: "会话已失效" } });
    state.calls.push([req.method(), path, req.postDataJSON()]);
    switch (path) {
      case "/auth/session":
        if (state.unavailable) return route.abort();
        return ok({ user: state.user, setupRequired: !!state.setup });
      case "/auth/profile":
        state.savedProfiles ??= state.user.xProfile ? [state.user.xProfile] : [];
        if (req.method() === "PATCH" && req.postDataJSON().unlink) state.user.xProfile = null;
        return ok({
          profiles: state.savedProfiles,
          xProfile: state.user.xProfile,
          selectedUid: state.user.xProfile?.uid,
          showAvatar: true,
        });
      case "/auth/login":
      case "/auth/register":
        state.user = state.setup ? admin : state.member;
        state.setup = false;
        return ok({ user: state.user });
      case "/auth/logout":
        state.user = null;
        return ok({ user: null });
      case "/auth/users":
        return ok({
          users: [state.user, state.member],
          pendingCounts: { 2: bindings.filter((b) => b.state === "pending").length },
        });
      case "/auth/users/1":
        return ok({ user: state.user, bindings: [{ id: 9, handle: "other_owner", state: "pending" }] });
      case "/auth/users/2/role": {
        if (state.staleActor)
          return route.fulfill({ status: 409, json: { error: "当前登录账号已切换，请刷新页面后重试。" } });
        state.member.role = req.postDataJSON().role;
        return ok({ user: state.member });
      }
      case "/auth/users/2":
        if (req.method() === "GET")
          return ok({ user: state.member, bindings, createdAt: "2026-02-13T04:00:00Z" });
        Object.assign(state.member, req.postDataJSON());
        return ok({ user: state.member });
      case "/personal/bindings": {
        const { id, approve } = req.postDataJSON();
        const record = bindings.find((b) => b.id === id && b.state === "pending");
        if (!record || state.conflict) {
          if (record) record.state = "declined";
          return route.fulfill({ status: 409, json: { error: "这项申请已经处理" } });
        }
        record.state = approve ? "approved" : "declined";
        return ok({ items: [], requests: [{ id: 9, handle: "other_owner", username: "keeper" }] });
      }
      case "/accounts":
        return ok({ accounts: [sample.author] });
      case "/status":
        return ok({ posts: 1, accounts: 1, targets: [], jobs: [] });
      case "/feed":
        return state.expired ? denied() : ok({ posts: state.posts, total: state.posts.length });
      case "/mine":
        return ok({ items: [
          { kind: "handle", target: "writer", state: "linked", uid: "50", author: sample.author },
          { kind: "status", target: "857", state: "pending", uid: null },
          { kind: "handle", target: "private", state: "restricted", uid: "51" },
        ] });
      case "/crawl":
        return ok({ queued: 0, linked: 1, excluded: 0, duplicates: 1 });
      case "/posts/854":
        if (req.method() === "DELETE") {
          state.posts = [];
          return ok({ excluded: "854" });
        }
        return ok({ post: sample, parent: null, replies: [], versions: [] });
      case "/media/102":
        if (req.method() === "DELETE") {
          state.posts = [{ ...sample, media: [] }];
          return ok({ removed: "102" });
        }
        return route.fulfill({
          contentType: "image/svg+xml",
          body: '<svg xmlns="http://www.w3.org/2000/svg" width="300" height="250"></svg>',
        });
      default:
        return route.fulfill({ status: 403, json: { error: "不可访问" } });
    }
  });
  return state;
}
const button = (page, name) => page.getByRole("button", { name, exact: true });

test("用户列表和详情共用当前绑定的昵称、头像和归档链接", async ({ page }) => {
  const s = await mock(page, admin);
  s.member.xProfile = {
    uid: "50", name: "书房", handle: "writer", source: "binding", avatar: "/api/media/102",
  };
  await page.goto("/users");
  const list = page.getByRole("region", { name: "站点用户" });
  const details = page.getByRole("region", { name: "用户详情" });
  const row = list.getByRole("link", { name: "管理用户 reader" });
  await expect(row).toContainText("reader（书房）");
  await row.click();
  await expect(details).toContainText("reader（书房）");
  for (const region of [list, details]) {
    const profile = region.getByRole("link", { name: "查看 @writer 的归档" });
    await expect(profile).toHaveAttribute("href", "/authors/50");
    await expect(profile.locator("img")).toHaveAttribute("src", "/api/media/102?viewer=1");
  }
  const avatar = list.getByRole("link", { name: "查看 @writer 的归档" });
  await avatar.hover();
  await expect(page.getByRole("dialog", { name: "作者资料" })).toBeVisible();
  await page.keyboard.press("Escape");
  await expect(page.getByRole("dialog", { name: "作者资料" })).toHaveCount(0);
  delete s.member.xProfile;
  await button(list, "刷新用户列表").click();
  await expect(row).not.toContainText("书房");
  await expect(details).not.toContainText("书房");
});

test("管理员在设置中解绑后用户管理同步更新，无需手动刷新", async ({ page }) => {
  await mock(page, {
    ...admin,
    xProfile: { uid: "50", name: "书房", handle: "writer", source: "binding", avatar: "/api/media/102" },
  });
  await page.goto("/users/1");
  const row = page.getByRole("link", { name: "管理用户 keeper" });
  const details = page.getByRole("region", { name: "用户详情" });
  await expect(row).toContainText("书房");
  await expect(details).toContainText("书房");
  await button(page, "账号菜单").click();
  await button(page, "管理账号").click();
  await button(page, "解绑 X 账号").click();
  await expect(button(page, "解绑 X 账号")).toHaveCount(0);
  await page.keyboard.press("Escape");
  await expect(row).not.toContainText("书房");
  await expect(details).not.toContainText("书房");
});

test("匿名和网络异常均不加载档案，首次注册要求本地初始化码", async ({ page }) => {
  await page.setViewportSize({ width: 320, height: 680 });
  const s = await mock(page);
  s.unavailable = true;
  await page.goto("/");
  await expect(button(page, "重新检查")).toBeVisible();
  s.unavailable = false;
  s.setup = true;
  await button(page, "重新检查").click();
  await expect(page.getByText(/admin-setup\.txt/)).toBeVisible();
  expect(s.calls.every(([, path]) => path === "/auth/session")).toBeTruthy();
  await page.getByLabel("用户名", { exact: true }).fill("keeper");
  await page.getByLabel("密码", { exact: true }).fill("mock-password-only");
  await page.getByLabel("初始化码").fill("setup-fixture");
  await button(page, "创建管理员").click();
  await expect(page.getByText(sample.text)).toBeVisible();
  expect(s.calls.some(([, path, data]) =>
    path === "/auth/register" && data.setupCode === "setup-fixture")).toBeTruthy();
  expect(await page.evaluate(() => document.documentElement.scrollWidth)).toBeLessThanOrEqual(320);
});

test("个人注册、退出及历史恢复都不能带回旧账号数据", async ({ page }) => {
  const s = await mock(page);
  await page.goto("/");
  await button(page, "注册账号").click();
  await page.getByLabel("用户名", { exact: true }).fill("reader");
  await page.getByLabel("密码", { exact: true }).fill("mock-password-only");
  await button(page, "创建账号").click();
  await expect(page.getByText(sample.text)).toBeVisible();
  expect(s.calls.find(([, path]) => path === "/auth/register")[2]).toEqual({
    username: "reader", password: "mock-password-only",
  });
  await page.evaluate(() => sessionStorage.setItem("archive.ui.crawl-pins", '["854"]'));
  await page.getByRole("navigation", { name: "主导航" }).getByRole("link", { name: "喜欢" }).click();
  await page.waitForURL("**/likes");
  await button(page, "账号菜单").click();
  await button(page, "管理账号").click();
  await button(page, "退出登录").click();
  const confirm = page.getByRole("alertdialog");
  await expect(confirm).toContainText("@reader");
  await page.keyboard.press("Escape");
  await expect(button(page, "退出登录")).toBeFocused();
  expect(s.calls.some(([, path]) => path === "/auth/logout")).toBe(false);
  await button(page, "退出登录").click();
  await button(confirm, "确认退出").click();
  await expect(button(page, "登录")).toBeVisible();
  await expect(page.getByText(sample.text)).toHaveCount(0);
  expect(await page.evaluate(() => sessionStorage.getItem("archive.ui.crawl-pins"))).toBeNull();
  await page.goBack();
  await expect(button(page, "登录")).toBeVisible();
  await expect(page.getByText(sample.text)).toHaveCount(0);
});

test("页面恢复时重新校验受保护权限，撤销后丢弃原有阅读缓存", async ({ page }) => {
  const s = await mock(page, { ...member, canViewProtected: true });
  await page.goto("/");
  await expect(page.getByText(sample.text)).toBeVisible();
  s.user = member;
  s.posts = [{ ...sample, text: "新的可见范围" }];
  await page.evaluate(() => {
    window.dispatchEvent(new PageTransitionEvent("pagehide", { persisted: true }));
    window.dispatchEvent(new PageTransitionEvent("pageshow", { persisted: true }));
  });
  await expect(page.getByText("新的可见范围")).toBeVisible();
  await expect(page.getByText(sample.text)).toHaveCount(0);
});

test("管理员可单独更新普通用户权限，管理员本人不提供降权控件", async ({ page }) => {
  const s = await mock(page, admin);
  await page.goto("/users");
  const search = page.getByRole("searchbox", { name: "查找用户" });
  await search.fill("READ");
  await expect(page.getByRole("link", { name: "管理用户 keeper" })).toHaveCount(0);
  await expect(page.getByRole("switch")).toHaveCount(0);
  const reader = page.getByRole("link", { name: "管理用户 reader" });
  await expect(reader).toContainText("2 项待审批");
  await reader.click();
  await page.waitForURL("**/users/2");
  const account = page.getByRole("group", { name: "reader" });
  await expect(account.getByRole("switch")).toHaveCount(6);
  await account.getByRole("switch", { name: "抓取帖子" }).click();
  await expect(account.getByRole("switch", { name: "抓取帖子" })).toBeChecked();
  await expect.poll(() => s.member.canCapturePost).toBe(true);
  expect(s.calls.find(([method]) => method === "PATCH")).toEqual([
    "PATCH", "/auth/users/2", { canCapturePost: true },
  ]);
  await expect(page.getByRole("switch")).toHaveCount(6);
  await account.getByRole("switch", { name: "查看受保护归档" }).click();
  await expect(account.getByRole("switch", { name: "查看受保护归档" })).toBeChecked();
  expect(s.member.canViewProtected).toBeTruthy();
  await account.getByRole("switch", { name: "生成离线包" }).click();
  await expect(account.getByRole("switch", { name: "生成离线包" })).toBeChecked();
  await expect.poll(() => s.member.canExport).toBe(true);
  await page.getByRole("link", { name: "返回用户列表" }).click();
  await expect(search).toHaveValue("READ");
  await search.fill("");
  await page.getByRole("link", { name: "管理用户 keeper" }).click();
  await expect(page.getByText("@other_owner", { exact: true })).toBeVisible();
  await expect(page.getByRole("switch")).toHaveCount(0);
  await expect(button(page, "设为普通用户")).toHaveCount(0);
  await expect(page.getByText("不能更改自己的用户类型")).toBeVisible();
  await expect(page.getByText("@to_accept", { exact: true })).toHaveCount(0);
});

test("管理员核对目标账号后才能变更类型，降级后恢复原单项授权", async ({ page }) => {
  await page.setViewportSize({ width: 320, height: 700 });
  const s = await mock(page, admin);
  s.member.canCapturePost = true;
  await page.goto("/users/2");
  const writes = () => s.calls.filter(([method]) => method === "PATCH");
  await button(page, "设为管理员").click();
  const prompt = page.getByRole("dialog", { name: "确认更改用户类型" });
  await expect(prompt).toContainText("reader");
  await expect(prompt).toContainText("所有设备");
  await button(prompt, "取消").click();
  expect(writes()).toEqual([]);
  await button(page, "设为管理员").click();
  await button(prompt, "确认设为管理员").click();
  await expect(button(page, "设为普通用户")).toBeVisible();
  await expect(page.getByRole("switch")).toHaveCount(0);
  await button(page, "设为普通用户").click();
  await expect(prompt).toContainText("原有的单项授权");
  await button(prompt, "确认设为普通用户").click();
  await expect(page.getByRole("switch", { name: "抓取帖子" })).toBeChecked();
  await expect(page.getByRole("switch", { name: "查看受保护归档" })).not.toBeChecked();
  expect(writes()).toEqual(["admin","user"].map((role) => [
    "PATCH", "/auth/users/2/role", { adminId: 1, username: "reader", role },
  ]));
  expect(await page.evaluate(() => document.documentElement.scrollWidth)).toBeLessThanOrEqual(320);
});

test("管理员身份变化时显示冲突提示，不重放角色操作", async ({ page }) => {
  const s = await mock(page, admin);
  s.staleActor = true;
  await page.goto("/users/2");
  await button(page, "设为管理员").click();
  await button(page, "确认设为管理员").click();
  await expect(page.getByText(/当前登录账号已切换/)).toBeVisible();
  await expect(page.getByRole("switch")).toHaveCount(6);
  expect(s.calls.filter(([method]) => method === "PATCH")).toHaveLength(1);
});

for (const width of [320, 1366]) {
  test(width + "px 按用户审批绑定，只提交所选申请并刷新该用户记录", async ({ page }) => {
    const s = await mock(page, admin);
    await page.setViewportSize({ width, height: 736 });
    await page.goto("/users/2");
    const search = page.getByRole("searchbox", { name: "查找用户" });
    await expect(page.getByText("@old", { exact: true })).toBeVisible();
    if (width > 1000) {
      await expect(search).toBeVisible();
      const selected = page.getByRole("link", { name: "管理用户 reader" });
      await expect(selected).toHaveAttribute("aria-current", "page");
      await expect(selected).not.toHaveCSS("background-color", "rgba(0, 0, 0, 0)");
    } else await expect(search).not.toBeVisible();
    await button(page, "批准绑定 @to_accept").click();
    const record = (handle) => page.getByRole("listitem").filter({ hasText: "@" + handle });
    await expect(record("to_accept")).toContainText("已批准");
    await button(page, "拒绝绑定 @to_decline").click();
    await expect(record("to_decline")).toContainText("已拒绝");
    expect(s.calls.filter(([, url]) => url === "/personal/bindings")).toEqual([
      ["POST", "/personal/bindings", { id: 73, approve: true }],
      ["POST", "/personal/bindings", { id: 74, approve: false }],
    ]);
    await expect(page.getByText("@other_owner", { exact: true })).toHaveCount(0);
    expect(await page.evaluate(() => document.documentElement.scrollWidth)).toBeLessThanOrEqual(width);
    await page.getByRole("link", { name: "返回用户列表" }).click();
    await expect(search).toBeVisible();
    await expect(page.getByRole("link", { name: "管理用户 reader" })).not.toContainText("待审批");
  });
}

test("并发审批冲突后校准服务器记录，不重放操作", async ({ page }) => {
  const s = await mock(page, admin);
  s.conflict = true;
  await page.goto("/users/2");
  await button(page, "批准绑定 @to_accept").click();
  await expect(page.getByText("这项申请已经处理")).toBeVisible();
  await expect(page.getByRole("listitem").filter({ hasText: "@to_accept" })).toContainText("已拒绝");
  expect(s.calls.filter(([method]) => method === "POST")).toHaveLength(1);
});

test("普通用户看不到管理员工具，直接访问受限页面不调用管理接口", async ({ page }) => {
  const s = await mock(page, member);
  await page.goto("/");
  await expect(page.getByText(sample.text)).toBeVisible();
  await expect(button(page, "备份帖子")).toHaveCount(0);
  await expect(page.getByRole("link", { name: /离线包|管理归档|用户管理/ })).toHaveCount(0);
  await expect(page.getByRole("link", { name: "X 绑定与导入" }).first()).toBeVisible();
  await page.goto("/users");
  await expect(page.getByText("仅管理员可访问此页")).toBeVisible();
  await page.goto("/users/2");
  await expect(page.getByText("仅管理员可访问此页")).toBeVisible();
  await page.goto("/manage");
  await expect(page.getByText("仅管理员可访问此页")).toBeVisible();
  await page.goto("/crawl");
  await expect(page.getByRole("link", { name: /书房.*@writer/ })).toHaveAttribute("href", "/authors/50");
  await expect(page.getByText("关联中")).toBeVisible();
  await expect(page.getByText("受保护 · 需管理员授权")).toBeVisible();
  await expect(page.getByRole("link", { name: "@private" })).toHaveCount(0);
  await expect(page.getByRole("textbox", { name: /帖子链接/ })).toHaveCount(0);
  expect(s.calls.some(([, path]) => path.startsWith("/auth/users") ||
    ["/personal/bindings", "/crawl", "/status", "/storage"].includes(path))).toBe(false);
});

test("普通用户只可按授权关联帖子，API 会话失效后退回登录", async ({ page }) => {
  const s = await mock(page, { ...member, canCapturePost: true });
  await page.goto("/crawl");
  const box = page.getByRole("textbox", { name: "帖子链接或作者账号" });
  await box.fill("@writer");
  await box.press("Control+Enter");
  await expect(page.getByText(/没有抓取账号权限/)).toBeVisible();
  expect(s.calls.some(([, path]) => path === "/crawl")).toBe(false);
  await box.fill("https://x.com/writer/status/854");
  await box.press("Control+Enter");
  await page.getByRole("button",{name:"确认加入队列"}).click();
  await expect(page.getByText(/正在关联已有归档.*1/)).toBeVisible();
  await expect(page.getByText(/跳过.*重复项/)).toHaveCount(0);
  s.expired = true;
  s.user = null;
  await page.getByRole("navigation", { name: "主导航" }).getByRole("link", { name: "主页" }).click();
  await expect(button(page, "登录")).toBeVisible();
  await expect(page.getByText(sample.text)).toHaveCount(0);
});

test("普通用户可用本站密码登录，不能在无权限时删除帖子或媒体", async ({ page }) => {
  const s = await mock(page);
  await page.goto("/posts/854");
  await page.getByLabel("用户名", { exact: true }).fill("reader");
  await page.getByLabel("密码", { exact: true }).fill("mock-password-only");
  await button(page, "登录").click();
  await expect(page.getByText(sample.text)).toBeVisible();
  await button(page, "更多帖子操作").click();
  await expect(page.getByRole("button", { name: /删除|更新归档|多选/ })).toHaveCount(0);
  await page.keyboard.press("Escape");
  await button(page, "查看图片 1").click();
  await expect(page.getByRole("dialog", { name: "媒体查看器" })).toBeVisible();
  await expect(page.getByRole("button", { name: /删除|今后跳过|管理整条/ })).toHaveCount(0);
  expect(s.calls.filter(([method]) => method === "DELETE")).toEqual([]);
});

for (const kind of ["帖子", "媒体", "手机媒体"]) {
  test("仅本人可见范围的" + kind + "删除要求再次确认", async ({ page }) => {
    const media = kind !== "帖子";
    if (kind === "手机媒体") await page.setViewportSize({ width: 360, height: 720 });
    const s = await mock(page, { ...member, canDeleteMedia: media, canDeletePost: !media });
    await page.goto("/");
    await button(page, media ? "查看图片 1" : "更多帖子操作").click();
    if (kind === "手机媒体") await button(page, "更多媒体操作").click();
    const remove = button(page, media ? "删除此媒体" : "删除这条帖子");
    const requests = () => s.calls.filter(([method]) => method === "DELETE");
    await remove.click();
    await expect(page.getByText(/只从你的个人归档移除/)).toBeVisible();
    await button(page, "取消").click();
    expect(requests()).toEqual([]);
    await remove.click();
    await button(page, "确认删除").click();
    await expect.poll(() => requests().length).toBe(1);
    expect(requests()[0][1]).toBe(media ? "/media/102" : "/posts/854");
    await expect(button(page, "查看图片 1")).toHaveCount(0);
    if (media) await expect(page.getByText(sample.text)).toBeVisible();
    else await expect(page.getByText(sample.text)).toHaveCount(0);
  });
}
