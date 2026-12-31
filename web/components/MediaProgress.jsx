"use client";

import Link from "next/link";
import { useState } from "react";
import Icon from "./Icon";
import { api, mutate } from "./client";
import { mediaIssueLabel, resumeMedia } from "./useMediaAvailability";

const valid = (n) => Number.isSafeInteger(n) && n >= 0;
const number = (n) => valid(n) ? n.toLocaleString("zh-CN") : "—";
const kinds = { banner: "头图", avatar: "头像", card_image: "投票图片", article_image: "文章图片" };

function Problems({ progress, close, refresh }) {
  const [extra, setExtra] = useState(null);
  const [busy, setBusy] = useState(null);
  const [message, setMessage] = useState("");
  const [submitted, setSubmitted] = useState(new Set());
  const cursor = extra ? extra.next : progress.next;
  const rows = [...progress.issues, ...(extra?.issues || [])];
  async function submit(key, fn) {
    if (busy) return;
    setBusy(key);
    setMessage("");
    try {
      await fn();
    } catch (error) {
      setMessage(error.message);
    } finally {
      setBusy(null);
    }
  }
  function retry(item) {
    const id = item.retryId;
    submit(id, async () => {
      await mutate("/jobs/" + encodeURIComponent(id) + "/retry", "POST", {});
      resumeMedia(item.id);
      setSubmitted((old) => new Set(old).add(id));
      setMessage("已重新排队");
      refresh?.();
    });
  }
  return (
    <div className="mt-2 text-sm">
      <ul className="divide-y divide-line border-y border-line">
        {rows.map((item) => {
          const href = item.postId ? "/posts/" + item.postId
            : item.userId ? "/authors/" + item.userId : null;
          const kind = kinds[item.role] || (item.kind === "video" ? "视频" : "图片");
          const label = item.postId && valid(item.slotIndex) ? kind + " " + (item.slotIndex + 1) : kind;
          const title = label +
            (item.postId ? " · 帖子 " + item.postId : item.userId ? " · 作者 " + item.userId : " · " + item.id);
          return (
            <li key={item.id} className="flex items-center gap-2 py-2.5" data-variant={item.id}>
              <div className="min-w-0 flex-1 wrap-anywhere">
                {href ? (
                  <Link prefetch={false} href={href} onNavigate={() => close?.()}
                    className="inline-block py-1 font-bold text-link hover:underline">
                    {label} · {item.postId ? "帖子 " : "作者 "}<span className="inline-block max-w-full">{item.postId || item.userId}</span>
                  </Link>
                ) : <b>{title}</b>}
                <p className="text-[13px] leading-5 text-secondary">
                  {item.status === "retrying" ? "等待重试" : "已停止"}
                  {item.attempts > 0 && " · 已尝试 " + item.attempts + " 次"}
                </p>
                <p className="text-[13px] leading-5">{mediaIssueLabel(item.reason) || mediaIssueLabel("unknown")}</p>
              </div>
              {item.retryId && (
                <button type="button" className="min-h-10 shrink-0 rounded-full border border-line px-3 font-bold hover:bg-hover disabled:opacity-50"
                  disabled={!!busy || submitted.has(item.retryId)} onClick={() => retry(item)} aria-label={"重试" + title}>
                  {busy === item.retryId ? "提交中" : submitted.has(item.retryId) ? "已排队" : "重试"}
                </button>
              )}
            </li>
          );
        })}
      </ul>
      {message && <p role="status" className="mt-2">{message}</p>}
      {cursor && (
        <button type="button" className="min-h-10 text-link" disabled={!!busy}
          onClick={() => submit("page", async () => {
            const data = await api("/media-issues?before=" + encodeURIComponent(cursor));
            setExtra({ next: data.next, issues: [...(extra?.issues || []), ...data.issues] });
          })}>{busy === "page" ? "加载中…" : "显示更多"}</button>
      )}
    </div>
  );
}

export default function MediaProgress({ data, close, refresh }) {
  const [open, setOpen] = useState(false);
  const { verifiedMedia: verified, discoveredMedia: total, mediaProgress: stats } = data;
  const known = valid(total) && valid(verified) && verified <= total;
  const percent = known && total ? Math.floor((verified * 10000) / total) / 100 : null;
  const segments = [
    ["ready", "已校验", verified, "bg-accent"],
    ["downloading", "下载中", stats?.downloading, "bg-emerald-500"],
    ["queued", "排队中", stats?.queued, "bg-secondary/40"],
    ["retrying", "等待重试", stats?.retrying, "bg-amber-500"],
    ["failed", "失败", stats?.failed, "bg-danger"],
  ];
  const remaining = total - segments.reduce((sum, [, , n]) => sum + (valid(n) ? n : 0), 0);
  if (remaining > 0) segments.push(["other", stats ? "未选取" : "待校验", remaining, "bg-line"]);
  const active = segments.filter(([, , n]) => valid(n) && n > 0);
  const canShow = stats?.issues?.length > 0;
  return (
    <div className="text-sm tabular-nums">
      <div className="flex flex-wrap items-baseline justify-between gap-x-3 gap-y-1">
        <h3 className="text-[15px] font-bold">已校验媒体</h3>
        <span className="text-secondary">
          <b className="text-content">{number(verified)}</b> / {number(total)}
          {percent !== null && <b className="ml-3 text-content">{percent}%</b>}
        </span>
      </div>
      {percent !== null ? (
        <>
          <div role="progressbar" aria-label="媒体校验进度" aria-valuemin={0} aria-valuenow={verified}
            aria-valuemax={total} aria-valuetext={active.map(([, label, n]) => label + " " + number(n)).join("，")}
            className="mt-2.5 flex h-2 overflow-hidden rounded-full bg-line">
            {active.map(([key, , count, color]) => (
              <span key={key} data-segment={key} className={"min-w-1 basis-0 motion-safe:transition-[flex-grow] " + color}
                style={{ flexGrow: count }} />
            ))}
          </div>
          {total !== verified && (
            <div className="mt-2 flex flex-wrap gap-x-3 gap-y-1 text-[13px] text-secondary">
              {active.filter(([key]) => key !== "ready").map(([key, label, n, color]) => (
                <span key={key} className={"inline-flex items-center gap-1.5 " + (key === "failed" ? "font-semibold text-danger" : "")}>
                  <i className={"size-2 rounded-full " + color} />{label} {number(n)}
                </span>
              ))}
            </div>
          )}
          {canShow && (
            <button type="button" className="mt-1 inline-flex min-h-10 items-center gap-1 font-semibold text-link"
              aria-expanded={open} onClick={() => setOpen(!open)}>
              {open ? "收起原因" : "查看原因"}
              <Icon icon={open ? "lucide:chevron-up" : "lucide:chevron-down"} size={16} />
            </button>
          )}
          {canShow && open && (
            <Problems key={stats.issues.map((item) => [item.id, item.status, item.attempts].join("-")).join(",")} progress={stats} close={close} refresh={refresh} />
          )}
        </>
      ) : <p className="mt-1.5 text-secondary">{known ? "暂无媒体" : "校验进度暂不可用"}</p>}
    </div>
  );
}
