import { expect, test } from "./reader-fixture";

const result = {
  choices: [
    { label: "春天", votes: 38, percentage: 74.5, image: "/api/media/spring" },
    { label: "秋天", votes: 13, percentage: 25.5, image: "/api/media/autumn" },
  ],
  totalVotes: 51,
  final: true,
};
const post = {
  id: "88",
  author: { id: "7", name: "读书人", handle: "reader" },
  createdAt: "2025-05-01T10:00:00Z",
  text: "你最喜欢哪个季节？",
  kind: "original",
  media: [],
  poll: result,
};

async function archive(page, posts, versions = []) {
  await page.route("**/api/**", (route) => {
    const { pathname } = new URL(route.request().url());
    if (pathname.startsWith("/api/media/"))
      return route.fulfill({
        contentType: "image/png",
        body: Buffer.from(
          "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mNk+A8AAQUBAScY42YAAAAASUVORK5CYII=",
          "base64",
        ),
      });
    if (pathname === "/api/posts/88")
      return route.fulfill({ json: { post, versions, replies: [] } });
    if (pathname === "/api/feed")
      return route.fulfill({ json: { posts, nextCursor: null, total: posts.length } });
    if (pathname === "/api/accounts")
      return route.fulfill({ json: { accounts: [post.author] } });
    return route.fulfill({
      json: { accounts: 1, posts: posts.length, targets: [], jobs: [] },
    });
  });
}

test("旧来源合并了同名选项时标明不完整，不展示虚假的一致投票", async ({ page }) => {
  await archive(page, [{ ...post, poll: { incomplete: true, choices: [{ label: "春天" }] } }]);
  await page.goto("/");
  await expect(page.getByText("投票 · 选项记录不完整")).toBeVisible();
  await expect(page.getByText("100%")).toHaveCount(0);
});

test("带图投票保留选项对应顺序，点选项打开详情，历史保留各自的票数", async ({ page }) => {
  await page.setViewportSize({ width: 390, height: 820 });
  await archive(page, [post], [{
    id: "old", observedAt: post.createdAt, text: post.text, media: [],
    poll: {
      choices: [{ label: "春天", votes: 2 }, { label: "秋天", votes: 2 }],
      totalVotes: 4, final: false, endsAt: "2025-05-02T10:00:00Z",
    },
  }]);
  await page.goto("/");
  const feed = page.getByRole("group", { name: "投票" });
  await expect(feed).toContainText("51 票 · 最终结果");
  await expect(feed.locator("img")).toHaveCount(2);
  await expect(feed.locator("img").first()).toHaveAttribute("src", /^\/api\/media\/spring\?viewer=1$/);
  await expect(feed.locator("img").last()).toHaveAttribute("src", /^\/api\/media\/autumn\?viewer=1$/);
  await feed.getByText("春天", { exact: true }).click();
  await expect(page).toHaveURL(/\/posts\/88$/);
  const focus = page.locator("#focused-post").getByRole("group", { name: "投票" });
  await expect(focus.getByText("75%")).toBeVisible();
  await expect(focus.getByText("25%")).toBeVisible();
  await expect(focus.getByRole("button")).toHaveCount(0);
  await page.locator("#versions summary").click();
  const history = page.locator("#versions").getByRole("group", { name: "投票" });
  await expect(history).toContainText("4 票 · 抓取时进行中");
  await expect(history).not.toContainText("最终结果");
  await expect(history.getByText("50%")).toHaveCount(2);
  await expect(history.locator("img")).toHaveCount(0);
});

test("引用内保留百分比，不请求外链，无票和未知票数不同，窄屏长选项换行", async ({ page }) => {
  await page.setViewportSize({ width: 320, height: 760 });
  const labels = [{ label: "长选项".repeat(18) }, { label: "其他" }];
  const vote = {
    choices: [
      { ...labels[0], image: "https://example.invalid/1", percentage: 60 },
      { ...labels[1], percentage: 40 },
    ],
  };
  const leaked = [];
  page.on("request", (request) => {
    if (request.url().includes("example.invalid")) leaked.push(request.url());
  });
  await archive(page, [
    { ...post, poll: null, quoteId: "7", quote: { ...post, id: "7", poll: vote } },
    { ...post, id: "89", poll: { choices: labels, final: null } },
    { ...post, id: "90", poll: { choices: labels, totalVotes: 0, final: true } },
  ]);
  await page.goto("/");
  const quote = page.getByRole("link", { name: "查看引用的帖子" });
  await expect(quote.getByText("60%")).toBeVisible();
  await expect(quote.getByText("40%")).toBeVisible();
  const unknown = page.locator('[data-post-id="89"]').getByRole("group", { name: "投票" });
  await expect(unknown).toContainText("投票快照");
  await expect(unknown).not.toContainText("0 票");
  await expect(unknown).not.toContainText("%");
  await expect(page.locator('[data-post-id="90"]')).toContainText("0 票 · 最终结果");
  expect(leaked).toEqual([]);
  expect(await page.evaluate(() => document.documentElement.scrollWidth)).toBe(320);
});

