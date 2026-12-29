"use client";
import { createContext, useContext, useLayoutEffect, useState } from "react";
import { usePathname, useSearchParams } from "next/navigation";
import Reader from "./Reader";

const Route = createContext(null);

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
  const kind = props.section === "authors" && props.id && search.get("kind");
  useLayoutEffect(() => {
    // A card can open another activity without refetching the Next page.
    // Direct links and reloads continue to use the server-validated props.
    const post = history.state?.archivePost && /^\/posts\/([1-9]\d{0,31})$/.exec(pathname);
    if (post && (!eventId || /^[1-9]\d{0,18}$/.test(eventId))) {
      const route = { section: "posts", id: post[1], filters: eventId ? { eventId } : {} };
      const title = document.title;
      document.title = "帖子详情 · 备份站";
      publish(route);
      return () => {
        if (document.title === "帖子详情 · 备份站") document.title = title;
        publish((current) => (current === route ? null : current));
      };
    }
    // Profile tab changes are local, including traversal from a post detail.
    // Keep the server-validated owner and all other filters unchanged.
    const route = ["original", "reply", "repost", "article", "media"].includes(
      kind,
    )
      ? { ...props, filters: { ...props.filters, kind } }
      : props;
    publish(route);
    return () => publish((current) => (current === route ? null : current));
  }, [props, publish, kind, pathname, eventId]);
  return null;
}
