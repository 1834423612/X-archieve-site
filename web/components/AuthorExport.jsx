"use client";

import { useEffect, useState } from "react";
import Link from "next/link";
import Icon from "./Icon";
import { api, dateLabel, mutate, viewerUrl, viewerHeaders } from "./client";
import { button, muted, primary, textButton } from "./styles";

export const labels = {
  queued: "离线包已排队",
  running: "正在生成离线包",
  succeeded: "离线包已就绪",
  expired: "离线包已过期",
  revoked: "包中有帖子已删除，下载已撤销",
  missing: "离线包文件已不可用",
  failed: "离线包生成失败",
};
export const working = (job) =>
  job && ["queued", "running"].includes(job.state);

// Let the browser stream the attachment to disk, even for multi-GB exports.
// Metadata may still look ready when the server cannot open the actual ZIP.
export async function downloadZip(id, onChange) {
  const path = "/exports/" + encodeURIComponent(id);
  const latest = await api(path);
  onChange(latest);
  if (latest.state !== "succeeded") return;
  const href = viewerUrl("/api" + path + "/file");
  const check = await fetch(href, {
    method: "HEAD",
    cache: "no-store",
    headers: viewerHeaders(),
  });
  if (
    !check.ok ||
    check.headers.get("content-type")?.split(";")[0] !== "application/zip"
  ) {
    if (check.status === 410) {
      const changed = await api(path);
      onChange(changed);
      if (changed.state !== "succeeded") return;
    }
    throw new Error("暂时无法下载离线包，请稍后重试。");
  }
  const link = document.createElement("a");
  link.href = href;
  document.body.append(link);
  link.click();
  link.remove();
}

export default function AuthorExport({ accountId, children }) {
  const path = "/accounts/" + encodeURIComponent(accountId) + "/exports";
  const [job, setJob] = useState(null);
  const [loading, setLoading] = useState(true);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");

  useEffect(() => {
    const controller = new AbortController();
    api(path, { signal: controller.signal })
      .then((data) => {
        if (!controller.signal.aborted) setJob(data.export);
      })
      .catch((e) => {
        if (!controller.signal.aborted) setError(e.message);
      })
      .finally(() => {
        if (!controller.signal.aborted) setLoading(false);
      });
    return () => controller.abort();
  }, [path]);

  const id = job?.id,
    state = job?.state,
    expires = job?.expiresAt;
  useEffect(() => {
    if (!id || !["queued", "running", "succeeded"].includes(state)) return;
    const controller = new AbortController();
    // Ready files can still expire or be revoked while the profile stays open.
    const delay = () =>
      state === "succeeded"
        ? Math.max(500, Math.min(30000, Date.parse(expires) - Date.now()))
        : 1250;
    let timer;
    async function poll() {
      try {
        const latest = await api("/exports/" + id, {
          signal: controller.signal,
        });
        if (controller.signal.aborted) return;
        setJob((previous) => (previous?.id === id ? latest : previous));
        setError("");
        if (latest.state === state) timer = setTimeout(poll, delay());
      } catch (e) {
        if (!controller.signal.aborted) {
          setError(e.message);
          timer = setTimeout(poll, 5000);
        }
      }
    }
    timer = setTimeout(poll, delay());
    return () => {
      clearTimeout(timer);
      controller.abort();
    };
  }, [id, state, expires]);

  async function request() {
    setBusy(true);
    setError("");
    try {
      setJob(await mutate(path, "POST", {}));
    } catch (e) {
      setError(e.message);
    } finally {
      setBusy(false);
    }
  }

  async function download(event) {
    event.preventDefault();
    if (busy) return;
    setBusy(true);
    setError("");
    try {
      await downloadZip(id, setJob);
    } catch (error) {
      setError(error.message);
    } finally {
      setBusy(false);
    }
  }

  return (
    <section className="mt-4" aria-label="作者离线阅读包">
      <div className="flex flex-wrap items-center gap-2 max-[359px]:gap-1.5">
        {children}
        {state === "succeeded" && (
          <a
            className={primary}
            href={viewerUrl("/api/exports/" + id + "/file")}
            aria-disabled={busy}
            download
            onClick={download}
          >
            <Icon icon="lucide:download" size={16} />
            下载 ZIP
          </a>
        )}
        <button
          type="button"
          className={button + " max-[419px]:gap-1.5 max-[419px]:px-3"}
          onClick={request}
          disabled={loading || busy || working(job)}
        >
          <Icon
            icon={
              state === "running"
                ? "lucide:loader-circle"
                : state === "queued"
                  ? "lucide:clock"
                  : "lucide:package"
            }
            className={state === "running" ? "motion-safe:animate-spin" : ""}
            size={16}
          />
          {job && !working(job) ? "重新生成离线包" : "生成离线包"}
        </button>
        <Link
          href="/exports"
          aria-label="管理离线包"
          title="管理离线包"
          className={
            textButton +
            " min-h-9 px-2 max-[479px]:size-9 max-[479px]:justify-center max-[479px]:rounded-full max-[479px]:border max-[479px]:border-outline max-[479px]:text-content pointer-coarse:max-[479px]:size-10"
          }
        >
          <Icon
            icon="lucide:folder-open"
            size={17}
            className="min-[480px]:hidden"
          />
          <span className="max-[479px]:sr-only">管理离线包</span>
        </Link>
      </div>
      {job && (
        <p className={muted + " mt-2"} role="status">
          {labels[state] || state}
          {working(job) && <>，可离开此页，稍后回到这里下载。</>}
          {state === "succeeded" && (
            <>
              {" "}
              · {job.events} 条记录 · 有效至 {dateLabel(job.expiresAt, true)}
              {job.missingAttachments > 0 && (
                <>
                  {" "}
                  · {job.missingAttachments}{" "}
                  个附件尚未归档，待下载完成后可重新生成。
                </>
              )}
            </>
          )}
          {state === "failed" && job.error && <>（{job.error}）</>}
        </p>
      )}
      {error && (
        <p role="alert" className="mt-1 text-sm text-danger">
          {error}
        </p>
      )}
    </section>
  );
}