test("图片保存后只更新投票选项，使用站内受保护链接", async ({ page }) => {
  await page.clock.install();
  const pending = { id: "981", kind: "image", status: "queued", url: null };
  await archive(page, [{
    ...post,
    poll: {
      ...result,
      choices: [
        { label: "春天", votes: 38, imageMedia: pending },
        { label: "秋天", votes: 13 },
      ],
    },
  }]);
  const calls = [];
  await page.route("**/api/media-status?*", (route) => {
    calls.push(new URL(route.request().url()).searchParams.get("ids"));
    return route.fulfill({
      json: { media: [{ id: "981", status: "ready", url: "/api/media/981" }] },
    });
  });
  await page.goto("/");
  const poll = page.getByRole("group", { name: "投票" });
  await expect(poll.getByRole("img", { name: /等待下载/ })).toBeVisible();
  await page.clock.fastForward(2500);
  await expect(poll.locator('img[src="/api/media/981?viewer=1"]')).toHaveCount(1);
  await page.clock.fastForward(60000);
  expect(calls).toEqual(["981"]);
});

const openPoll = {
  choices: [{ label: "春天", votes: 2 }, { label: "秋天", votes: 2 }],
  totalVotes: 4, final: false, endsAt: "2025-05-02T10:00:00Z",
};

test("可见投票到期合并复查，引用去重，已结束或不可访问的停止复查", async ({ page }) => {
  await page.setViewportSize({ width: 1200, height: 1650 });
  await page.clock.install({ time: new Date("2025-05-02T09:59:00Z") });
  const active = { ...post, poll: openPoll };
  await archive(page, [
    active,
    { ...active, id: "89", quoteId: "88", quote: active },
    { ...post, id: "90" },
  ]);
  const calls = [];
  await page.route("**/api/polls?*", (route) => {
    const ids = new URL(route.request().url()).searchParams.get("ids");
    calls.push(ids.split(",").sort());
    return route.fulfill({ json: { polls: { 88: calls.length === 1 ? openPoll : result } } });
  });
  await page.goto("/");
  const polls = page.getByRole("group", { name: "投票" });
  await expect(polls).toHaveCount(4);
  await page.clock.fastForward(30000);
  expect(calls).toEqual([]);
  await page.clock.fastForward(45000);
  await expect.poll(() => calls).toEqual([["88", "89"]]);
  await page.clock.fastForward(10000);
  expect(calls).toHaveLength(1);
  await page.clock.fastForward(120000);
  await expect(polls.filter({ hasText: "51 票 · 最终结果" })).toHaveCount(3);
  await page.clock.fastForward(3600000);
  expect(calls).toEqual([["88", "89"], ["88"]]);
  await expect(polls.filter({ hasText: "4 票 · 抓取时进行中" })).toHaveCount(1);
});

