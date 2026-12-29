import { test, expect } from "@playwright/test";

const keeper = { id: 7, username: "keeper", role: "admin" };
const reader = { id: 8, username: "reader", role: "user" };
const button = (root, name) => root.getByRole("button", { name, exact: true });

async function fixture(page, initial = [keeper, reader]) {
  const state = { accounts: initial, bad: [], calls: [] };
  await page.route("**/api/**", (route) => {
    const req = route.request();
    const url = new URL(req.url());
    const path = url.pathname.slice(4);
    const [user] = state.accounts;
    const ok = (json, status = 200) => route.fulfill({ json, status });
    const accounts = () => ok({ accounts: state.accounts, currentId: user.id });
    state.calls.push(path);
    if (path === "/auth/session") return ok({ user });
    if (path === "/media/91") {
      expect(url.searchParams.get("viewer")).toBe("7");
      return route.fulfill({
        contentType: "image/svg+xml",
        body: '<svg width="48" height="48" xmlns="http://www.w3.org/2000/svg"><rect width="48" height="48" fill="#a8d8ff"/><path fill="#224f62" d="M0 30L14 14L33 37L40 30L48 39V48H0Z"/><circle cx="33" cy="12" r="6" fill="#fff"/></svg>',
      });
    }
    if (path === "/media/92") return route.fulfill({ status: 404, body: "" });
    if (req.headers()["x-archive-user"] !== String(user?.id))
      state.bad.push(path);
    if (path === "/auth/profile" && state.profile) {
      if (req.method() === "PATCH") {
        const fields = req.postDataJSON();
        if (state.failSave) return ok({ error: "保存失败" }, 400);
        Object.assign(state.profile, fields);
        const { profiles, selectedUid, showAvatar } = state.profile;
        const item = profiles.find((p) => p.uid === selectedUid) || profiles[0];
        user.xProfile = fields.unlink
          ? null
          : { ...item, avatar: showAvatar ? item.avatar : null };
      }
      return ok({ ...state.profile, xProfile: user.xProfile });
    }
    if (path === "/auth/accounts") {
      if (state.deviceResponse) return ok(state.deviceResponse);
      return accounts();
    }
    if (path === "/personal/bindings") return ok({ items: [], requests: [] });
    if (path === "/personal/library") return ok({ accounts: [] });
    if (path === "/auth/add") {
      if (req.postDataJSON().password !== "mock-password")
        return ok({ error: "用户名或密码不正确" }, 401);
      state.accounts.unshift(reader);
      return ok({ user: reader });
    }
    if (path === "/auth/switch") {
      if (state.conflict) {
        state.accounts.reverse();
        return ok({ code: "account_changed", error: "账号已变更" }, 409);
      }
      expect(req.postDataJSON()).toEqual({ id: state.accounts[1].id });
      state.accounts.reverse();
      return ok({ user: state.accounts[0] });
    }
    if (path === "/auth/remove") {
      state.accounts = state.accounts.filter(
        (u) => u.id !== req.postDataJSON().id,
      );
      return accounts();
    }
    if (path === "/auth/logout") {
      if (state.logoutFailure) return ok({ error: "网络异常" }, 503);
      state.accounts.shift();
      return ok({ user: state.accounts[0] ?? null });
    }
    if (path === "/feed")
      return ok({
        posts: [
          {
            id: "365",
            text: user.username + " 的帖子",
            kind: "original",
            media: [],
            author: { id: "50", name: "样例作者", handle: "writer" },
          },
        ],
        total: 1,
      });
    if (path === "/status")
      return ok({ posts: 1, accounts: 1, targets: [], jobs: [] });
    if (path === "/accounts") return ok({ accounts: [] });
    return ok({});
  });
  await page.goto("/");
  await expect(page.getByText("keeper 的帖子")).toBeVisible();
  return state;
}

