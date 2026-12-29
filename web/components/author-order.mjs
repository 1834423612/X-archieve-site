const collator = new Intl.Collator("zh-CN-u-co-pinyin", {
  numeric: true,
  sensitivity: "base",
});
const { compare } = collator;
const initials = "ABCDEFGHJKLMNOPQRSTWXYZ";
// ICU exposes pinyin index boundaries as U+FDD0 followed by a letter.
// Engines without these contractions can use the corresponding Han anchors.
const indexed = compare("\ufdd0L", "李") < 0 && compare("李", "\ufdd0M") < 0;
const bounds = indexed
  ? Array.from(initials, (letter) => "\ufdd0" + letter)
  : Array.from("阿八擦搭蛾发旮哈击喀垃妈拿哦趴七然撒他挖昔压匝");

function initial(name) {
  const first = Array.from(name)[0];
  if (!first) return "#";
  const base = first.normalize("NFD")[0].toUpperCase();
  if (/^[A-Z]$/.test(base)) return base;
  if (!/\p{Script=Han}/u.test(first)) return "#";
  let lo = 0;
  let hi = bounds.length;
  while (lo < hi) {
    const mid = (lo + hi) >>> 1;
    if (compare(first, bounds[mid]) < 0) hi = mid;
    else lo = mid + 1;
  }
  return initials[Math.max(0, lo - 1)];
}

export function authorOrder(accounts, order, aliases) {
  const direction = order === "za" ? -1 : 1;
  const groups = new Map();
  const names = new Map();
  for (const a of accounts) {
    const raw = aliases[a.id]?.trim() || a.name?.trim() || a.handle || "";
    const name = raw.normalize("NFKC").replace(/^[^\p{L}\p{N}]+/u, "");
    names.set(a, name);
    const letter = order === "posts" ? "" : initial(name);
    if (!groups.has(letter)) groups.set(letter, []);
    groups.get(letter).push(a);
  }
  const letters = [...groups.keys()].sort((a, b) =>
    a === "#" ? 1 : b === "#" ? -1 : direction * compare(a, b),
  );
  for (const authors of groups.values())
    authors.sort(
      (a, b) =>
        (order === "posts" && (b.count || 0) - (a.count || 0)) ||
        direction * (compare(names.get(a), names.get(b)) ||
          compare(a.handle || "", b.handle || "")),
    );
  return { letters, groups };
}
