import "./reader.css";
import { cookies } from "next/headers";
import ReaderFrame from "../components/ReaderFrame";
import SessionGate from "../components/SessionGate";

export const metadata = {
  title: { default: "备份站", template: "%s · 备份站" },
  robots: { index: false, follow: false },
  description: "在本机检索与阅读已保存的帖子、文章和媒体。",
};

export default async function Layout({ children }) {
  const preferences = await cookies();
  const dark = preferences.get("archive_theme")?.value === "dark";
  const autoplay = preferences.get("archive_autoplay")?.value !== "0";
  const accent = preferences.get("archive_accent")?.value;
  const size = preferences.get("archive_size")?.value;
  return (
    <html
      lang="zh-CN"
      data-theme={dark ? "dark" : "light"}
      data-autoplay={autoplay ? "1" : "0"}
      data-accent={["gold", "pink", "purple", "orange", "green"].includes(accent) ? accent : "blue"}
      data-size={["1","2","4","5"].includes(size) ? size : "3"}
    >
      {/* Browser extensions can add attributes before hydration. Only the
          static body wrapper is exempt, descendants keep normal checks. */}
      <body suppressHydrationWarning><SessionGate><ReaderFrame>{children}</ReaderFrame></SessionGate></body>
    </html>
  );
}