const mountain = {
  name: "山间来信",
  handle: "mountains",
  uid: "80",
  avatar: "/api/media/91",
  source: "binding",
};
const beach = {
  name: "看海",
  handle: "ocean",
  uid: "81",
  avatar: "/api/media/92",
  source: "binding",
};
test("多账号用户条在桌面、窄栏和手机共享同一次会话查询", async ({ page }) => {
  const state = await fixture(page, [keeper, reader, { id: 9, role: "user", username: "river" }]);
  const trigger = button(page, "账号菜单");
  await expect(trigger).toHaveAccessibleDescription("当前账号 @keeper，已登录 3 个账号");
  await expect(trigger.getByText("3 个账号", { exact: true })).toBeVisible();
  await trigger.click();
  const menu = page.getByRole("dialog", { name: "切换账号" });
  await expect(button(menu, "当前账号 @keeper")).toHaveAttribute("aria-current", "true");
  await expect(button(menu, "切换到 @reader")).toBeVisible();
  await expect(button(menu, "切换到 @river")).toBeVisible();
  await page.keyboard.press("Escape");
  for (const width of [840, 390]) {
    await page.setViewportSize({ width, height: 844 });
    await expect(trigger.getByText("3", { exact: true })).toBeVisible();
  }
  await button(page, "打开导航").click();
  const drawer = page.getByRole("dialog", { name: "备份站导航" });
  const row = button(drawer, "账号菜单");
  await expect(row.getByText("3 个账号", { exact: true })).toBeVisible();
  await row.click();
  await expect(button(menu, "切换到 @river")).toBeVisible();
  expect(state.calls.filter((p) => p === "/auth/accounts")).toHaveLength(1);
  expect(state.bad).toEqual([]);
});

test("其他标签移除账号后清除用户条计数，身份不匹配不暴露备用账号", async ({ page }) => {
  const state = await fixture(page);
  const trigger = button(page, "账号菜单");
  await expect(trigger).toContainText("2 个账号");
  state.deviceResponse = { currentId: 99, accounts: [{ id: 99, username: "someone", role: "user" }] };
  await page.evaluate(() => window.dispatchEvent(new StorageEvent("storage", {
    key: "archive.accounts.changed", newValue: "1",
  })));
  await expect(trigger).not.toContainText("2 个账号");
  await trigger.click();
  const menu = page.getByRole("dialog", { name: "切换账号" });
  await expect(menu).not.toContainText("someone");
  await expect(button(menu, "切换到 @reader")).toHaveCount(0);
  state.deviceResponse = null;
  state.accounts = [keeper];
  await button(menu, "重试").click();
  await expect(menu.getByRole("alert")).toHaveCount(0);
  await expect(button(menu, "当前账号 @keeper")).toBeVisible();
  expect(state.bad).toEqual([]);
});

test("解绑保留可选的 X 资料，单个账号也能从绑定页重新选用", async ({
  page,
}) => {
  const state = await fixture(page, [{ ...keeper, xProfile: mountain }]);
  state.profile = {
    profiles: [mountain],
    selectedUid: "80",
    showAvatar: true,
  };
  await button(page, "账号菜单").click();
  await button(page, "管理账号").click();
  const settings = page.getByRole("dialog", { name: "设置" });
  await expect(
    settings.getByRole("link", { name: "查看 @mountains 的归档" }),
  ).toHaveAttribute("href", "/authors/80");
  await button(settings, "解绑 X 账号").click();
  await expect(button(page, "账号菜单")).not.toContainText("山间来信");
  await expect(
    settings.getByRole("switch", { name: "显示 X 头像" }),
  ).toHaveCount(0);
  await page.goto("/account-import");
  const source = page.getByLabel("同步的 X 账号");
  await expect(source).toHaveValue("unlinked");
  await source.selectOption("80");
  await expect(button(page, "账号菜单")).toContainText("山间来信");
  await expect(button(page, "账号菜单").locator("img")).toBeVisible();
  await button(page, "账号菜单").click();
  await button(page, "管理账号").click();
  await settings.getByRole("link", { name: "查看 @mountains 的归档" }).click();
  await expect(page).toHaveURL(/\/authors\/80$/);
  await expect(settings).toHaveCount(0);
  expect(state.bad).toEqual([]);
});

