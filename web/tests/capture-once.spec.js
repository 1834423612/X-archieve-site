import { test, expect } from "./reader-fixture";

for (const mode of ["public", "private"]) {
  const width = mode === "private" ? 360 : 1360;
  test(mode + " 单次更新资料和单项列表，保留同步设置", async ({ page }) => {
    await page.setViewportSize({ width, height: 760 });
    const author = {
      id: "41",
      handle: "alpha",
      name: "林间",
      protected: mode === "private",
    };
    const targets = [
      {
        handle: "alpha",
        state: "waiting",
        author,
        source: "fxembed",
        capturePolicy: { repost: false },
      },
    ];
    const requests = [];
    const reviewedAt = "2026-01-01T12:00:00Z";
    await page.route("**/api/**", async (r) => {
      const path = new URL(r.request().url()).pathname;
      const send = (json) => r.fulfill({ json });
      if (r.request().method() === "POST") {
        const data = r.request().postDataJSON();
        requests.push({ path, data });
        if (data.section === "profile") author.bio = "新资料已经同步";
        if (data.section === "articles")
          return r.fulfill({
            status: 429,
            json: { error: "来源暂时限流，请稍后再试。" },
          });
        return send({ section: data.section, saved: 0, authorId: "41" });
      }
      if (path.endsWith("/once"))
        return send(mode === "private" ? { mode, reviewedAt } : { mode });
      if (path === "/api/accounts/41") return send({ account: author });
      return send({
        targets,
        posts: [],
        account: author,
        accounts: [author],
        jobs: [],
      });
    });
    await page.goto("/authors/41");
    await page.getByRole("button", { name: "抓取设置 @alpha" }).click();
    const dialog = page.getByRole("dialog", { name: "抓取设置 @alpha" });
    await dialog.getByRole("switch", { name: "评论" }).click();
    await dialog.getByRole("button", { name: "单次抓取" }).click();
    const submit = dialog.getByRole("button", {
      name: mode === "private" ? "确认使用个人会话" : "抓取一次",
    });
    await expect(submit).toBeEnabled();
    await expect(dialog.getByRole("radio")).toHaveCount(6);
    await expect(dialog.getByRole("radio", { name: "账号资料" })).toBeChecked();
    await expect(dialog).toContainText("不更改");
    expect(await dialog.evaluate((d) => d.scrollWidth - d.clientWidth)).toBe(0);
    expect(requests).toHaveLength(0);
    await submit.click();
    await expect(dialog).toContainText("账号资料已更新");
    await expect(page.getByText("新资料已经同步")).toBeVisible();
    await dialog.getByRole("radio", { name: "转帖" }).check();
    await submit.click();
    await expect(dialog).toContainText("没有");
    await dialog.getByRole("radio", { name: "文章" }).check();
    await submit.click();
    await expect(dialog.getByRole("alert")).toContainText("来源暂时限流");
    await dialog.getByRole("button", { name: "同步设置" }).click();
    await expect(
      dialog.getByRole("switch", { name: "转帖" }),
    ).not.toBeChecked();
    await expect(
      dialog.getByRole("switch", { name: "评论" }),
    ).not.toBeChecked();
    expect(requests).toEqual(
      ["profile", "reposts", "articles"].map((section) => ({
        path:
          mode === "private"
            ? "/api/private-fx/once"
            : "/api/targets/alpha/once",
        data: {
          section,
          authorId: "41",
          confirm: true,
          ...(mode === "private" ? { handle: "alpha", reviewedAt } : {}),
        },
      })),
    );
  });
}
