import assert from "node:assert/strict";
import test from "node:test";
import { previewText, textParts } from "./post-text.mjs";

test("长帖摘要保留完整的组合字符", () => {
  const prefix = "a".repeat(279) + "👩🏽‍💻";
  assert.equal(previewText(prefix), prefix);
  assert.equal(previewText(prefix + "下一段"), prefix);
});

test("短行很多的帖子也能折叠，普通正文保持原样", () => {
  const lines = "一\n二\n三\n四\n五\n六\n七\n八";
  assert.equal(previewText(lines + "\n九"), lines);
  assert.equal(previewText("开头\n\n结尾"), "开头\n\n结尾");
});

test("话题和提及只链接到本地搜索，不拆分邮箱、链接或普通单词", () => {
  const source =
    "致 @lin，#旅行记录 #Photo_2 mail@home.com https://host/#h a#b";
  const parts = textParts(source);
  assert.equal(parts.map(({ value }) => value).join(""), source);
  assert.deepEqual(
    parts.filter((p) => p.href),
    [
      { value: "@lin", href: "/search?author=lin" },
      {
        value: "#旅行记录",
        href: "/search?q=%23%E6%97%85%E8%A1%8C%E8%AE%B0%E5%BD%95",
      },
      { value: "#Photo_2", href: "/search?q=%23Photo_2" },
    ],
  );
});