test("绑定昵称与头像按本站账号显示，可改来源、隐藏并记住选择", async ({
  page,
}) => {
  await page.setViewportSize({ width: 1420, height: 850 });
  const state = await fixture(page, [
    { ...keeper, xProfile: mountain },
    reader,
  ]);
  state.profile = {
    profiles: [mountain, beach],
    selectedUid: null,
    showAvatar: true,
  };
  const bar = button(page, "账号菜单");
  await expect(bar).toContainText("keeper（山间来信）");
  await expect(bar.locator("bdi")).toBeVisible();
  expect(
    await bar.locator("bdi").evaluate((el) => el.scrollWidth <= el.clientWidth),
  ).toBe(true);
  await expect(bar.locator("img")).toHaveAttribute(
    "src",
    "/api/media/91?viewer=7",
  );
  await bar.click();
  await expect(button(page, "当前账号 @keeper")).toContainText(
    "keeper（山间来信）",
  );
  await button(page, "管理账号").click();
  const toggle = page.getByRole("switch", { name: "显示 X 头像" });
  await expect(toggle).toBeChecked();
  await page.getByLabel("同步的 X 账号").selectOption("81");
  await expect(bar).toContainText("keeper（看海）");
  await expect(bar.locator("img")).toHaveCount(0);
  await page.getByLabel("同步的 X 账号").selectOption("");
  await expect(bar.locator("img")).toBeVisible();
  state.failSave = true;
  await toggle.click();
  await expect(
    page.getByRole("region", { name: "X 资料显示" }).getByRole("alert"),
  ).toContainText("保存失败");
  await expect(toggle).toBeChecked();
  state.failSave = false;
  await toggle.click();
  await expect(toggle).not.toBeChecked();
  await expect(bar.locator("img")).toHaveCount(0);
  await page.reload();
  await expect(bar).toContainText("keeper（山间来信）");
  await expect(bar.locator("img")).toHaveCount(0);
  await bar.click();
  await button(page, "切换到 @reader").click();
  await expect(bar).toContainText("reader");
  await expect(bar).not.toContainText("山间来信");
  expect(state.bad).toEqual([]);
});
test("手机顶部、底部和侧栏共用绑定账号头像", async ({ page }) => {
  await page.setViewportSize({ width: 390, height: 844 });
  await fixture(page, [{ ...keeper, xProfile: mountain }, reader]);
  const drawer = button(page, "打开导航");
  await expect(drawer.locator("img")).toBeVisible();
  await expect(button(page, "账号菜单").locator("img")).toBeVisible();
  await drawer.click();
  const row = button(
    page.getByRole("dialog", { name: "备份站导航" }),
    "账号菜单",
  );
  await expect(row).toContainText("keeper（山间来信）");
  await expect(row.locator("img")).toBeVisible();
});

test("桌面用户条可添加本站账号，密码错误保留当前会话，切换后清空前一用户页面", async ({
  page,
}) => {
  const state = await fixture(page, [keeper]);
  await button(page, "账号菜单").click();
  await button(page, "添加已有账号").click();
  await page.getByLabel("用户名", { exact: true }).fill("reader");
  const password = page.getByLabel("密码", { exact: true });
  await password.fill("incorrect");
  await button(page, "登录").click();
  await expect(page.getByRole("dialog").getByRole("alert")).toContainText(
    "用户名或密码不正确",
  );
  await password.fill("mock-password");
  await button(page, "登录").click();
  await expect(page.getByText("reader 的帖子")).toBeVisible();
  await expect(page.getByText("keeper 的帖子")).toHaveCount(0);
  await expect(page.getByRole("link", { name: "抓取管理" })).toHaveCount(0);
  await page.reload();
  await button(page, "账号菜单").click();
  const group = page.getByRole("group", { name: "当前账号" });
  await expect(group).toBeInViewport({ ratio: 1 });
  await expect(group.locator('[aria-current="true"]')).toContainText("reader");
  await button(group, "切换到 @keeper").click();
  await expect(page.getByText("keeper 的帖子")).toBeVisible();
  expect(state.bad).toEqual([]);
  expect(
    await page.evaluate(() => JSON.stringify([sessionStorage, localStorage])),
  ).not.toContain("mock-password");
});

