import { cookies } from "next/headers";
import { notFound, redirect } from "next/navigation";
import Reader from "../../components/Reader";

const titles = {
  "": "时间线",
  search: "搜索",
  authors: "归档作者",
  media: "媒体库",
  likes: "喜欢",
  bookmarks: "书签",
  manage: "管理归档",
  posts: "帖子详情",
};

export async function generateMetadata({ params }) {
  const [section = "", id] = (await params).location || [];
  return {
    title:
      section === "authors" && id
        ? "作者主页"
        : titles[section] || "页面不存在",
  };
}

export default async function Page({ params, searchParams }) {
  const segments = (await params).location || [];
  const [section = "", id] = segments;
  if (
    !Object.hasOwn(titles, section) ||
    segments.length > 2 ||
    (id && !["authors", "posts"].includes(section)) ||
    (section === "posts" && !id)
  )
    notFound();
  const raw = await searchParams;
  const filters = Object.fromEntries(
    Object.entries(raw).filter(
      ([key, value]) =>
        ["q", "kind", "since", "until", "author", "sort"].includes(key) &&
        typeof value === "string",
    ),
  );
  if (section === "" && !Object.keys(raw).length) {
    const prefs = await cookies();
    const collection = prefs.get("archive_collection")?.value;
    if (["likes", "bookmarks", "media"].includes(collection))
      redirect("/" + collection);
    const remembered = prefs.get("archive_timeline_kind")?.value;
    if (["original", "reply", "repost", "article"].includes(remembered))
      filters.kind = remembered;
  }
  if (filters.kind === "all") delete filters.kind;
  return (
    <Reader
      key={segments.join("/")}
      section={section}
      id={id}
      filters={filters}
    />
  );
}
