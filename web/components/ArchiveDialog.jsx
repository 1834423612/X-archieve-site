"use client";

import Link from "next/link";
import { useRef, useState } from "react";
import { button, dialogStyle, iconButton } from "./styles";
import { ErrorBox, Loading } from "./Shared";
import Icon from "./Icon";
import { useSession } from "./SessionGate";

export function ArchiveDialog({ name, close, children }) {
  const ref = useRef(null);
  return (
    <dialog
      ref={(el) => {
        ref.current = el;
        if (el && !el.open) el.showModal();
      }}
      aria-label={name}
      onCancel={close}
      onClose={close}
      onClick={(e) => {
        if (e.target === ref.current) {
          const box = ref.current.getBoundingClientRect();
          if (
            e.clientX < box.left ||
            e.clientX > box.right ||
            e.clientY < box.top ||
            e.clientY > box.bottom
          )
            ref.current.close();
        }
      }}
      className={
        name === "备份帖子"
          ? dialogStyle + " sm:!w-[600px] sm:!mt-[10dvh]"
          : dialogStyle
      }
    >
      <div className="mb-4 flex items-center gap-2">
        <button
          className={iconButton}
          aria-label={"关闭" + name}
          onClick={() => ref.current.close()}
        >
          <Icon icon="lucide:x" />
        </button>
        <h2 className="text-xl font-extrabold">{name}</h2>
      </div>
      {children}
    </dialog>
  );
}

export function Settings({ close }) {
  const { user, admin, capture, logout } = useSession();
  const [signingOut, setSigningOut] = useState(false);
  const [logoutError, setLogoutError] = useState(false);
  const [autoplay, setAutoplay] = useState(
    () => document.documentElement.dataset.autoplay !== "0",
  );
  const [theme, setTheme] = useState(
    () => document.documentElement.dataset.theme || "light",
  );
  function change(value) {
    setTheme(value);
    document.documentElement.dataset.theme = value;
    document.cookie =
      "archive_theme=" + value + "; Path=/; Max-Age=31536000; SameSite=Strict";
  }
  return (
    <ArchiveDialog name="设置" close={close}>
      <div className="mb-4 flex items-center justify-between gap-3 border-b border-line pb-4">
        <div className="min-w-0">
          <b className="block truncate">{user.username}</b>
          <p className="text-sm text-secondary">{admin ? "管理员" : "个人归档"}</p>
        </div>
        <button type="button" className={button + " shrink-0"} disabled={signingOut}
          onClick={async () => {
            setSigningOut(true);
            try {
              await logout();
            } catch {
              setSigningOut(false);
              setLogoutError(true);
            }
          }}
        >退出登录</button>
      </div>
      {logoutError && <ErrorBox text="退出尚未确认，请检查连接后重试。" />}
      <fieldset>
        <legend className="font-bold">外观</legend>
        <div className="my-3 flex gap-2">
          {[
            ["light", "经典浅色", "lucide:sun"],
            ["dark", "经典深色", "lucide:moon"],
          ].map(([v, label, icon]) => (
            <button
              key={v}
              onClick={() => change(v)}
              aria-pressed={theme === v}
              className={
                button + " aria-pressed:border-accent aria-pressed:bg-accent/10"
              }
            >
              <Icon icon={icon} size={16} />
              {label}
            </button>
          ))}
        </div>
      </fieldset>
      <label className="flex min-h-12 cursor-pointer items-center justify-between gap-3">
        <span>
          <b>静音自动播放视频</b>
          <span className="block text-sm text-secondary">
            默认静音循环播放画面中最完整的一段视频。系统开启「减少动态效果」时需手动播放。
          </span>
        </span>
        <input
          type="checkbox"
          role="switch"
          aria-label="静音自动播放视频"
          checked={autoplay}
          className="relative h-5 w-9 shrink-0 cursor-pointer appearance-none rounded-full bg-secondary transition-colors after:absolute after:top-0.5 after:left-0.5 after:size-4 after:rounded-full after:bg-white after:transition-transform checked:bg-accent checked:after:translate-x-4"
          onChange={(e) => {
            const enabled = e.target.checked;
            const value = enabled ? "1" : "0";
            setAutoplay(enabled);
            document.documentElement.dataset.autoplay = value;
            document.cookie =
              "archive_autoplay=" +
              value +
              "; Path=/; Max-Age=31536000; SameSite=Strict";
          }}
        />
      </label>
      <nav
        aria-label="归档工具"
        className="mt-4 divide-y divide-line border-y border-line"
      >
        {[
          ["/authors", "归档作者", "lucide:users"],
          ["/crawl", admin ? "抓取管理" : "我的抓取", "lucide:cloud-download"],
          ["/account-import", "X 绑定与导入", "lucide:folder-input"],
          ...(admin ? [
            ["/users", "用户权限", "lucide:users-round"],
            ["/manage", "管理归档", "lucide:database"],
          ] : []),
          ["/", "返回首页", "lucide:archive"],
        ].map(([url, label, icon]) => (
          <Link
            key={url}
            className="flex min-h-12 items-center gap-3 px-2 hover:bg-surface"
            onClick={close}
            href={url}
          >
            <Icon icon={icon} size={18} />
            {label}
            <Icon className="ml-auto" icon="lucide:chevron-right" size={15} />
          </Link>
        ))}
      </nav>
      <p className="mt-5 text-sm">{capture && "按 N 快捷备份，"}按 / 搜索，按 ? 打开设置。</p>
      <p className="mt-2 text-sm text-secondary">
        备份站独立运行。此处的喜欢、书签和关注仅影响本地归档。
      </p>
      <p className="mt-5 text-[13px] text-secondary">
        部分组件改编自 TweetNook v1.6.0。{" "}
        <a
          className="text-link hover:underline"
          href="/licenses/TweetNook-2.0.txt"
        >
          Apache 2.0 许可证
        </a>
      </p>
    </ArchiveDialog>
  );
}

export function Summary({ status, retry, close }) {
  return (
    <ArchiveDialog name="归档统计" close={close}>
      {status.error ? (
        <ErrorBox text={status.error} retry={retry} />
      ) : !status.data ? (
        <Loading />
      ) : (
        <dl className="divide-y divide-line">
          {[
            ["归档帖子", status.data.posts],
            ["归档作者", status.data.accounts],
            [
              "已校验媒体",
              status.data.verifiedMedia + " / " + status.data.discoveredMedia,
            ],
          ].map(([label, value]) => (
            <div key={label} className="flex justify-between gap-3 py-3">
              <dt className="text-secondary">{label}</dt>
              <dd className="font-bold tabular-nums">{value}</dd>
            </div>
          ))}
        </dl>
      )}
    </ArchiveDialog>
  );
}
