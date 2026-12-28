"use client";

import { useEffect, useState } from "react";
import { localMedia, mutate, useResource } from "./client";
import { useSession } from "./SessionGate";
import { field } from "./styles";

const colors = ["#385675", "#825239", "#17675b", "#654788", "#8e3d62"];

export function AccountAvatar({ account, small }) {
  const src = localMedia(account.xProfile?.avatar);
  const [broken, setBroken] = useState(null);
  return (
    <span
      className={
        "grid shrink-0 place-items-center overflow-hidden rounded-full font-bold uppercase text-white " +
        (small ? "size-7 text-sm" : "size-10 text-lg")
      }
      style={{ background: colors[account.id % colors.length] }}
      aria-hidden
    >
      {src && src !== broken ? (
        <img
          key={src}
          src={src}
          alt=""
          className="size-full object-cover"
          onError={() => setBroken(src)}
        />
      ) : (
        account.username[0]
      )}
    </span>
  );
}

export function AccountName({ account }) {
  const name = account.xProfile?.name?.trim();
  return (
    <span
      className="inline-flex max-w-full items-baseline align-top"
      title={name ? account.username + "（" + name + "）" : account.username}
    >
      <span className="min-w-0 truncate">{account.username}</span>
      {name && (
        <span className="inline-flex max-w-[60%] min-w-0 text-[14px] font-normal">
          （<bdi className="truncate">{name}</bdi>）
        </span>
      )}
    </span>
  );
}

export function ProfilePreferences() {
  const { user, setXProfile } = useSession();
  const [revision, reload] = useState(0);
  const { data, error } = useResource("/auth/profile", revision);
  const [profile, setProfile] = useState(null);
  const [busy, setBusy] = useState(false);
  const [message, setMessage] = useState("");
  useEffect(() => {
    if (Array.isArray(data?.profiles)) {
      setProfile(data);
      setXProfile(data.xProfile);
    }
  }, [data, setXProfile]);

  async function save(fields) {
    setBusy(true);
    setMessage("");
    try {
      const result = await mutate("/auth/profile", "PATCH", fields);
      setProfile(result);
      setXProfile(result.xProfile);
    } catch (e) {
      setMessage(
        e instanceof TypeError ? "未能保存，请检查网络后重试。" : e.message,
      );
    } finally {
      setBusy(false);
    }
  }

  if (error && user.xProfile)
    return (
      <p className="mb-3 text-sm text-secondary" role="alert">
        无法读取头像设置。
        <button className="text-link" onClick={() => reload((n) => n + 1)}>
          重试
        </button>
      </p>
    );
  if (!profile?.xProfile) return null;
  const { xProfile, profiles, selectedUid, showAvatar } = profile;
  return (
    <section
      className="mb-3 space-y-3 border-t border-line pt-4 pb-2 text-[15px]"
      aria-label="X 资料显示"
    >
      {profiles.length > 1 && (
        <label className="block font-medium">
          同步的 X 账号
          <select
            aria-label="同步的 X 账号"
            className={field + " truncate font-normal"}
            value={selectedUid ?? ""}
            disabled={busy}
            onChange={(event) =>
              save({ selectedUid: event.target.value || null })
            }
          >
            <option value="">自动（最近关联）</option>
            {profiles.map((item) => (
              <option key={item.uid} value={item.uid}>
                {item.name} · @{item.handle}
              </option>
            ))}
          </select>
        </label>
      )}
      <button
        type="button"
        role="switch"
        aria-label="显示 X 头像"
        aria-checked={showAvatar}
        disabled={busy}
        onClick={() => save({ showAvatar: !showAvatar })}
        className="flex min-h-11 w-full items-center justify-between gap-4 text-left disabled:opacity-60"
      >
        <span>
          <span className="block font-medium">显示 X 头像</span>
          <span className="mt-1 block text-[13px] leading-5 text-secondary">
            {showAvatar
              ? xProfile.avatar
                ? "使用 @" + xProfile.handle + " 的归档头像。"
                : "@" + xProfile.handle + " 暂无可用头像，先显示用户名首字母。"
              : "已隐藏头像，仍会在用户名旁显示 X 昵称。"}
          </span>
        </span>
        <span
          aria-hidden
          className={
            "flex h-5 w-[34px] shrink-0 items-center rounded-full p-0.5 transition-colors " +
            (showAvatar ? "bg-accent" : "bg-secondary")
          }
        >
          <span
            className={
              "size-4 rounded-full bg-white transition-transform " +
              (showAvatar ? "translate-x-[14px]" : "")
            }
          />
        </span>
      </button>
      {message && (
        <p role="alert" className="text-sm text-danger">
          {message}
        </p>
      )}
    </section>
  );
}
