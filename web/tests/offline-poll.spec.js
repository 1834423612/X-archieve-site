import { expect, test } from "@playwright/test";
import { execFileSync } from "node:child_process";
import { copyFile, mkdir, writeFile } from "node:fs/promises";
import { pathToFileURL } from "node:url";

test.use({ hasTouch: true, viewport: { width: 390, height: 844 } });

test("离线投票在本地查看配图，上下滑动跳过未存档选项", async ({ page }, info) => {
  const photo = (key) => "objects/" + key.repeat(64) + ".png";
  const choices = [
    { label: "春天", image: photo("a") },
    { label: "夏天", image: "https://example.invalid/unsafe" },
    { label: "秋天", image: photo("b") },
  ];
  const row = { id: "11", author: { name: "读者" }, text: "四季", poll: { choices }, media: [] };
  const png = Buffer.from(
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mNk+A8AAQUBAScY42YAAAAASUVORK5CYII=",
    "base64",
  );
  await mkdir(info.outputPath("objects"));
  for (const path of ["index.html", "reader.js"])
    await copyFile("offline/" + path, info.outputPath(path));
  for (const key of ["a", "b"]) await writeFile(info.outputPath(photo(key)), png);
  await writeFile(info.outputPath("reader.css"), execFileSync(process.execPath, ["scripts/reader-css.mjs"]));
  await writeFile(info.outputPath("data.js"), "window.archiveEvents=" + JSON.stringify([row]));
  const requests = [];
  page.on("request", (req) => {
    if (!req.url().startsWith("file:")) requests.push(req.url());
  });
  await page.context().setOffline(true);
  await page.goto(pathToFileURL(info.outputPath("index.html")).href);
  const thumbs = page.getByRole("button", { name: /查看投票配图/ });
  await expect(thumbs).toHaveCount(2);
  await thumbs.last().tap();
  const dialog = page.getByRole("dialog", { name: "媒体查看器" });
  await expect(dialog.getByRole("img")).toHaveAttribute("src", photo("b"));
  const cdp = await page.context().newCDPSession(page);
  for (const [i, y] of [280, 430, 600].entries())
    await cdp.send("Input.dispatchTouchEvent", {
      type: i ? "touchMove" : "touchStart", touchPoints: [{ x: 195, y }],
    });
  await cdp.send("Input.dispatchTouchEvent", { type: "touchEnd", touchPoints: [] });
  await expect(dialog.getByRole("img")).toHaveAttribute("src", photo("a"));
  await dialog.getByRole("img").evaluate((img) => img.decode());
  await page.keyboard.press("ArrowDown");
  await expect(dialog).toContainText("2 / 2");
  await page.keyboard.press("Escape");
  await expect(dialog).toHaveCount(0);
  expect(requests).toEqual([]);
});