test("投票仅在前台且进入视口后复查，切至详情复用结果，历史快照不变", async ({ page }) => {
  await page.setViewportSize({ width: 390, height: 760 });
  await page.clock.install({ time: new Date("2025-05-03T10:00:00Z") });
  const active = { ...post, poll: openPoll };
  await archive(page, [
    ...Array.from({ length: 15 }, (_, i) => ({ ...post, id: String(200 + i), poll: null })),
    active,
  ]);
  await page.route("**/api/posts/88", (route) =>
    route.fulfill({ json: { post: active, replies: [], versions: [{ ...active, observedAt: post.createdAt }] } }),
  );
  let calls = 0;
  await page.route("**/api/polls?*", (route) => {
    calls++;
    return route.fulfill({ json: { polls: { 88: result } } });
  });
  await page.goto("/");
  const poll = page.getByRole("group", { name: "投票" });
  await expect(poll).not.toBeInViewport();
  await page.clock.fastForward(15000);
  expect(calls).toBe(0);
  await page.evaluate(() => {
    Object.defineProperty(document, "hidden", { configurable: true, value: true });
    document.dispatchEvent(new Event("visibilitychange"));
  });
  await poll.scrollIntoViewIfNeeded();
  await expect(poll).toBeInViewport();
  await page.clock.fastForward(15000);
  expect(calls).toBe(0);
  await page.evaluate(() => {
    delete document.hidden;
    document.dispatchEvent(new Event("visibilitychange"));
  });
  await page.clock.fastForward(10000);
  await expect(poll).toContainText("51 票 · 最终结果");
  await poll.getByText("春天", { exact: true }).click();
  await expect(page.locator("#focused-post")).toContainText("51 票 · 最终结果");
  await page.locator("#versions summary").click();
  await page.clock.fastForward(120000);
  await expect(page.locator("#versions")).toContainText("4 票 · 抓取时进行中");
  expect(calls).toBe(1);
});

test("未知截止时间的快照按较长间隔复查，暂时失败后保留原始计票", async ({ page }) => {
  await page.clock.install();
  await archive(page, [{ ...post, poll: { ...openPoll, endsAt: null, final: null } }]);
  let calls = 0;
  await page.route("**/api/polls?*", (route) => {
    calls++;
    return calls === 1 ? route.fulfill({ status: 503, json: {} })
      : route.fulfill({ json: { polls: { 88: result } } });
  });
  await page.goto("/");
  const poll = page.getByRole("group", { name: "投票" });
  await expect(poll).toBeInViewport();
  await page.clock.fastForward(300000);
  expect(calls).toBe(0);
  await page.clock.fastForward(360000);
  await expect.poll(() => calls).toBe(1);
  await expect(poll).toContainText("4 票 · 投票快照");
  await page.clock.fastForward(3600000);
  await expect(poll).toContainText("51 票 · 最终结果");
  expect(calls).toBe(2);
});

test("同批到期投票每次最多 32 条，后一批限速且不重复", async ({ page }) => {
  await page.setViewportSize({ width: 1200, height: 12000 });
  await page.clock.install({ time: new Date("2025-05-02T09:59:00Z") });
  const posts = Array.from({ length: 35 }, (_, i) => ({
    ...post, id: String(300 + i).padEnd(20, "0"), poll: openPoll,
  }));
  await archive(page, posts);
  const batches = [];
  await page.route("**/api/polls?*", (route) => {
    const ids = new URL(route.request().url()).searchParams.get("ids").split(",");
    batches.push(ids);
    return route.fulfill({ json: { polls: Object.fromEntries(ids.map((id) => [id, result])) } });
  });
  await page.goto("/");
  const polls = page.getByRole("group", { name: "投票" });
  await expect(polls).toHaveCount(35);
  await expect(polls.last()).toBeInViewport();
  await page.clock.fastForward(90000);
  await expect(polls.filter({ hasText: "51 票" })).toHaveCount(32);
  expect(batches.map((ids) => ids.length)).toEqual([32]);
  await page.clock.fastForward(3000);
  await expect(polls.filter({ hasText: "51 票" })).toHaveCount(35);
  expect(batches.map((ids) => ids.length)).toEqual([32, 3]);
  expect(batches.flat().sort()).toEqual(posts.map((p) => p.id));
});

test("未注明截止时间的投票补回时间后按新截止时间复查", async ({ page }) => {
  await page.clock.install({ time: new Date("2025-05-02T09:48:00Z") });
  await archive(page, [{ ...post, poll: { ...openPoll, endsAt: null } }]);
  let calls = 0;
  await page.route("**/api/polls?*", (route) => {
    calls++;
    return route.fulfill({ json: { polls: { 88: calls === 1 ? openPoll : result } } });
  });
  await page.goto("/");
  const poll = page.getByRole("group", { name: "投票" });
  await expect(poll).toBeInViewport();
  await page.clock.fastForward(630000);
  await expect(poll).toContainText("截至");
  await page.clock.fastForward(100000);
  await expect(poll).toContainText("51 票 · 最终结果");
  expect(calls).toBe(2);
});
