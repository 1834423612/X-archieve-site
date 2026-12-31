"use client";

import { useState } from "react";
import { useResource } from "./client";
import Icon from "./Icon";
import { ErrorBox, Loading } from "./Shared";
import { iconButton } from "./styles";

const counters = [
  ["monthBytes", "本月打包容量"],
  ["dayCalls", "今日 Worker 调用"],
  ["monthCalls", "本月 Worker 调用"],
  ["monthReads", "本月 R2 读取"],
  ["monthWrites", "本月 R2 写入"],
];

function amount(key, n) {
  if (key !== "monthBytes") return n.toLocaleString("zh-CN");
  const power = Math.min(3, Math.floor(Math.log2(Math.max(1, n)) / 10));
  return (n / 1024 ** power).toLocaleString("zh-CN", { maximumFractionDigits: 2 }) +
    " " + ["B", "KiB", "MiB", "GiB"][power];
}

function Report() {
  const [revision, reload] = useState(0);
  const usage = useResource("/exports/usage", revision);
  const refresh = () => reload((n) => n + 1);
  if (usage.error) return <ErrorBox text="暂时无法读取打包额度" retry={refresh} />;
  if (!usage.data) return <Loading />;
  const data = usage.data;
  return (
    <section aria-label="打包额度" className="mt-1 space-y-3 rounded-2xl border border-line px-4 pt-2 pb-3 text-sm">
      <div className="flex items-center justify-between text-secondary">
        <span>{data.day} · UTC</span>
        <button type="button" aria-label="刷新用量" className={iconButton} onClick={refresh}>
          <Icon icon="lucide:refresh-cw" size={17} />
        </button>
      </div>
      {counters.map(([key, label]) => {
        const { used, limit } = data[key];
        const full = used >= limit;
        return (
          <div key={key}>
            <div className="mb-1 flex flex-wrap justify-between gap-x-3">
              <span>{label}{full && "已达上限"}</span>
              <span className="tabular-nums text-secondary">
                {amount(key, used)} / {amount(key, limit)}
              </span>
            </div>
            <progress
              aria-label={label}
              className={"block h-1.5 w-full " + (full ? "accent-rose-500" : "accent-accent")}
              value={full ? 1 : used / limit} max="1"
            />
          </div>
        );
      })}
      <p className="text-xs leading-5 text-secondary">
        全站共享，按生成前预留量统计。失败任务保留预留量。每天和每月首日北京时间 8 点重置对应额度。下载与媒体采集另计。
      </p>
    </section>
  );
}

export default function ExportUsage() {
  const [open, setOpen] = useState(false);
  return (
    <div className="-mt-1 px-4 pb-1">
      <button type="button" className="flex min-h-9 items-center gap-1.5 text-sm font-medium text-accent hover:underline"
        aria-expanded={open} onClick={() => setOpen((previous) => !previous)}>
        <Icon icon="lucide:chart-no-axes-column" size={16} />
        云端打包用量
        <Icon icon={open ? "lucide:chevron-up" : "lucide:chevron-down"} size={16} />
      </button>
      {open && <Report />}
    </div>
  );
}
