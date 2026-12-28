import "./reader.css";
import { cookies } from "next/headers";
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
  return (
    <html
      lang="zh-CN"
      data-theme={dark ? "dark" : "light"}
      data-autoplay={autoplay ? "1" : "0"}
    >
      {/* Browser extensions can add attributes before hydration. Only the
          static body wrapper is exempt, descendants keep normal checks. */}
      <body suppressHydrationWarning><SessionGate>{children}</SessionGate></body>
    </html>
  );
}
