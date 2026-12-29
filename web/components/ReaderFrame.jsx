"use client";
import { createContext, useContext, useLayoutEffect, useState } from "react";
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
  useLayoutEffect(() => {
    publish(props);
    return () => publish((current) => (current === props ? null : current));
  }, [props, publish]);
  return null;
}