for (const width of [320, 390]) {
  test(
    width + "px 导航底部用户条始终可见，底栏可切换或退出当前账号",
    async ({ page }) => {
      await page.setViewportSize({ width, height: width === 320 ? 480 : 844 });
      const state = await fixture(page);
      const drawer = page.getByRole("dialog", { name: "备份站导航" });
      await button(page, "打开导航").click();
      const row = button(drawer, "账号菜单");
      await expect(row).toContainText("keeper");
      await expect(row).toBeInViewport({ ratio: 1 });
      await row.click();
      const group = page.getByRole("group", { name: "当前账号" });
      await expect(group).toBeInViewport({ ratio: 1 });
      await button(group, "切换到 @reader").click();
      await expect(page.getByText("reader 的帖子")).toBeVisible();
      const nav = page.getByRole("navigation", { name: "底部导航" });
      await button(nav, "账号菜单").click();
      await button(group, "退出登录 @reader").click();
      const confirm = page.getByRole("alertdialog");
      await expect(confirm).toContainText("@reader");
      await expect(button(confirm, "取消")).toBeFocused();
      expect(state.calls).not.toContain("/auth/logout");
      await button(confirm, "确认退出").click();
      await expect(page.getByText("keeper 的帖子")).toBeVisible();
      expect(state.calls.filter((p) => p === "/auth/logout")).toHaveLength(1);
      expect(state.accounts).toEqual([keeper]);
      expect(state.bad).toEqual([]);
    },
  );
}

