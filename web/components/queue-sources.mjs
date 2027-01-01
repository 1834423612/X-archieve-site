// Public keys are produced by the registry. Never use a deployment id, URL
// or arbitrary server value as a CSS class or as a fallback label.
const names = { official: "官方", mirror: "自建", pool: "小号池" };

export function isPeer(key) {
  return typeof key === "string" && /^node_[0-9a-f]{12}$/.test(key);
}

export function sourceName(key) {
  if (isPeer(key)) return "节点 " + key.slice(5, 11).toUpperCase();
  return Object.hasOwn(names, key) ? names[key] : "公开来源";
}

export function publicSeries(counts) {
  return [...Object.keys(names), ...Object.keys(counts ?? {}).filter(isPeer).sort()];
}

export function sourceEnabled(key, data) {
  if (isPeer(key)) return !!data.peerSources?.[key];
  if (key === "official") return data.officialEnabled !== false;
  if (key === "mirror") return !!data.dualSource;
  return key === "pool" && !!data.poolEnabled;
}

export function futureDeadline(value, now = Date.now()) {
  return Date.parse(value) > now ? value : null;
}

// Use only enabled readers for availability. History may still include retired nodes.
export function publicDeadlines(data, now = Date.now()) {
  if (!data) return {};
  const legacy = {
    official: data.providerCoolingUntil,
    mirror: data.mirrorCoolingUntil,
    pool: data.poolCoolingUntil,
  };
  return Object.fromEntries(
    publicSeries(data.peerSources)
      .filter((key) => sourceEnabled(key, data))
      .map((key) => [
        key,
        futureDeadline(isPeer(key) ? data.peerSources[key].until : legacy[key], now),
      ]),
  );
}

// Keep series independent of theme accents and of which sources are active.
const sourceColors = {
  official: "bg-[#0066ee] [[data-theme=dark]_&]:bg-[#479bff]",
  mirror: "bg-[#f59a00] [[data-theme=dark]_&]:bg-[#ffb522]",
  pool: "bg-[#00954d] [[data-theme=dark]_&]:bg-[#00d679]",
};
const extraColors = [
  "bg-[#8533cd] [[data-theme=dark]_&]:bg-[#b480fa]",
  "bg-[#008697] [[data-theme=dark]_&]:bg-[#40e3e0]",
  "bg-[#b04407] [[data-theme=dark]_&]:bg-[#ff8c4a]",
  "bg-[#b817a5] [[data-theme=dark]_&]:bg-[#fa85ed]",
  "bg-[#637500] [[data-theme=dark]_&]:bg-[#accf24]",
  "bg-[#445568] [[data-theme=dark]_&]:bg-[#b4c0c9]",
];

export function seriesColors(keys) {
  const colors = { ...sourceColors };
  const used = new Set();
  for (const key of keys.filter(isPeer)) {
    if (used.size === extraColors.length) used.clear();
    let index = parseInt(key.slice(5), 16) % extraColors.length;
    while (used.has(index)) index = (index + 1) % extraColors.length;
    used.add(index);
    colors[key] = extraColors[index];
  }
  return colors;
}
