"use client";

import { createContext, useContext, useEffect, useLayoutEffect, useRef, useState } from "react";
import { api } from "./client";

const Transfer = createContext(null);
const Library = createContext(null);
const endEvent = "archive-import-stop";

export const useArchiveTransfer = () => useContext(Transfer);
export const useImportedLibrary = () => useContext(Library);

// Session changes can initiate a document replacement before React unmounts.
export function endArchiveTransfer() {
  window.dispatchEvent(new Event(endEvent));
}

function warnBeforeLeaving(event) {
  event.preventDefault();
  event.returnValue = true;
}

// Mount once inside the authenticated layout. Route changes can unmount
// the importer without losing the file or aborting a confirmed transfer.
export function ArchiveTransferProvider({ children, suspended }) {
  const [library, setLibrary] = useState({ uid: "", revision: 0 });
  function onImported(uid) {
    setLibrary((previous) => ({ uid, revision: previous.revision + 1 }));
  }
  const request = useRef(null);
  const reader = useRef(null);
  const [preview, setPreview] = useState(null);
  const [includeMedia, setIncludeMedia] = useState(true);
  const [phase, setPhase] = useState("idle");
  const [progress, setProgress] = useState(null);
  const [notice, setNotice] = useState("");
  const [error, setError] = useState("");
  // The ZIP reader outlives individual uploads, including paused attempts.
  function release() {
    window.removeEventListener("beforeunload", warnBeforeLeaving);
    request.current?.abort();
    request.current = null;
    reader.current?.close();
    reader.current = null;
  }
  useEffect(() => {
    window.addEventListener(endEvent, release);
    return () => {
      window.removeEventListener(endEvent, release);
      release();
    };
  }, []);

  function cancel() {
    release();
    setPhase("idle");
    setProgress(null);
    setError("");
    setNotice(
      preview && progress
        ? "已取消导入。已保存的内容会保留，重新选择同一份导出包即可继续。"
        : "",
    );
    if (preview && progress) onImported(preview.account.uid);
    setPreview(null);
  }

  function pause() {
    if (phase !== "uploading" || !request.current) return;
    setPhase("pausing");
    request.current.abort();
  }

  // Keep the local reader while the session gate hides all account content.
  // Only an explicit resume after revalidation can send new data.
  useLayoutEffect(() => {
    if (suspended && phase === "uploading") {
      request.current?.abort();
      setNotice("网络中断，导入已暂停。点击「继续导入」可从上次的进度恢复。");
    }
  }, [suspended, phase]);

  async function inspect(files) {
    if (!files.length || request.current || preview) return;
    const controller = new AbortController();
    request.current = controller;
    setPhase("reading");
    setProgress(null);
    setNotice("");
    setError("");
    setIncludeMedia(true);
    try {
      const { inspectArchive } = await import("./x-export.mjs");
      controller.signal.throwIfAborted();
      const result = await inspectArchive(files, controller.signal);
      if (controller.signal.aborted) return result.close();
      reader.current = result;
      setPreview(result);
      setPhase("ready");
    } catch (err) {
      if (!controller.signal.aborted) {
        setPhase("idle");
        setError(err.message);
      }
    } finally {
      if (request.current === controller) request.current = null;
    }
  }

  async function upload() {
    if (request.current || !preview) return;
    const controller = new AbortController();
    request.current = controller;
    const { signal } = controller;
    const prior = phase === "paused" ? progress.percent : 0;
    setPhase("uploading");
    setProgress({ text: "正在核对已导入的内容…", percent: prior });
    setError("");
    window.addEventListener("beforeunload", warnBeforeLeaving);
    try {
      const { sendArchive } = await import("./x-export.mjs");
      signal.throwIfAborted();
      const result = await sendArchive(
        preview,
        api,
        (text, percent, counts) => {
          if (signal.aborted) return;
          const value = Math.max(prior, Math.min(99, Math.round(percent)));
          setProgress({ text, percent: value, counts: { ...counts } });
        },
        signal,
        includeMedia,
      );
      if (signal.aborted) return;
      if (result.failed) {
        setPhase("failed");
        setError(
          result.failed +
            " 个媒体未保存。请检查格式和可用额度后重试，已保存的内容会保留。",
        );
        return;
      }

      // Only a full success can mark this checkpoint complete. A lost
      // acknowledgement does not undo records and parts already committed.
      const uid = preview.account.uid;
      let markerWarning = "";
      try {
        await api("/personal/import/complete", {
          method: "POST",
          body: JSON.stringify({ uid }),
          signal: AbortSignal.any([signal, AbortSignal.timeout(4000)]),
        });
      } catch {
        markerWarning = "完成标记未能同步，已保存的内容不受影响。";
      }
      if (signal.aborted) return;
      setPhase("done");
      setProgress({ text: "导入完成", percent: 100, counts: result });
      setNotice(
        "已导入 @" +
          preview.account.handle +
          "。新增 " +
          result.added +
          " 条，更新 " +
          result.updated +
          " 条，媒体共 " +
          result.files +
          " 个。" +
          (result.resumedParts
            ? "复用 " + result.resumedParts + " 个已上传的分片。"
            : "") +
          markerWarning,
      );
      reader.current.close();
      reader.current = null;
      setPreview(null);
      onImported(uid);
    } catch (err) {
      if (!signal.aborted) {
        setPhase("failed");
        setError(err.message + " 已保存的记录会保留，可以重试。");
      }
    } finally {
      if (request.current === controller) {
        window.removeEventListener("beforeunload", warnBeforeLeaving);
        request.current = null;
        if (signal.aborted) setPhase("paused");
      }
    }
  }

  return (
    <Library.Provider value={library}>
      <Transfer.Provider
        value={{
          preview,
          includeMedia,
          setIncludeMedia,
          phase,
          progress,
          notice,
          error,
          inspect,
          upload,
          cancel,
          pause,
        }}
      >
        {children}
      </Transfer.Provider>
    </Library.Provider>
  );
}
