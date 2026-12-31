"use client";

import { useEffect, useState } from "react";
import Link from "next/link";
import Icon from "./Icon";
import { api, dateLabel, viewerUrl, viewerHeaders } from "./client";
import ExportPicker from "./ExportPicker";
import { useSession } from "./SessionGate";
import { button, muted, primary, textButton } from "./styles";

export const labels = {
  queued: "离线包已排队",
  running: "正在生成离线包",
  succeeded: "离线包已就绪",
  expired: "离线包已过期",
  revoked: "内容或权限已变更，下载已撤销",
  missing: "离线包文件已不可用",
  failed: "离线包生成失败",
};
const reasons = {
  export_interrupted: "上次云端打包已中断，未重复请求。如需重建，请重新勾选并确认。",
  export_daily_calls: "当日打包请求额度不足，每天北京时间 8 点重置。",
  export_month_calls: "本月打包请求额度不足，请下月再试。",
  export_month_bytes: "本月打包容量不足，单包也不能超过月度上限。",
  export_month_reads: "本月打包读取额度不足，请下月再试。",
  export_month_writes: "本月打包写入额度不足，请下月再试。",
  export_reset: "打包期间进入新的额度周期，请重新确认生成。",
  export_worker_limit: "云端打包达到运行上限，已停止。请联系管理员检查用量。",
  export_config: "云端打包配置不可用，请联系管理员。",
  export_source: "归档媒体缺失或校验不符，请先修复对应媒体。",
  export_worker: "云端打包连接中断，已停止。原归档未受影响。",
  export_worker_response: "云端返回的分片未通过校验，已停止生成。",
  export_storage: "离线包写入存储或校验失败，请稍后手动重试。",
};
export const failureReason = (job) =>
  Object.hasOwn(reasons, job.error) ? reasons[job.error] : "请检查归档和存储状态，再手动重试。";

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

export default function AuthorExport({ author, children }) {
  const { admin } = useSession();
  const [picker, setPicker] = useState(null);
  const accountId = author.id;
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
    let timer, pending = false;
    async function poll() {
      if (document.hidden || pending || controller.signal.aborted) return;
      clearTimeout(timer);
      pending = true;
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
          if ([403, 404, 410].includes(e.status)) setJob(null);
          else timer = setTimeout(poll, 10000);
        }
      } finally {
        pending = false;
      }
    }
    function visibility() {
      clearTimeout(timer);
      if (!document.hidden) poll();
    }
    document.addEventListener("visibilitychange", visibility);
    timer = setTimeout(poll, delay());
    return () => {
      document.removeEventListener("visibilitychange", visibility);
      clearTimeout(timer);
      controller.abort();
    };
  }, [id, state, expires]);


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
          onClick={() => setPicker({ author, regenerate: admin && state === "succeeded" })}
          disabled={loading || busy || working(job) || (state === "succeeded" && !admin)}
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
          {state === "succeeded" && !admin ? "有效期内可重复下载" : job && !working(job) ? "重新生成离线包" : "生成离线包"}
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
      {picker && (
        <ExportPicker {...picker} close={() => setPicker(null)} onSubmitted={({ exports }) => {
          setJob(exports[0]);
          setPicker(null);
          setError("");
        }} />
      )}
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
                  个附件尚未归档。
                </>
              )}
            </>
          )}
          {state === "failed" && <>。{failureReason(job)}</>}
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
