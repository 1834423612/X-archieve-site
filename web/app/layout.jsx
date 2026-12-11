import "./reader.css";

export const metadata = {
  title: { default: "叠存 · 私人归档", template: "%s · 叠存" },
  description: "在本机检索与阅读已保存的帖子、文章和媒体。",
};

export default function Layout({ children }) {
  return (
    <html lang="zh-CN">
      <body>{children}</body>
    </html>
  );
}
