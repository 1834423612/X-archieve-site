"use client";
import { createContext, useContext, useLayoutEffect, useState } from "react";
import { useSearchParams } from "next/navigation";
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
  const search = useSearchParams();
  const kind = props.section === "authors" && props.id && search.get("kind");
  useLayoutEffect(() => {
    // Profile tab changes are local, including traversal from a post detail.
    // Keep the server-validated owner and all other filters unchanged.
    const route = ["original", "reply", "repost", "article", "media"].includes(
      kind,
    )
      ? { ...props, filters: { ...props.filters, kind } }
      : props;
    publish(route);
    return () => publish((current) => (current === route ? null : current));
  }, [props, publish, kind]);
  return null;
}
