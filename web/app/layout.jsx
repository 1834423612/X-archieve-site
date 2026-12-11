import "./reader.css";
import { cookies } from "next/headers";

export const metadata = {
  title: { default: "我的归档", template: "%s · 我的归档" },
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
