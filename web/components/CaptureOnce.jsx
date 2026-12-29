"use client";

import { useRef, useState } from "react";
import Icon from "./Icon";
import { api, useResource } from "./client";
import { invalidateProfile } from "./reading-position";
import { primary, textButton } from "./styles";

const sections = [
  ["profile", "账号资料", "头像、简介、注册时间和位置等", "user-round"],
  ["statuses", "推文", "作者发布的原创帖子", "panels-top-left"],
  ["replies", "回复", "作者对其他帖子的回复", "message-circle"],
  ["articles", "文章", "作者发布的长文", "newspaper"],
  ["media", "媒体", "带图片或视频的帖子", "images"],
  ["reposts", "转帖", "作者转发的帖子", "repeat-2"],
];

export function CaptureOnce({ handle, author, busy, setBusy, done, close }) {
  const [section, select] = useState("profile");
  const [message, show] = useState(null);
  const [revision, reload] = useState(0);
  const lock = useRef(false);
  const path = "/targets/" + encodeURIComponent(handle) + "/once";
  const { data, error } = useResource(path, revision);
  const personal = data?.mode === "private";
  const checked = personal || (data?.mode === "public" && !author?.protected);
  const needsProfile = personal && data.needsProfile && !message?.authorId;
  const label = sections.find(([key]) => key === section)[1];

  async function run() {
    if (lock.current || !checked || (needsProfile && section !== "profile"))
      return;
    lock.current = true;
    setBusy(true);
    show(null);
    const controller = new AbortController();
    const timeout = setTimeout(() => controller.abort(), 90000);
    try {
      const result = await api(personal ? "/private-fx/once" : path, {
        method: "POST",
        redirect: "error",
        signal: controller.signal,
        body: JSON.stringify({
          section,
          confirm: true,
          authorId: author?.id || undefined,
          ...(personal && { handle, reviewedAt: data.reviewedAt }),
        }),
      });
      if (result.section !== section || !Number.isInteger(result.saved))
        throw new Error("未收到完整结果，请查看归档后再试。");
      const text =
        section === "profile"
          ? "账号资料已更新。来源未提供的字段会保留原值。"
          : result.saved
            ? label + "已更新，新增 " + result.saved + " 条。"
            : "本页没有可新增的" + label + "。";
      show({ text, authorId: result.authorId });
      if (section === "profile")
        invalidateProfile(result.authorId || author?.id);
      window.dispatchEvent(
        new CustomEvent("archive-captured", {
          detail: { section, authorId: result.authorId || author?.id },
        }),
      );
      window.dispatchEvent(new Event("archive-updated"));
      done?.();
      if (needsProfile) reload((n) => n + 1);
    } catch (e) {
      show({
        error: true,
        text:
          e.name === "AbortError"
            ? "等待超时，请先查看归档，避免重复提交。"
            : e.message,
      });
    } finally {
      clearTimeout(timeout);
      lock.current = false;
      setBusy(false);
    }
  }

  return (
    <>
      <p className="my-3 text-[13px] leading-5 text-secondary">
        只取最新一页，不更改同步设置和进度。
      </p>
      <fieldset className="-mx-2" disabled={busy} aria-label="选择抓取内容">
        {sections.map(([key, name, detail, icon]) => (
          <label
            key={key}
            className="flex min-h-12 cursor-pointer items-center gap-3 rounded-xl px-2 py-1 hover:bg-surface has-disabled:cursor-default has-disabled:opacity-55 sm:min-h-14"
          >
            <Icon icon={"lucide:" + icon} size={20} />
            <span className="min-w-0 flex-1">
              <span className="block text-[15px] font-semibold">{name}</span>
              <span className="block text-[13px] leading-[18px] text-secondary">
                {detail}
              </span>
            </span>
            <input
              type="radio"
              name="capture-section"
              aria-label={name}
              className="size-5 shrink-0 cursor-pointer appearance-none rounded-full border-2 border-secondary checked:border-[6px] checked:border-accent focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-accent"
              checked={section === key}
              disabled={needsProfile && key !== "profile"}
              onChange={() => {
                select(key);
                show(null);
              }}
            />
          </label>
        ))}
      </fieldset>
      <div className="sticky -bottom-5 -mx-5 -mb-5 mt-2 border-t border-line bg-canvas px-5 pt-3 pb-[max(16px,env(safe-area-inset-bottom))]">
        {personal && (
          <p className="mb-2 flex items-start gap-2 text-[13px] text-secondary">
            <Icon icon="lucide:lock-keyhole" size={15} />
            {data.reviewedAt
              ? "多个公开来源拒绝访问。确认后仅授权个人会话查询本次所选内容。"
              : needsProfile
                ? "请先用个人会话核对账号资料，再选择其他内容。"
                : "仅授权本次查询，会占用个人会话额度。"}
          </p>
        )}
        {(error || (data && !checked)) && (
          <p role="alert" className="mb-2 text-sm text-danger">
            {error || "暂时无法核准抓取方式，请在抓取管理中检查账号状态。"}
            <button
              type="button"
              className={textButton}
              onClick={() => reload((n) => n + 1)}
            >
              重试
            </button>
          </p>
        )}
        {message && (
          <p
            role={message.error ? "alert" : "status"}
            className={
              "mb-2 text-sm " +
              (message.error ? "text-danger" : "text-secondary")
            }
          >
            {message.text}
          </p>
        )}
        <div className="flex items-center justify-end gap-4">
          <button type="button" className={textButton} onClick={close}>
            {message && !message.error ? "完成" : "关闭"}
          </button>
          <button
            type="button"
            className={primary}
            disabled={
              busy || !checked || (needsProfile && section !== "profile")
            }
            onClick={run}
          >
            {busy
              ? "正在抓取" + label + "…"
              : !data && !error
                ? "核对账号中…"
                : personal
                  ? "确认使用个人会话"
                  : "抓取一次"}
          </button>
        </div>
      </div>
    </>
  );
}
