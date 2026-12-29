import { cookies } from "next/headers";
import { notFound, redirect } from "next/navigation";
import { ReaderRoute } from "../../components/ReaderFrame";

const titles = {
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

export async function generateMetadata({ params }) {
  const [section = "", id] = (await params).location || [];
  return {
    title:
      section === "authors" && id
        ? "作者主页"
        : section === "users" && id
          ? "用户详情"
          : titles[section] || "页面不存在",
  };
}

export default async function Page({ params, searchParams }) {
  const segments = (await params).location || [];
  const [section = "", id] = segments;
  if (
    !Object.hasOwn(titles, section) ||
    segments.length > 2 ||
    (id && !["authors", "posts", "users"].includes(section)) ||
    (section === "users" && id && !/^[1-9][0-9]{0,18}$/.test(id)) ||
    (section === "posts" && !id)
  )
    notFound();
  const raw = await searchParams;
  const filters = Object.fromEntries(
    Object.entries(raw).filter(
      ([key, value]) =>
        ["q", "kind", "since", "until", "author", "sort", "following"].includes(
          key,
        ) && typeof value === "string",
    ),
  );
  if (section === "" && !filters.kind) {
    const prefs = await cookies();
    const collection = prefs.get("archive_collection")?.value;
    if (
      !Object.keys(raw).length &&
      ["likes", "bookmarks", "media"].includes(collection)
    )
      redirect("/" + collection);
    const remembered = prefs.get("archive_timeline_kind")?.value;
    filters.kind = [
      "original",
      "reply",
      "repost",
      "article",
      "media",
      "all",
    ].includes(remembered)
      ? remembered
      : "original";
  }
  if (section === "authors" && (raw.remote === "unavailable" ||
      (!id && ["protected", "suspected", "public", "unknown"].includes(raw.remote))))
    filters.remote = raw.remote;
  if (section === "posts" && raw.eventId !== undefined) {
    if (typeof raw.eventId !== "string" || !/^[1-9]\d{0,18}$/.test(raw.eventId))
      notFound();
    filters.eventId = raw.eventId;
  }
  if (section === "authors" && id && !filters.kind && !filters.remote)
    filters.kind = "original";
  if (filters.kind === "all") delete filters.kind;
  return (
    <ReaderRoute
      key={segments.join("/")}
      section={section}
      id={id}
      filters={filters}
    />
  );
}
