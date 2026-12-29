import { expect, test } from "./reader-fixture";

const author = {
  id: "1001",
  name: "青山",
  handle: "mountains",
  remoteState: "suspended",
  unavailablePosts: 3,
};
const accounts = [
  author,
  { id: "1002", name: "远山", remoteState: "protected" },
  { id: "1003", name: "海岛", remoteState: "unavailable" },
  { id: "1004", name: "月色", remoteState: null, unavailablePosts: 1 },
  { id: "1005", name: "蓝天", remoteState: null, unavailablePosts: 0 },
  { id: null, handle: "legacy", name: "旧记录", remoteState: "suspended" },
];
const archived = ["deleted", "restricted", "unavailable", null].map(
  (remoteState, i) => ({
    id: String(400 + i),
    author,
    text: "本地档案 " + i,
    kind: "original",
    media: [],
    createdAt: "2025-01-12T08:30:00Z",
    remoteState,
    remoteObservedAt: remoteState ? "2025-05-17T11:15:00Z" : null,
  }),
);

async function mockArchive(page, knownPin = false) {
  const queries = [];
  await page.route("**/api/**", (route) => {
    const url = new URL(route.request().url());
    const path = url.pathname;
    const send = (json) => route.fulfill({ json });
    if (path === "/api/status")
      return send({
        targets: [],
        jobs: [],
        accounts: accounts.length,
        posts: 4,
        verifiedMedia: 0,
        discoveredMedia: 0,
      });
    if (path === "/api/accounts") return send({ accounts });
    if (path === "/api/accounts/1001") return send({ account: author });
    if (path === "/api/accounts/1001/exports") return send({ export: null });
    if (path === "/api/cleanup/authors/1001")
      return send({ posts: archived, total: 4, nextCursor: null });
    if (path === "/api/storage") return send({ bytes: 0, files: 0 });
    if (path === "/api/feed") {
      const query = Object.fromEntries(url.searchParams);
      queries.push(query);
      const posts = archived.filter(
        (p) =>
          (!query.remote || p.remoteState) &&
          (!query.kind || query.kind === "all" || p.kind === query.kind),
      );
      if (knownPin && query.owner === author.id && query.kind === "original") {
        posts.unshift({ ...posts.pop(), pinned: true });
      }
      return send({ posts, total: posts.length, nextCursor: null });
    }
    if (path.startsWith("/api/posts/")) {
      const post = archived.find((p) => p.id === path.split("/").at(-1));
      return send({ post, replies: [], versions: [] });
    }
    return route.fulfill({ status: 404 });
  });
  return queries;
}

test("作者主页仅按来源证据展示置顶，其他页面仍按时间排列", async ({ page }) => {
  await page.setViewportSize({ width: 360, height: 760 });
  await mockArchive(page, true);
  await page.goto("/authors/1001");
  const label = page.getByText("置顶", { exact: true });
  await expect(label).toBeVisible();
  await expect(label.locator("svg")).toBeVisible();
  await expect(page.locator("article").first()).toContainText("本地档案 3");
  await page.goto("/");
  await expect(
    page.getByText("本地档案 0", { exact: true }).first(),
  ).toBeVisible();
  await expect(label).toHaveCount(0);
});

test("归档作者可同时按名称和停用状态筛选，排除仅帖子不可见的作者", async ({
  page,
}) => {
  await mockArchive(page);
  await page.goto("/authors");
  const main = page.getByRole("main");
  const reported = main.getByRole("listitem").filter({ hasText: "青山" });
  await expect(reported.getByText("来源报告账号已停用")).toBeVisible();
  await expect(reported).not.toContainText("本站未独立核实");
  await expect(main).not.toContainText("原账号已封禁");
  await expect(main.getByText("原账号已设为私密")).toHaveCount(0);
  await expect(main.getByRole("img", { name: "受保护账号" })).toBeVisible();
  const unavailable = main.getByRole("listitem").filter({ hasText: "海岛" });
  await expect(unavailable).not.toContainText("暂时无法读取账号");
  await expect(unavailable).not.toContainText("不代表账号已停用");
  await expect(unavailable).not.toContainText("来源报告账号已停用");
  await expect(main.getByText("蓝天")).toBeVisible();
  const legacy = main.getByRole("listitem").filter({ hasText: "@legacy" });
  await expect(legacy).not.toContainText("账号状态待核实");
  await expect(legacy).not.toContainText("来源报告账号已停用");
  await main.getByRole("link", { name: /原站已停用.*1/ }).click();
  await expect(page).toHaveURL(/\/authors\?remote=unavailable$/);
  await expect(main.getByText("蓝天")).toHaveCount(0);
  await expect(main.getByText("月色")).toHaveCount(0);
  const search = main.getByLabel("查找作者");
  await search.fill("山");
  await expect(main.getByText("海岛")).toHaveCount(0);
  await expect(main.getByText("远山")).toHaveCount(0);
  await main.getByRole("link", { name: /青山/ }).click();
  await expect(main.getByRole("heading", { name: "青山" })).toBeVisible();
  await page.goBack();
  await expect(main.getByRole("link", { name: /原站已停用/ })).toHaveAttribute(
    "aria-current",
    "page",
  );
  await main.getByRole("link", { name: /全部作者/ }).click();
  await expect(main.getByText("蓝天")).toBeVisible();
});