test.describe("手机底栏误触保护", () => {
  test.use({ hasTouch: true, isMobile: true });
  for (const [width, height, inset] of [[390, 844, 34], [568, 256, 20]]) {
    test(`${width}px 菜单整条底栏均不可点击，滚到最后仍然留白`, async ({ page }) => {
      await page.setViewportSize({ width, height });
      const cdp = await page.context().newCDPSession(page);
      await cdp.send("Emulation.setSafeAreaInsetsOverride", { insets: { bottom: inset } });
      const state = await fixture(page);
      const nav = page.getByRole("navigation", { name: "底部导航" });
      const top = (await nav.boundingBox()).y;
      expect(height - top).toBeGreaterThanOrEqual(64 + inset);
      const avatar = await button(nav, "账号菜单").boundingBox();
      const tap = () => page.touchscreen.tap(avatar.x + avatar.width / 2, avatar.y + avatar.height / 2);
      await tap();
      await tap();
      const menu = page.getByRole("dialog", { name: "切换账号" });
      await expect(button(menu, "切换到 @reader")).toBeVisible();
      const exit = button(menu, "退出登录 @keeper");
      await exit.focus();
      await expect(exit).toBeInViewport({ ratio: 1 });
      const rect = await exit.boundingBox();
      expect(rect.y + rect.height).toBeLessThanOrEqual(top);
      expect(await menu.evaluate((el) => el.scrollWidth <= el.clientWidth)).toBe(true);
      for (const x of [24, width / 2, width - 24]) {
        await page.touchscreen.tap(x, top + 4);
        await page.touchscreen.tap(x, height - 4);
      }
      await expect(menu).toBeVisible();
      await expect(page.getByRole("alertdialog")).toHaveCount(0);
      expect(state.calls).not.toContain("/auth/switch");
      expect(state.calls).not.toContain("/auth/logout");
      await exit.press("Enter");
      await expect(button(page.getByRole("alertdialog"), "取消")).toBeFocused();
      await page.keyboard.press("Escape");
      await expect(exit).toBeFocused();
      await page.keyboard.press("Escape");
      await expect(menu).toHaveCount(0);
    });
  }

  test("连续轻触头像原位置保持账号菜单，取消登出仍能切换账号", async ({ page }) => {
    await page.setViewportSize({ width: 390, height: 844 });
    const state = await fixture(page);
    const trigger = button(page.getByRole("navigation", { name: "底部导航" }), "账号菜单");
    const box = await trigger.boundingBox();
    const tapAvatar = () =>
      page.touchscreen.tap(box.x + box.width / 2, box.y + box.height / 2);
    await tapAvatar();
    const menu = page.getByRole("dialog", { name: "切换账号" });
    await expect(menu).toBeVisible();
    await tapAvatar();
    const exit = button(menu, "退出登录 @keeper");
    await expect(exit).toBeVisible();
    expect(state.calls).not.toContain("/auth/logout");
    await expect(page.getByRole("alertdialog")).toHaveCount(0);
    const rect = await exit.boundingBox();
    expect(rect.x + rect.width).toBeLessThanOrEqual(box.x);
    const color = await exit.evaluate((el) => getComputedStyle(el).color);
    expect(color).not.toEqual(
      await button(menu, "管理账号").evaluate((el) => getComputedStyle(el).color),
    );
    await exit.tap();
    const confirm = page.getByRole("alertdialog");
    await expect(confirm).toContainText("@keeper");
    await button(confirm, "取消").tap();
    await expect(confirm).toHaveCount(0);
    await expect(menu).toBeVisible();
    expect(state.calls).not.toContain("/auth/logout");
    await button(menu, "切换到 @reader").tap();
    await expect(page.getByText("reader 的帖子")).toBeVisible();
  });
});

test("桌面退出默认聚焦取消，Esc 返回菜单，网络错误可原地重试", async ({ page }) => {
  const state = await fixture(page);
  const menu = page.getByRole("dialog", { name: "切换账号" });
  await button(page, "账号菜单").click();
  const exit = button(menu, "退出登录 @keeper");
  await exit.click();
  const confirm = page.getByRole("alertdialog");
  await expect(button(confirm, "取消")).toBeFocused();
  await page.keyboard.press("Escape");
  await expect(exit).toBeFocused();
  expect(state.calls).not.toContain("/auth/logout");
  await exit.press("Enter");
  state.logoutFailure = true;
  await button(confirm, "确认退出").click();
  await expect(confirm.getByRole("alert")).toBeVisible();
  expect(state.accounts[0].username).toBe("keeper");
  state.logoutFailure = false;
  await button(confirm, "确认退出").click();
  await expect(page.getByText("reader 的帖子")).toBeVisible();
  expect(state.calls.filter((p) => p === "/auth/logout")).toHaveLength(2);
});

test("管理账号只移除本设备上的备用登录，跨标签冲突不重放切换", async ({
  page,
}) => {
  const state = await fixture(page);
  await button(page, "账号菜单").click();
  await button(page, "管理账号").click();
  await button(page, "移除 @reader").click();
  await button(page, "确认移除").click();
  await expect(button(page, "移除 @reader")).toHaveCount(0);
  await expect(button(page, "账号菜单")).not.toContainText("2 个账号");
  expect(state.calls.filter((p) => p === "/auth/accounts")).toHaveLength(1);
  expect(state.accounts).toEqual([keeper]);
  await page.keyboard.press("Escape");
  state.accounts.push(reader);
  state.conflict = true;
  await button(page, "账号菜单").click();
  await button(page, "切换到 @reader").click();
  await expect(page.getByText("reader 的帖子")).toBeVisible();
  expect(state.calls.filter((p) => p === "/auth/switch")).toHaveLength(1);
  expect(state.bad).toEqual([]);
});
