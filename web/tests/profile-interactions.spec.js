import { test, expect } from "./reader-fixture";

const author = {
  id: "82",
  name: "山野",
  handle: "fields",
  count: 38,
  profile: {
    verification: { verified: true, type: "individual" },
    joined: "2017-05-01T00:00:00Z",
    about_account: {
      based_in: "英国",
      source: "Web",
      username_changes: { count: 2 },
    },
    website: { url: "https://example.org/", display_url: "example.org" },
    profession: "摄影师",
    location: "湖边",
    following: 3,
    followers: 809,
  },
};

test("作者昵称、用户名和整帖空白分别导航，返回保持原有列表和外壳", async ({
  page,
}) => {
  let loads = 0;
  await page.route("**/api/**", (r) => {
    const url = new URL(r.request().url());
    if (
      url.pathname === "/api/feed" &&
      !url.searchParams.get("owner") &&
      !url.searchParams.has("checkHead")
    )
      loads++;
    if (url.pathname === "/api/status")
      return r.fulfill({
        json: { posts: 40, accounts: 1, targets: [], jobs: [] },
      });
    const post = (id) => ({
      id: String(id),
      author,
      media: [],
      text: "相册 " + id,
      kind: "original",
    });
    return r.fulfill({
      json: {
        account: author,
        accounts: [author],
        post: post(17),
        replies: [],
        versions: [],
        posts: Array.from({ length: 40 }, (_, i) => post(i)),
        targets: [],
        jobs: [],
      },
    });
  });
  await page.goto("/");
  const row = page.locator('article[data-post-id="17"]');
  await row.evaluate((el) => el.scrollIntoView({ block: "center" }));
  const y = await page.evaluate(() => {
    window.navNode = document.querySelector("nav");
    return scrollY;
  });
  await row.getByRole("link", { name: "山野" }).first().click();
  const region = page.getByRole("region", { name: "作者资料" });
  await expect(region.getByRole("img", { name: "认证账号" })).toBeVisible();
  await expect(region.getByText("摄影师")).toBeVisible();
  await expect(
    region.getByRole("link", { name: "example.org" }),
  ).toHaveAttribute("href", "https://example.org/");
  await region.getByText(/2017年5月 加入/).click();
  await expect(page.getByText("英国")).toBeVisible();
  await page.keyboard.press("Escape");
  await row.evaluate((el) => el.scrollIntoView({ block: "center" }));
  const profileY = await page.evaluate(() => scrollY);
  await row.click({ position: { x: 4, y: 6 } });
  await expect(page).toHaveURL(/posts\/17$/);
  await page.goBack();
  await expect(region).toBeAttached();
  await expect(row).toBeInViewport();
  await expect.poll(() => page.evaluate(() => scrollY)).toBe(profileY);
  await page.getByRole("link", { name: "返回时间线" }).click();
  await expect(row).toBeInViewport();
  await expect.poll(() => page.evaluate(() => scrollY)).toBe(y);
  await row.click({ position: { x: 4, y: 6 } });
  await expect(page).toHaveURL(/posts\/17$/);
  await page.goBack();
  await expect(row).toBeInViewport();
  await expect(row.getByRole("link", { name: "@fields" })).toHaveAttribute(
    "href",
    "/authors/82",
  );
  expect(await page.evaluate(() => window.navNode?.isConnected)).toBe(true);
  expect(loads).toBe(1);
});
