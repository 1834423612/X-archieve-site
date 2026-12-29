import { test, expect } from "./reader-fixture";

const profile = {
  location: "海边",
  joined: "2016-04-10T08:30:00Z",
  verification: {
    verified: true,
    type: "organization",
    verified_at: "2019-03-10T08:30:00Z",
  },
  profession: "摄影师",
  website: {
    url: "https://example.org/notes",
    display_url: "example.org/notes",
  },
  birthday: { month: 4, day: 10 },
  about_account: {
    based_in: "新西兰",
    location_accurate: false,
    source: "Web",
    username_changes: { count: 2, last_changed_at: "2023-07-23T00:00:00Z" },
  },
  followers: 14687,
  following: 123,
  statuses: 4000,
  media_count: 103,
  likes: 0,
};
async function preview(page, facts = profile) {
  const account = {
    id: "425",
    handle: "frame",
    name: "光影日记",
    count: 206,
    bio: "旅行摄影，山与海之间。\n与 @garden 一起记录 #日常",
    avatar: "/api/media/1",
    banner: "/api/media/2",
    profile: facts,
  };
  const targets = [
    { author: account, handle: account.handle, state: "waiting" },
  ];
  await page.route("**/api/**", (r) => {
    const path = new URL(r.request().url()).pathname;
    if (path === "/api/status")
      return r.fulfill({
        json: { accounts: 1, posts: 206, jobs: [], targets },
      });
    if (path.startsWith("/api/media/"))
      return r.fulfill({
        contentType: "image/svg+xml",
        body: '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 500 200"><rect width="500" height="200" fill="#24647d"/><circle cx="240" cy="100" r="45" fill="#f6db94"/><path d="M0,100 L210,150 L500,72 V200 H0Z" fill="#0d4258"/></svg>',
      });
    const posts = Array.from({ length: 4 }, (_, i) => ({
      id: String(100 + i),
      kind: "original",
      text: "今天的风景",
      author: account,
      media: [],
      createdAt: "2026-01-03T00:00:00Z",
    }));
    return r.fulfill({
      json: {
        account,
        targets,
        accounts: [account],
        posts,
        jobs: [],
        total: posts.length,
        nextCursor: null,
        export: null,
      },
    });
  });
  await page.goto("/authors/425");
  const header = page.getByRole("region", { name: "作者资料" });
  await expect(header.getByText("@frame", { exact: true })).toBeVisible();
  await expect(
    header.getByRole("button", { name: "抓取设置 @frame" }),
  ).toBeVisible();
  return header;
}

for (const width of [360, 1440]) {
  test("资料页保留账号信息和操作间距 " + width, async ({ page }) => {
    await page.setViewportSize({ width, height: 890 });
    const header = await preview(page);
    const capture = header.getByRole("button", { name: "抓取设置 @frame" });
    const create = header.getByRole("button", { name: "生成离线包" });
    await expect(header.getByText("海边", { exact: true })).toBeVisible();
    await expect(header.getByText("摄影师")).toBeVisible();
    const top = (await capture.boundingBox()).y;
    expect(Math.abs(top - (await create.boundingBox()).y)).toBeLessThan(2);
    const box = await header.boundingBox();
    expect(
      box.y + box.height - top - (await capture.boundingBox()).height,
    ).toBeGreaterThanOrEqual(12);
    const info = header.getByRole("button", { name: /2016年4月.*加入/ });
    await info.click();
    const about = page.getByRole("dialog", { name: "关于此账号" });
    await expect(about).toBeVisible();
    await expect(about.getByText("2 次用户名更改")).toBeVisible();
    await expect(about.getByText(/上次更改时间.*2023年7月/)).toBeVisible();
    await expect(about.getByText(/新西兰/)).toBeVisible();
    await expect(about.getByText("Web", { exact: true })).toBeVisible();
    await page.goBack();
    await expect(about).toHaveCount(0);
    await expect(header).toBeVisible();
    expect(
      await page.evaluate(() => document.documentElement.scrollWidth),
    ).toBe(width);
  });
}
test("关于此账号保留零次改名、不推断缺失的日期或地理位置", async ({ page }) => {
  const header = await preview(page, {
    about_account: { username_changes: { count: 0 } },
  });
  await header.getByRole("button", { name: "关于此账号" }).click();
  const about = page.getByRole("dialog", { name: "关于此账号" });
  await expect(about.getByText("0 次用户名更改")).toBeVisible();
  await expect(about).not.toContainText("加入日期");
  await expect(about).not.toContainText("上次更改时间");
  await expect(about).not.toContainText("账号所在地");
  await about.getByRole("button", { name: "返回作者资料" }).click();
  await expect(about).toHaveCount(0);
});

test("回复标签打开账号信息再返回，保留当前标签和阅读位置", async ({ page }) => {
  const header = await preview(page);
  const reply = page.getByRole("link", { name: "回复", exact: true }).first();
  await reply.click();
  await expect(reply).toHaveAttribute("aria-current", "page");
  await page.evaluate(() => window.scrollTo(0, 142));
  await header.getByRole("button", { name: /2016年4月.*加入/ }).click();
  const about = page.getByRole("dialog", { name: "关于此账号" });
  await expect(about).toBeVisible();
  await page.goBack();
  await expect(about).toHaveCount(0);
  await expect(reply).toHaveAttribute("aria-current", "page");
  await expect.poll(() => page.evaluate(() => scrollY)).toBe(142);
});
