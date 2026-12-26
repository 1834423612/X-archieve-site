import "./reader.css";
import { cookies } from "next/headers";

export const metadata = {
  title: { default: "备份站", template: "%s · 备份站" },
  robots: { index: false, follow: false },
  description: "在本机检索与阅读已保存的帖子、文章和媒体。",
};

export default async function Layout({ children }) {
  const dark = (await cookies()).get("archive_theme")?.value === "dark";
  return (
    <html lang="zh-CN" data-theme={dark ? "dark" : "light"}>
      <body>{children}</body>
    </html>
  );
}
