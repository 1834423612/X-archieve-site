import assert from "node:assert/strict";
import { pathToFileURL } from "node:url";
import { chromium } from "@playwright/test";

const browser = await chromium.launch();
try {
  const context = await browser.newContext({ offline: true });
  const page = await context.newPage();
  const errors = [], network = [];
  page.on("pageerror", (error) => errors.push(error.message));
  page.on("request", (req) => {
    if (/^https?:/.test(req.url())) network.push(req.url());
  });
  await page.goto(pathToFileURL(process.argv[2]).href);
  await page.getByText("2 条记录").waitFor();
  const search = page.getByRole("searchbox");
  await search.fill("海岸");
  await page.getByText("1 条记录").waitFor();
  await page.getByText("阅读全文").click();
  await page.getByText("海岸长文和录像").waitFor();
  const video = page.locator("video");
  await video.evaluate(async (el) => {
    el.muted = true;
    if (el.readyState < 1) await new Promise((ok,fail) => {
      el.addEventListener("loadedmetadata", ok, {once:true});
      el.addEventListener("error", () => fail(Error(el.error?.message)), {once:true});
    });
    await el.play();
    await new Promise((resolve, reject) => {
      const timeout = setTimeout(() => reject(Error("seek timeout")), 8000);
      el.addEventListener("seeked", () => { clearTimeout(timeout); resolve(); }, {once:true});
      el.currentTime = 62;
    });
    if (el.videoWidth !== 32 || el.duration < 65 || el.currentTime < 61) throw Error("unexpected playback range");
    el.pause();
  }, null, {timeout: 12000});
  await page.getByRole("link", {name:"引用的帖子"}).click();
  await page.getByText("照片样本").waitFor();
  await page.locator("img").evaluate((el) => el.decode());
  assert.equal(await page.locator("img").evaluate((el) => el.naturalWidth), 4);
  assert.deepEqual(errors, []);
  assert.deepEqual(network, []);
  console.log("Offline reading copy opened from disk, decoded image and sought to 62s with zero HTTP requests.");
} finally {
  await browser.close();
}
