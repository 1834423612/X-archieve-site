export const titles = {
  "": "时间线",
  search: "搜索",
  authors: "归档作者",
  media: "媒体库",
  likes: "喜欢",
  bookmarks: "书签",
  manage: "管理归档",
  crawl: "抓取管理",
  exports: "离线包",
  posts: "帖子详情",
  users: "用户管理",
  "account-import": "X 绑定与导入",
};

export function timelineKind(value) {
  return ["original", "reply", "repost", "article", "media", "all"].includes(value)
    ? value : "original";
}

// Only fixed menu destinations have no dynamic server props. All details,
// query filters and deep links still use the validated page route.
export function menuSection(href) {
  if (href === "/?collection=all") return "";
  const section = href.slice(1);
  return href[0] === "/" && section && section !== "posts" && Object.hasOwn(titles, section)
    ? section : null;
}
