// Text is always rendered by React. Only URLs parsed here can become external hrefs.
function httpUrl(value) {
  if (
    typeof value !== "string" ||
    !/^https?:\/\/[^/]/i.test(value) ||
    /[\s\p{Cc}\p{Cf}<>"'\\]/u.test(value)
  )
    return;
  try {
    const url = new URL(value);
    if (url.username || url.password) return;
    return url;
  } catch {
    return;
  }
}

export function safeSite(site) {
  const url = httpUrl(site?.url);
  if (!url) return;
  // Never display a different host supplied as the prettified link.
  const display = site.display_url;
  const shown = typeof display === "string" && httpUrl("https://" + display);
  const label =
    shown && shown.host.replace(/^www\./, "") === url.host.replace(/^www\./, "")
      ? display
      : url.host;
  return { href: url.href, label };
}

// Match URLs before interpreting an @ or # within a URL. Delimiters exclude
// email addresses, while Chinese text may immediately precede a mention.
const token =
  /(?<![\w@./+-])(?:https?:\/\/|(?<!:)(?:[a-z0-9][a-z0-9-]{0,62}\.)+[a-z]{2,63}(?![\w-]))[^\s<>"'，。！？、；：（）【】「」“”‘’]*|(?<![\w@])[@＠][a-z0-9_]{1,15}(?!\w)|(?<![\w#&])[#＃][\p{L}\p{N}\p{M}_]+|(?<![\w$])\$[a-z]{1,10}(?!\w)/giu;

function trimUrl(text) {
  let end = text.replace(/[.,!?;:\]…]+$/u, "");
  const opens = end.split("(").length;
  let extra = end.split(")").length - opens;
  while (extra-- > 0 && end.endsWith(")")) end = end.slice(0, -1);
  return end;
}

function link(label, facet) {
  if (/^[@＠]/.test(label)) {
    const user = label.slice(1);
    const id = facet?.type === "mention" && facet.id;
    return {
      label,
      mention:
        typeof id === "string" &&
        /^[1-9]\d{0,19}$/.test(id) &&
        (!facet.original || facet.original === user)
          ? id
          : user,
    };
  }
  if (/^[#＃]/.test(label))
    return /\p{L}/u.test(label) ? { label, topic: "#" + label.slice(1) } : null;
  if (label.startsWith("$"))
    return facet?.type === "symbol" ? { label, topic: label } : null;
  const url = httpUrl(/^https?:/i.test(label) ? label : "https://" + label);
  if (!url) return;
  if (
    url.hostname === "t.co" &&
    facet?.type === "url" &&
    (!facet.original || facet.original === label)
  ) {
    const expanded = safeSite({
      url: facet.replacement,
      display_url: facet.display,
    });
    if (expanded) return expanded;
  }
  return { label, href: url.href };
}

export function bioParts(author) {
  const text = typeof author?.bio === "string" ? author.bio : "";
  const raw = author?.profile?.raw_description;
  // The API may have already expanded t.co URLs in the displayed biography.
  // Apply indexed metadata only to its original text, never to a newer bio.
  const facets = new Map();
  const expanded = new Map();
  if (Array.isArray(raw?.facets)) {
    for (const facet of raw.facets) {
      if (!Array.isArray(facet?.indices)) continue;
      if (text === raw.text) facets.set(facet.indices[0], facet);
      if (facet.type === "url" && facet.replacement)
        expanded.set(facet.replacement, facet.display);
    }
  }
  const parts = [];
  let offset = 0;
  for (const match of text.matchAll(token)) {
    const label = trimUrl(match[0]);
    const end = match.index + label.length;
    const facet = facets.get(match.index);
    const part = link(label, facet?.indices[1] === end ? facet : null);
    if (!part) continue;
    if (part.href && expanded.has(label))
      part.label =
        safeSite({ url: label, display_url: expanded.get(label) })?.label ||
        label;
    if (offset < match.index) parts.push(text.slice(offset, match.index));
    parts.push(part);
    offset = end;
  }
  if (offset < text.length) parts.push(text.slice(offset));
  return parts;
}
