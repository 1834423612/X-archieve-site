import { useLayoutEffect, useRef, useState } from "react";
import { downloadUrl } from "./client";
import Icon from "./Icon";
import {
  jumpSeconds,
  rememberJump,
  rememberSpeed,
  validSeconds,
} from "./viewerPreferences";

const row = "flex min-h-14 items-center gap-4 px-2 text-[15px] font-medium";

export default function VideoSettings({
  video,
  src,
  postHref,
  rate,
  speeds,
  close,
}) {
  const sheet = useRef(null);
  const [pair, setPair] = useState(jumpSeconds);
  const valid = pair.every(validSeconds);
  const [quality, setQuality] = useState("");
  useLayoutEffect(() => {
    const el = sheet.current;
    const v = video.current;
    function update() {
      const pixels = Math.min(v.videoWidth, v.videoHeight);
      setQuality(pixels ? pixels + "p" : "原始文件");
    }
    update();
    v.addEventListener("resize", update);
    el.showModal();
    return () => {
      el.close();
      v.removeEventListener("resize", update);
    };
  }, [video]);

  return (
    <dialog
      ref={sheet}
      data-rates
      aria-label="视频设置"
      className="fixed inset-x-0 top-auto bottom-[calc(6px+env(safe-area-inset-bottom))] mx-auto max-h-[85dvh] w-[calc(100%-16px)] max-w-[440px] overflow-y-auto overscroll-contain rounded-[30px] bg-white p-4 pt-5 text-black shadow-xl backdrop:bg-black/35"
      onCancel={(e) => {
        e.preventDefault();
        e.stopPropagation();
        close();
      }}
      onClick={(e) => {
        e.stopPropagation();
        if (e.target !== e.currentTarget) return;
        const rect = e.currentTarget.getBoundingClientRect();
        if (
          e.clientY < rect.top ||
          e.clientX < rect.left ||
          e.clientY > rect.bottom ||
          e.clientX > rect.right
        )
          close();
      }}
      onKeyDown={(e) => e.stopPropagation()}
      onTouchStart={(e) => e.stopPropagation()}
      onWheel={(e) => e.stopPropagation()}
    >
      <div
        role="group"
        aria-label="播放速度"
        className="mb-1 flex items-center rounded-full bg-[#f1f1f1] p-0.5 text-sm font-bold"
      >
        {speeds.map((speed) => (
          <button
            type="button"
            key={speed}
            aria-label={speed + " 倍速"}
            aria-pressed={rate === speed}
            className={
              "relative min-h-7 flex-1 rounded-full before:absolute before:-inset-y-2 before:inset-x-0 hover:bg-black/5 aria-pressed:bg-black aria-pressed:text-white " +
              ([0.75, 1.75].includes(speed) && rate !== speed
                ? "max-[899px]:hidden"
                : "")
            }
            onClick={() => {
              video.current.playbackRate = speed;
              rememberSpeed(speed);
              close();
            }}
          >
            {speed}x
          </button>
        ))}
      </div>
      <div className={row}>
        <Icon icon="lucide:sliders-horizontal" />
        画质
        <span className="ml-auto font-normal text-neutral-500">{quality}</span>
      </div>
      {["双击左侧快退", "双击右侧快进"].map((label, i) => (
        <label key={label} className={row}>
          <Icon icon={i ? "lucide:fast-forward" : "lucide:rewind"} />
          {label}
          <span className="ml-auto flex items-center gap-2">
            <input
              type="number"
              inputMode="numeric"
              aria-label={label + "秒数"}
              aria-invalid={!validSeconds(pair[i])}
              min={1}
              max={120}
              value={pair[i]}
              className="h-9 w-16 appearance-none rounded-xl bg-[#f1f1f1] text-center text-base tabular-nums aria-invalid:outline-2 aria-invalid:outline-red-600"
              onChange={(e) => {
                const value = e.target.value;
                setPair(pair.with(i, value));
                rememberJump(i, value);
              }}
            />
            秒
          </span>
        </label>
      ))}
      {!valid && (
        <p role="alert" className="p-2 text-sm text-red-700">
          请输入 1 到 120 的整数秒数
        </p>
      )}
      {valid && (
        <p className="px-2 pb-2 text-[13px] text-neutral-600">
          倍速和快进、快退秒数自动保存在此浏览器。
        </p>
      )}
      {postHref && (
        <a className={row} href={postHref}>
          <Icon icon="lucide:panel-left" />
          前往帖子
        </a>
      )}
      <a
        className={row}
        href={downloadUrl(src)}
        download
        aria-label="下载当前媒体"
      >
        <Icon icon="lucide:download" />
        保存以供离线观看
      </a>
      <button
        type="button"
        disabled={!valid}
        className="mt-1 h-11 w-full rounded-full bg-black font-bold text-white disabled:opacity-40"
        onClick={close}
      >
        完成
      </button>
    </dialog>
  );
}
