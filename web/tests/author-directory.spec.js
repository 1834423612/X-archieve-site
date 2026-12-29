import { expect, test } from "./reader-fixture";

async function directory(page, accounts) {
  const requests = [];
  await page.route("**/api/**", (route) => {
    const url = new URL(route.request().url());
    if (url.pathname === "/api/accounts") {
      requests.push(url.search);
      return route.fulfill({ json: { accounts } });
    }
    return route.fulfill({
      json: { accounts: 0, posts: 0, jobs: [], targets: [] },
    });
  });
  await page.goto("/authors");
  const main = page.getByRole("main");
  await expect(main.getByLabel("查找作者")).toBeVisible();
  return { main, requests };
}

test("作者筛选只匹配用户名和昵称，不把简介、任务状态或单帖状态当作账号状态", async ({
  page,
}) => {
  await page.setViewportSize({ width: 320, height: 720 });
  const { main } = await directory(page, [
    { id: "1", handle: "Seaside", name: "小岛", accountStatus: "protected" },
    {
      id: "2",
      handle: "writer",
      name: "Seaside",
      state: "paused",
      accountStatus: "public",
    },
    {
      id: "3",
      handle: "reader",
      name: "读者",
      bio: "Seaside 小岛",
      accountStatus: "suspected",
    },
    {
      id: "4",
      handle: "unknown",
      name: "未知",
      unavailablePosts: 3,
      accountStatus: "unknown",
    },
  ]);
  const rows = main.getByRole("listitem");
  const box = main.getByLabel("查找作者");
  await expect(rows.filter({ hasText: "@reader" })).toContainText("疑似停用");
  await expect(rows.filter({ hasText: "@unknown" })).toContainText("暂无资料");
  await expect(rows.filter({ hasText: "@writer" })).toContainText("公开");
  await box.fill("seaSIDE");
  await expect(rows).toHaveCount(2);
  await box.fill(" @seaSide ");
  await expect(rows).toHaveCount(1);
  await expect(rows).toContainText("小岛");
  await box.fill("小岛");
  await expect(rows).toHaveCount(1);
  await main.getByRole("button", { name: "清空作者搜索" }).click();
  await main.getByRole("link", { name: /私密账号/ }).click();
  await expect(rows).toHaveCount(1);
  await expect(rows.getByRole("img", { name: "受保护账号" })).toBeVisible();
  await box.fill("writer");
  await expect(rows).toHaveCount(0);
  await expect(main.getByText("没有找到作者")).toBeVisible();
  expect(
    await page.evaluate(() => document.documentElement.scrollWidth),
  ).toBeLessThanOrEqual(320);
});

const alphabet = () =>
  Array.from({ length: 104 }, (_, i) => ({
    id: String(i + 1),
    handle: String.fromCharCode(97 + (i % 26)) + i,
    name: String.fromCharCode(90 - (i % 26)) + "作者" + i,
    accountStatus: "public",
    count: i,
  }));

for (const width of [360, 1360]) {
  test(
    "按昵称排序时可拖动字母定位，键盘和其他排序也可用 " + width,
    async ({ page }) => {
      await page.setViewportSize({ width, height: 730 });
      const { main } = await directory(page, alphabet().reverse());
      const rail = main.getByRole("slider", { name: "按昵称首字母定位" });
      await expect(main.getByRole("listitem").first()).toContainText("@z25");
      await expect(rail).toBeInViewport();
      const rect = await rail.boundingBox();
      if (width === 360) {
        const add = await page
          .getByRole("button", { name: "备份帖子", exact: true })
          .boundingBox();
        expect(add.x + add.width).toBeLessThanOrEqual(rect.x);
      }
      const x = rect.x + rect.width / 2;
      await page.mouse.move(x, rect.y + 2);
      await page.mouse.down();
      await page.mouse.move(x, rect.y + rect.height * 0.48, { steps: 6 });
      await expect(rail).toHaveAttribute("aria-valuetext", "M");
      await expect(
        main.getByRole("heading", { name: "M", exact: true }),
      ).toBeInViewport();
      await page.mouse.up();
      await rail.press("ArrowDown");
      await expect(
        main.getByRole("heading", { name: "N", exact: true }),
      ).toBeInViewport();
      await rail.press("Home");
      await expect(
        main.getByRole("heading", { name: "A", exact: true }),
      ).toBeInViewport();
      if (width === 360) {
        await page.setViewportSize({ width, height: 420 });
        await expect
          .poll(() =>
            rail.evaluate((el) => {
              const rects = [...el.querySelectorAll("span")]
                .filter((span) => span.firstChild?.nodeType === Node.TEXT_NODE)
                .map((span) => span.getBoundingClientRect());
              return (
                rects.length > 1 &&
                rects.every((r, i) => !i || r.top >= rects[i - 1].bottom)
              );
            }),
          )
          .toBe(true);
        await rail.press("End");
        await expect(
          main.getByRole("heading", { name: "Z", exact: true }),
        ).toBeInViewport();
        await page.setViewportSize({ width, height: 730 });
      }
      await main.getByRole("button", { name: /作者排序/ }).click();
      await page.getByRole("button", { name: "昵称 Z–A" }).click();
      await expect(main.getByRole("listitem").first()).toContainText("@a78");
      await main.getByRole("button", { name: /作者排序/ }).click();
      await page.getByRole("button", { name: "帖子最多" }).click();
      await expect(rail).toHaveCount(0);
      await expect(main.getByRole("listitem").first()).toContainText("@z103");
    },
  );
}

test("返回窗口后刷新已有作者状态，保留搜索和阅读进度，新作者等待手动显示", async ({
  page,
}) => {
  const data = alphabet();
  const { main } = await directory(page, data);
  const box = main.getByLabel("查找作者");
  await box.fill("作者");
  const row = main.getByRole("listitem").filter({ hasText: "@m12" });
  await row.evaluate((el) => el.scrollIntoView({ block: "center" }));
  const top = await page.evaluate(() => window.scrollY);
  expect(top).toBeGreaterThan(500);
  data[12].accountStatus = "protected";
  data.push({ id: "500", handle: "ybc", name: "新作者" });
  await page.evaluate(() => window.dispatchEvent(new Event("focus")));
  await expect(row).toContainText("私密");
  await expect(main.getByText("新作者", { exact: true })).toHaveCount(0);
  await expect(box).toHaveValue("作者");
  await expect.poll(() => page.evaluate(() => window.scrollY)).toBe(top);
  await main.getByRole("button", { name: "显示 1 位作者" }).click();
  const added = main.getByText("新作者", { exact: true });
  await expect(added).toBeInViewport();
  await expect.poll(async () => (await added.boundingBox()).y).toBeGreaterThan(165);
  await expect(box).toHaveValue("作者");
  data.push({ id: "501", handle: "qbc", name: "星河" });
  await page.evaluate(() => window.dispatchEvent(new Event("focus")));
  await main.getByRole("button", { name: "显示 1 位作者" }).click();
  await expect(box).toHaveValue("");
  await expect(main.getByText("星河", { exact: true })).toBeInViewport();
});
