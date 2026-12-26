import "./reader.css";
import { cookies } from "next/headers";

export const metadata = {
  title: { default: "备份站", template: "%s · 备份站" },
  robots: { index: false, follow: false },
  description: "在本机检索与阅读已保存的帖子、文章和媒体。",
};

export default async function Layout({ children }) {
  const preferences = await cookies();
  const dark = preferences.get("archive_theme")?.value === "dark";
  const autoplay = preferences.get("archive_autoplay")?.value === "1";
  return (
    <html
      lang="zh-CN"
      data-theme={dark ? "dark" : "light"}
      data-autoplay={autoplay ? "1" : "0"}
    >
      <body>{children}</body>
    </html>
  );
}