test("窄屏作者列表直接进入异常帖子，按内容类型筛选保留来源条件", async ({
  page,
}) => {
  const requests = await mockArchive(page);
  await page.setViewportSize({ width: 320, height: 620 });
  await page.goto("/authors?remote=unavailable");
  await page.getByRole("link", { name: "3 条帖子在 X 不可见" }).click();
  await expect(
    page.getByRole("heading", { name: "原站不可用的帖子" }),
  ).toBeVisible();
  const tabs = page.getByRole("navigation", { name: "作者时间线" });
  await tabs.getByRole("link", { name: "回复" }).click();
  await expect
    .poll(() => requests.at(-1))
    .toMatchObject({ owner: author.id, remote: "unavailable", kind: "reply" });
  await expect(page.getByText("没有匹配的帖子")).toBeVisible();
  await page.getByRole("button", { name: "筛选条件" }).click();
  const filters = page.getByRole("dialog", { name: "筛选条件" });
  await expect(filters.getByLabel("原站状态")).toHaveValue("unavailable");
  await filters.getByLabel("内容类型").selectOption("");
  await filters.getByRole("button", { name: "应用筛选" }).click();
  await expect(page.getByRole("article")).toHaveCount(3);
  expect(requests.at(-1).remote).toBe("unavailable");
});

test("个人页来源分区能排序、清除并返回，已删除和读取受限分别保留备份", async ({
  page,
}) => {
  const requests = await mockArchive(page);
  await page.setViewportSize({ width: 320, height: 640 });
  await page.goto("/authors/1001");
  const profile = page.getByRole("region", { name: "作者资料" });
  await expect(profile.getByText("来源报告账号已停用")).toBeVisible();
  await expect(profile.getByRole("button", { name: /恢复同步|加入同步|抓取设置/ })).toHaveCount(0);
  await expect(profile).not.toContainText("本站未独立核实");
  await profile
    .getByRole("link", { name: /3 条帖子在 X 不可见/ })
    .click();
  await expect(page).toHaveURL(/1001\?kind=all&remote=unavailable$/);
  const items = page.getByRole("article");
  await expect(items).toHaveCount(3);
  expect(requests.at(-1)).toMatchObject({
    owner: author.id,
    remote: "unavailable",
  });
  await expect(items.nth(0)).toContainText("X 已删除原帖");
  await expect(items.nth(1)).toContainText("X 已限制访问");
  await expect(items.nth(2)).toContainText("原帖在 X 暂不可见");
  await expect(items.nth(2)).not.toContainText("删除");
  await expect(items.nth(0)).toContainText(archived[0].text);
  const filter = page.getByRole("button", { name: "筛选条件" });
  const bounds = await filter.boundingBox();
  expect(bounds.x + bounds.width).toBeLessThanOrEqual(320 - 72);
  await page.getByLabel("排列顺序").first().selectOption("oldest");
  await expect
    .poll(() => requests.at(-1))
    .toMatchObject({ owner: author.id, remote: "unavailable", sort: "oldest" });
  expect(
    await page.evaluate(() => document.documentElement.scrollWidth),
  ).toBeLessThanOrEqual(320);
  await filter.click();
  await page.getByRole("button", { name: "清除筛选" }).click();
  await expect(items).toHaveCount(4);
  expect(requests.at(-1).remote).toBeUndefined();
  await expect(items.nth(3)).not.toContainText("原帖");
  await page.goBack();
  await expect(items).toHaveCount(3);
  await profile.getByRole("link", { name: /返回作者时间线/ }).click();
  await expect(page).toHaveURL(/\/authors\/1001$/);
  await expect(items).toHaveCount(4);
  const name = "清理 @mountains 的帖子";
  await profile.getByRole("button", { name }).click();
  const cleanup = page.getByRole("dialog", { name });
  await expect(cleanup).toContainText("青山");
  await expect(cleanup.getByRole("listitem")).toHaveCount(4);
  await expect(cleanup.getByRole("checkbox", { checked: true })).toHaveCount(0);
  await expect(page).toHaveURL(/\/authors\/1001$/);
});

test("详情保留原帖正文和上次核对时间，来历不明的筛选参数不会发到后端", async ({
  page,
}) => {
  const requests = await mockArchive(page);
  await page.goto("/posts/400");
  const focused = page.locator("#focused-post");
  await expect(focused).toContainText("X 已删除原帖");
  await expect(focused).toContainText(archived[0].text);
  await expect(
    focused.locator('time[datetime="2025-05-17T11:15:00Z"]'),
  ).toContainText("2025");
  await page.goto("/authors/1001?remote=deleted");
  await expect(page.getByRole("article")).toHaveCount(4);
  expect(requests.at(-1).remote).toBeUndefined();
});
