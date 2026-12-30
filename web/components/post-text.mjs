const graphemes = new Intl.Segmenter("zh", { granularity: "grapheme" });

export function previewText(text) {
  if (text.length <= 280 && !text.includes("\n")) return text;
  let lines = 1;
  let count = 0;
  for (const { segment, index } of graphemes.segment(text)) {
    if (++count > 280 || (segment.includes("\n") && ++lines > 8))
      return text.slice(0, index);
  }
  return text;
}

// Only the thread renderer knows the parent. Keep the stored text and
// the post object used for navigation, sharing and quotes untouched.
export function threadReplyText(text, handle) {
  if (!handle || !text) return text;
  const prefix = /^\s*@(\w{1,15})(?![\w./@])[,，:：]?\s*/u.exec(text);
  return prefix && prefix[1].toLowerCase() === handle.toLowerCase()
    ? text.slice(prefix[0].length)
    : text;
}

// Keep URLs and email addresses inert. These links never leave the archive.
const token =
  /https?:\/\/\S+|(?<![\p{L}\p{N}_./@#])(?:@[a-zA-Z0-9_]{1,15}(?![a-zA-Z0-9_])|#[\p{L}\p{N}\p{M}_]+)/gu;

export function textParts(text) {
  let start = 0;
  const parts = [];
  for (const { 0: value, index } of text.matchAll(token)) {
    if (value.startsWith("http")) continue;
    if (index > start) parts.push({ value: text.slice(start, index) });
    const query = value.startsWith("@")
      ? "author=" + value.slice(1)
      : "q=" + encodeURIComponent(value);
    parts.push({ value, href: "/search?" + query });
    start = index + value.length;
  }
  if (start < text.length) parts.push({ value: text.slice(start) });
  return parts;
}
