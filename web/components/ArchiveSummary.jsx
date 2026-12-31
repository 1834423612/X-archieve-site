"use client";

import { ArchiveDialog } from "./ArchiveDialog";
import { useSession } from "./SessionGate";
import { ErrorBox, Loading } from "./Shared";
import StorageUsage from "./StorageUsage";
import MediaProgress from "./MediaProgress";

const valid = (value) => Number.isSafeInteger(value) && value >= 0;
const number = (value) => (valid(value) ? value.toLocaleString("zh-CN") : "—");

function Counts({ data, close, retry }) {
  return (
    <>
      <dl className="grid grid-cols-2 divide-x divide-line">
        {[
          ["归档帖子", data.posts],
          ["归档作者", data.accounts],
        ].map(([label, value]) => (
          <div key={label} className="px-4 sm:px-6">
            <dt className="text-sm text-secondary">{label}</dt>
            <dd className="mt-1 text-[clamp(22px,6vw,30px)] leading-tight font-extrabold wrap-anywhere">
              {number(value)}
            </dd>
          </div>
        ))}
      </dl>
      <div className="mt-5 px-4 sm:px-6">
        <MediaProgress data={data} close={close} refresh={retry} />
      </div>
    </>
  );
}

export default function Summary({ status, retry, close, revision }) {
  const { admin } = useSession();
  if (!admin) return null;
  return (
    <ArchiveDialog name="归档统计" close={close}>
      <section
        aria-label="归档概况"
        className="border-b border-line py-5 tabular-nums"
      >
        {status?.error ? (
          <div className="px-4 sm:px-6">
            <ErrorBox text="暂时无法读取归档数量。" retry={retry} />
          </div>
        ) : status?.data ? (
          <Counts data={status.data} close={close} retry={retry} />
        ) : (
          <Loading />
        )}
      </section>
      <StorageUsage summary revision={revision} />
    </ArchiveDialog>
  );
}
