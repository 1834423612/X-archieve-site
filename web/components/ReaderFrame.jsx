"use client";
import { createContext, useContext, useLayoutEffect, useState } from "react";
import { usePathname, useSearchParams } from "next/navigation";
import Reader from "./Reader";
import { menuSection, timelineKind, titles } from "./reader-routes";

const Route = createContext(null);
const profileKinds = ["original", "reply", "repost", "article", "media"];

// Keep the application chrome mounted in the layout. The page supplies the
// validated route only after Next commits its history entry.
export default function ReaderFrame({ children }) {
  const [route, publish] = useState(null);
  return (
    <Route.Provider value={publish}>
      {children}
      {route && <Reader {...route} />}
    </Route.Provider>
  );
}

export function ReaderRoute(props) {
  const publish = useContext(Route);
  const pathname = usePathname();
  const search = useSearchParams();
  const eventId = search.get("eventId");
  const query = search.toString();
  const kind = props.section === "authors" && props.id && search.get("kind");
  useLayoutEffect(() => {
    // A card can open another activity without refetching the Next page.
    // Direct links and reloads continue to use the server-validated props.
    const post = history.state?.archivePost && /^\/posts\/([1-9]\d{0,31})$/.exec(pathname);
    if (post && (!eventId || /^[1-9]\d{0,18}$/.test(eventId))) {
      const route = { section: "posts", id: post[1], filters: eventId ? { eventId } : {} };
      return showLocal(route, titles.posts);
    }
    const profile = history.state?.archiveProfile &&
      /^\/authors\/([1-9]\d{0,31})$/.exec(pathname);
    if (profile) {
      const selected = search.get("kind");
      const kind = profileKinds.includes(selected) ? selected : "original";
      return showLocal({ section: "authors", id: profile[1], filters: { kind } }, "作者主页");
    }
    if (history.state?.archiveSection) {
      const section = menuSection(location.pathname + location.search);
      if (section !== null && pathname === location.pathname) {
        const filters = {};
        if (!section) {
          const kind = timelineKind(document.cookie.match(/(?:^|;\s*)archive_timeline_kind=([^;]*)/)?.[1]);
          if (kind !== "all") filters.kind = kind;
        }
        return showLocal({ section, filters }, titles[section]);
      }
    }
    function showLocal(route, label) {
      const title = document.title;
      const nextTitle = label + " · 备份站";
      document.title = nextTitle;
      publish(route);
      return () => {
        if (document.title === nextTitle) document.title = title;
        publish((current) => (current === route ? null : current));
      };
    }
    // Profile tab changes are local, including traversal from a post detail.
    // Keep the server-validated owner and all other filters unchanged.
    const route = profileKinds.includes(kind)
      ? { ...props, filters: { ...props.filters, kind } }
      : props;
    publish(route);
    return () => publish((current) => (current === route ? null : current));
  }, [props, publish, kind, pathname, eventId, query]);
  return null;
}
