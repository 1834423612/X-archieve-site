import { expect, test } from "./reader-fixture";

const author = {
  id: "41",
  handle: "paper",
  name: "归档作者",
  bio: '合作@Field_1，#山野摄影。https://example.org/map?q=1#east <svg onload="window.bioXss=1">',
  profile: { website: { url: "javascript:alert(1)", display_url: "假网站" } },
};

test.beforeEach(async ({ page }) => {
  await page.route("**/api/**", (route) =>
    route.fulfill({
      json: {
        account: author,
        accounts: [author],
        posts: [],
        targets: [],
        jobs: [],
      },
    }),
  );
});

test("简介中的提及、话题和网址可独立导航，原始 HTML 仅作为文字显示", async ({
  page,
}) => {
  await page.goto("/authors/41");
  const region = page.getByRole("region", { name: "作者资料" });
  await expect(region).toContainText("合作");
  const mention = region.getByRole("link", { name: "@Field_1" });
  await expect(mention).toHaveAttribute("href", "/authors/Field_1");
  const link = region.getByRole("link", {
    name: "https://example.org/map?q=1#east",
  });
  await expect(link).toHaveAttribute(
    "href",
    "https://example.org/map?q=1#east",
  );
  await expect(link).toHaveAttribute("rel", /noreferrer/);
  await expect(link).toHaveAttribute("target", "_blank");
  await expect(region).toContainText('<svg onload="window.bioXss=1">');
  await expect(region.locator("[onload],a[href^='javascript:']")).toHaveCount(
    0,
  );
  await region.getByRole("link", { name: "#山野摄影" }).click();
  await expect(page).toHaveURL(
    (url) =>
      url.pathname === "/search" && url.searchParams.get("q") === "#山野摄影",
  );
});

test("归档作者列表的整行链接不遮挡简介中的提及", async ({ page }) => {
  await page.goto("/authors");
  const row = page.locator('[data-reading-item="author-41"]');
  await row.getByRole("link", { name: "@Field_1" }).click();
  await expect(page).toHaveURL(/\/authors\/Field_1$/);
  const tabs = page.getByRole("navigation", { name: "作者时间线" });
  await page.evaluate(() => window.scrollTo(0, 140));
  await tabs.getByRole("link", { name: "回复" }).click();
  await expect(page).toHaveURL(/\/authors\/Field_1\?kind=reply$/);
  await expect.poll(() => page.evaluate(() => window.scrollY)).toBe(140);
});

test("提及的账号不在可读归档中时，提供手动前往 X 的入口", async ({ page }) => {
  await page.route("**/api/accounts/Field_1", (route) =>
    route.fulfill({ status: 404, json: {} }),
  );
  await page.goto("/authors/41");
  const region = page.getByRole("region", { name: "作者资料" });
  await region.getByRole("link", { name: "@Field_1" }).click();
  const external = page.getByRole("link", { name: "在 X 上查看 @Field_1" });
  await expect(external).toHaveAttribute("href", "https://x.com/Field_1");
  await expect(external).toHaveAttribute("rel", /noreferrer/);
  await expect(page.getByRole("button", { name: "重试" })).toHaveCount(0);
});
