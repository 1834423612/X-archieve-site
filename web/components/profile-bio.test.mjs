import { test } from "node:test";
import assert from "node:assert/strict";
import { bioParts, safeSite } from "./profile-bio.mjs";

const links = (author) =>
  bioParts(author).filter((part) => typeof part !== "string");

test("biography parser preserves punctuation, email and text around Chinese or ASCII links", () => {
  const bio =
    "邮箱 a@example.org，联系@Field_1（#城市摄影）\nhttps://example.org/a_(b)?q=1#here。www.example.com！";
  const parts = bioParts({ bio });
  assert.equal(parts.map((part) => part.label || part).join(""), bio);
  assert.deepEqual(links({ bio }), [
    { label: "@Field_1", mention: "Field_1" },
    { label: "#城市摄影", topic: "#城市摄影" },
    {
      label: "https://example.org/a_(b)?q=1#here",
      href: "https://example.org/a_(b)?q=1#here",
    },
    { label: "www.example.com", href: "https://www.example.com/" },
  ]);
});

test("URL expansions and author IDs must refer to this exact biography in UTF-16", () => {
  const bio = "🌄 https://t.co/abc @hill";
  const facets = [
    {
      type: "url",
      indices: [3, 19],
      original: "https://t.co/abc",
      replacement: "https://example.org/path",
      display: "example.org/path",
    },
    { type: "mention", indices: [20, 25], id: "94" },
  ];
  const raw = { text: bio, facets };
  const author = { bio, profile: { raw_description: raw } };
  assert.deepEqual(links(author), [
    { label: "example.org/path", href: "https://example.org/path" },
    { label: "@hill", mention: "94" },
  ]);
  raw.text += " (old)";
  assert.deepEqual(links(author), [
    { label: "https://t.co/abc", href: "https://t.co/abc" },
    { label: "@hill", mention: "hill" },
  ]);
});

test("invalid schemes, userinfo, control characters and misleading expansions never become trusted links", () => {
  for (const url of [
    "javascript:alert(1)",
    "data:text/html,<svg>",
    "//unsafe.org",
    "https://u:p@example.org",
    "https://evil.org\\@example.org",
    "https://exam\u0000ple.org",
    "https://exam\u202eple.org",
    'https://a.org/"onclick=alert(1)',
    "https://",
    {},
    null,
  ])
    assert.equal(safeSite({ url }), undefined);
  assert.equal(
    safeSite({ url: "https://different.org", display_url: "trusted.org" })
      .label,
    "different.org",
  );
  const bio = "https://t.co/abc";
  const raw = {
    text: bio,
    facets: [
      {
        type: "url",
        indices: [0, 16],
        replacement: "javascript:alert(1)",
        display: "trusted.org",
      },
    ],
  };
  assert.deepEqual(links({ bio, profile: { raw_description: raw } }), [
    { label: bio, href: bio },
  ]);
  assert.deepEqual(
    links({
      bio: "<svg onload=alert(1)> abc@ex.org https://user@evil.org #123 &#60;",
    }),
    [],
  );
});

test("expanded URL display is kept and a colon can introduce an explicit URL", () => {
  const bio =
    "Site:https://example.org/articles/2026, 备用 example.org。频道#分享";
  const raw = {
    text: "Site:https://t.co/abc, 备用 example.org。频道#分享",
    facets: [
      {
        type: "url",
        indices: [5, 21],
        original: "https://t.co/abc",
        replacement: "https://example.org/articles/2026",
        display: "example.org/articles…",
      },
    ],
  };
  assert.deepEqual(links({ bio, profile: { raw_description: raw } }), [
    {
      label: "example.org/articles…",
      href: "https://example.org/articles/2026",
    },
    { label: "example.org", href: "https://example.org/" },
    { label: "#分享", topic: "#分享" },
  ]);
});

test("invalid author IDs do not change internal routing; trusted symbols can open search", () => {
  const bio = "@hill $ABC";
  const raw = {
    text: bio,
    facets: [
      { type: "mention", indices: [0, 5], original: "hill", id: "../../admin" },
      { type: "symbol", indices: [6, 10], original: "ABC" },
    ],
  };
  assert.deepEqual(links({ bio, profile: { raw_description: raw } }), [
    { label: "@hill", mention: "hill" },
    { label: "$ABC", topic: "$ABC" },
  ]);
});
