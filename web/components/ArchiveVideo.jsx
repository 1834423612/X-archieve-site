"use client";

import { useEffect, useLayoutEffect, useRef, useState } from "react";
import { localMedia } from "./client";
import Icon from "./Icon";

const clamp = (n, max = 1) => Math.min(max, Math.max(0, n));
const percent = (n) => clamp(n) * 100 + "%";
const motion = "(prefers-reduced-motion: reduce)";
const speeds = [0.5, 0.75, 1, 1.25, 1.5, 1.75, 2];

function clock(seconds) {
  const s = Math.floor(seconds || 0);
  const mm = Math.floor(s / 60) % 60;
  const two = (n) => String(n).padStart(2, "0");
  return (
    (s >= 3600 ? Math.floor(s / 3600) + ":" + two(mm) : mm) + ":" + two(s % 60)
  );
}

// A single observer arbitrates playback for the feed and the open viewer.
const players = new Map();
let observer, dialogs, active;

function play(video, manual = false) {
  if (active !== video) active?.pause();
  active = video;
  if (!video) return;
  if (!manual) video.muted = true;
  // Autoplay may be blocked. Leave the visible play button usable.
  video.play().catch(() => {});
}

function choosePlayer() {
  if (document.pictureInPictureElement) return;
  let next;
  let best = 0;
  const modal = document.querySelector("dialog:modal");
  if (!document.hidden) {
    for (const [video, item] of players) {
      if (modal && !modal.contains(video)) continue;
      if (item.ratio < 0.5 || video.error) continue;
      const score = item.ratio + (item.full ? 2 : 0) + (item.resume ? 1 : 0);
      if (score > best || (score === best && video === active)) {
        next = video;
        best = score;
      }
    }
  }
  if (next === active) return;
  const item = players.get(next);
  if (item?.resume) {
    // This is the same playback session. Never apply its audio to a fresh autoplay.
    if (!next.readyState) return play(null);
    item.resume = false;
    return play(next, true);
  }
  if (item?.paused) return play(null);
  if (
    next &&
    (document.documentElement.dataset.autoplay !== "1" ||
      matchMedia(motion).matches)
  ) {
    if (!modal && players.get(active)?.ratio >= 0.5) return;
    next = null;
  }
  play(next);
}

function observe(video, full, preference, resume = false) {
  if (!observer) {
    observer = new IntersectionObserver(
      (changes) => {
        for (const { target, intersectionRatio } of changes) {
          if (!players.has(target)) continue;
          players.get(target).ratio = intersectionRatio;
          if (intersectionRatio > 0 && target.preload === "none")
            target.preload = "metadata";
        }
        choosePlayer();
      },
      { threshold: [0, 0.5, 0.75, 1] },
    );
    // A photo viewer covers the feed without changing its intersection ratios.
    // Escape may unmount a dialog before the browser clears its open attribute.
    dialogs = new MutationObserver((changes) => {
      if (
        changes.some(
          (change) =>
            change.type === "attributes" ||
            Array.from(change.removedNodes).some(
              (node) => node.nodeName === "DIALOG",
            ),
        )
      ) {
        choosePlayer();
      }
    });
    dialogs.observe(document.body, {
      subtree: true,
      childList: true,
      attributes: true,
      attributeFilter: ["open"],
    });
    document.addEventListener("visibilitychange", choosePlayer);
  }
  players.set(video, { ratio: 0, full, paused: preference.current, resume });
  observer.observe(video);
  return () => {
    observer.unobserve(video);
    preference.current = players.get(video).paused;
    players.delete(video);
    if (active === video) play(null);
    if (players.size) choosePlayer();
    else {
      observer.disconnect();
      dialogs.disconnect();
      observer = dialogs = null;
      document.removeEventListener("visibilitychange", choosePlayer);
    }
  };
}

function Control({ label, icon, filled, ...props }) {
  return (
    <button
      type="button"
      className="grid size-8 shrink-0 @xs:size-9 place-items-center rounded-full hover:bg-white/20 focus-visible:-outline-offset-2"
      aria-label={label}
      title={label}
      {...props}
    >
      <Icon
        icon={"lucide:" + icon}
        size={18}
        fill={filled ? "currentColor" : "none"}
      />
    </button>
  );
}

function Progress({ time, duration, buffered, seek }) {
  const [preview, setPreview] = useState(null);
  const played = duration ? percent(time / duration) : "0%";
  function point(e) {
    const box = e.currentTarget.getBoundingClientRect();
    setPreview(clamp((e.clientX - box.left) / box.width));
  }
  return (
    <div className="group/seek relative mx-2 flex h-6 items-center rounded-md has-focus-visible:outline-2">
      {preview !== null && duration > 0 && (
        <span
          role="tooltip"
          className="pointer-events-none absolute bottom-full -translate-x-1/2 rounded bg-black/80 px-1.5 py-0.5 text-xs tabular-nums"
          style={{ left: "clamp(22px, " + percent(preview) + ", 100% - 22px)" }}
        >
          {clock(duration * preview)}
        </span>
      )}
      <div className="relative h-1 w-full rounded-full bg-white/30 group-hover/seek:h-1.5">
        {duration > 0 &&
          buffered.map(([start, end]) => (
            <span
              key={start}
              className="absolute h-full rounded-full bg-white/40"
              style={{
                left: percent(start / duration),
                width: percent((end - start) / duration),
              }}
            />
          ))}
        <div
          className="absolute h-full rounded-full bg-white"
          style={{ width: played }}
        />
        <span
          className="absolute top-1/2 size-3 -translate-x-1/2 -translate-y-1/2 rounded-full bg-white shadow-sm"
          style={{ left: played }}
        />
      </div>
      <input
        type="range"
        aria-label="播放进度"
        aria-valuetext={clock(time) + " / " + clock(duration)}
        min="0"
        max={duration}
        step="0.1"
        value={time}
        disabled={!duration}
        className="absolute inset-0 size-full cursor-pointer touch-none opacity-0"
        onChange={(e) => seek(e.target.valueAsNumber)}
        onPointerMove={point}
        onPointerDown={point}
        onPointerUp={(e) => {
          if (e.pointerType !== "mouse") setPreview(null);
        }}
        onPointerLeave={() => setPreview(null)}
        onPointerCancel={() => setPreview(null)}
      />
    </div>
  );
}

export default function ArchiveVideo({
  item,
  full = false,
  onExpand,
  suspended = false,
  playback,
}) {
  const src = localMedia(item.url);
  if (!src) return <span>媒体尚未保存</span>;
  return (
    <Player key={src} {...{ src, item, full, onExpand, suspended, playback }} />
  );
}

function Player({ src, item, full, onExpand, suspended, playback }) {
  const box = useRef(null);
  const video = useRef(null);
  const timer = useRef(null);
  const pausedByUser = useRef(false);
  const [time, setTime] = useState(0);
  const [duration, setDuration] = useState(Number(item.duration) || 0);
  const [ratio, setRatio] = useState(
    item.width > 0 && item.height > 0 ? item.width / item.height : 16 / 9,
  );
  const [buffered, setBuffered] = useState([]);
  const [volume, setVolume] = useState(1);
  const [muted, setMuted] = useState(true);
  const [playing, setPlaying] = useState(false);
  const [visible, setVisible] = useState(false);
  const [settings, setSettings] = useState(false);
  const [rate, setRate] = useState(1);
  const [fullscreen, setFullscreen] = useState(false);
  const [pip, setPip] = useState(null);
  const [failed, setFailed] = useState(false);
  const silent = muted || !volume;
  const controls = visible || settings;
  const expanded = full || fullscreen;

  function reveal() {
    setVisible(true);
    clearTimeout(timer.current);
    timer.current = setTimeout(() => setVisible(false), 2300);
  }

  // Layout cleanup runs before React removes the old video or pauses it for
  // the viewer. Consume a handoff only in the opposite view of this exact URL.
  useLayoutEffect(() => {
    if (suspended) return;
    const v = video.current;
    const previous = playback?.current;
    const saved =
      previous?.src === src && previous.full !== full ? previous : null;
    if (playback) playback.current = null;
    function restorePosition() {
      v.currentTime = saved.time;
      v.playbackRate = saved.rate;
      choosePlayer();
    }
    if (saved) {
      pausedByUser.current = saved.paused;
      v.muted = saved.muted;
      v.volume = saved.volume;
      setMuted(saved.muted);
      setVolume(saved.volume);
      setTime(saved.time);
      setRate(saved.rate);
      if (v.readyState) restorePosition();
      else
        v.addEventListener("loadedmetadata", restorePosition, { once: true });
    }
    const stop = observe(v, full, pausedByUser, saved && !saved.paused);
    return () => {
      v.removeEventListener("loadedmetadata", restorePosition);
      if (playback) {
        playback.current =
          saved && !v.readyState
            ? { ...saved, full }
            : {
                src,
                full,
                time: v.currentTime,
                paused: v.paused && !players.get(v).resume,
                rate: v.playbackRate,
                muted: v.muted,
                volume: v.volume,
              };
      }
      stop();
    };
  }, [suspended, full, src, playback]);

  useEffect(() => {
    const v = video.current;
    const updateFull = () =>
      setFullscreen(document.fullscreenElement === box.current);
    const updatePip = () => {
      setPip(document.pictureInPictureElement === v);
      choosePlayer();
    };
    if (document.pictureInPictureEnabled && v.requestPictureInPicture) {
      setPip(false);
      v.addEventListener("enterpictureinpicture", updatePip);
      v.addEventListener("leavepictureinpicture", updatePip);
    }
    document.addEventListener("fullscreenchange", updateFull);
    return () => {
      clearTimeout(timer.current);
      document.removeEventListener("fullscreenchange", updateFull);
      v.removeEventListener("enterpictureinpicture", updatePip);
      v.removeEventListener("leavepictureinpicture", updatePip);
    };
  }, []);

  function toggle() {
    const v = video.current;
    const state = players.get(v);
    if (!state) return;
    state.resume = false;
    state.paused = !v.paused;
    if (v.paused) play(v, true);
    else v.pause();
    reveal();
  }

  function mute() {
    const v = video.current;
    if (!v.volume) v.volume = 1;
    v.muted = !silent;
  }

  function seek(seconds) {
    if (!duration) return;
    const next = clamp(seconds, duration);
    setTime(next);
    video.current.currentTime = next;
  }

  function changeVolume(value) {
    video.current.volume = clamp(value);
    video.current.muted = value <= 0;
  }

  async function display(mode) {
    const v = video.current;
    try {
      if (mode === "pip") {
        if (pip) await document.exitPictureInPicture();
        else await v.requestPictureInPicture();
      } else if (fullscreen) await document.exitFullscreen();
      else if (document.fullscreenEnabled)
        await box.current.requestFullscreen();
      else if (v.webkitEnterFullscreen) v.webkitEnterFullscreen();
      else onExpand?.();
    } catch {
      if (mode === "pip") setPip(null);
      else onExpand?.();
    }
  }

  function keys(e) {
    if (e.ctrlKey || e.metaKey || e.altKey) return;
    if (e.target.tagName === "INPUT") {
      e.stopPropagation();
      return;
    }
    const key = e.key.toLowerCase();
    if ((key === " " || key === "enter") && e.target.tagName === "BUTTON")
      return;
    const shortcuts = {
      " ": toggle,
      k: toggle,
      m: mute,
      f: () => display("full"),
      arrowleft: () => seek(video.current.currentTime - 5),
      arrowright: () => seek(video.current.currentTime + 5),
      arrowup: () => changeVolume(volume + 0.1),
      arrowdown: () => changeVolume(volume - 0.1),
      escape: settings ? () => setSettings(false) : null,
    };
    if (!Object.hasOwn(shortcuts, key) || !shortcuts[key]) return;
    e.stopPropagation();
    e.preventDefault();
    reveal();
    shortcuts[key]();
  }

  return (
    <div
      ref={box}
      role="group"
      aria-label="视频播放器"
      tabIndex={0}
      className={
        "@container relative isolate min-h-0 w-full cursor-default overflow-hidden bg-black text-white select-none focus-visible:-outline-offset-2 " +
        (expanded ? "h-full" : "max-h-[508px] justify-self-start rounded-2xl")
      }
      style={
        expanded
          ? undefined
          : {
              aspectRatio: ratio,
              width: "min(100%, " + Math.max(232, ratio * 508) + "px)",
            }
      }
      onClick={(e) => e.stopPropagation()}
      onKeyDown={keys}
      onPointerMove={reveal}
      onPointerDown={reveal}
      onPointerLeave={(e) => {
        if (e.pointerType === "mouse") setVisible(false);
      }}
      onFocus={reveal}
      onBlur={(e) => {
        if (!e.currentTarget.contains(e.relatedTarget)) setSettings(false);
      }}
    >
      <video
        ref={video}
        src={src}
        muted={muted}
        playsInline
        preload={full ? "metadata" : "none"}
        aria-label={item.alt || "归档视频"}
        className="absolute inset-0 size-full cursor-pointer object-contain"
        onClick={() => (settings ? setSettings(false) : toggle())}
        onLoadedMetadata={({ currentTarget: v }) => {
          if (v.videoHeight) setRatio(v.videoWidth / v.videoHeight);
          if (Number.isFinite(v.duration)) setDuration(v.duration);
        }}
        onTimeUpdate={(e) => setTime(e.currentTarget.currentTime)}
        onProgress={({ currentTarget: v }) => {
          const spans = v.buffered;
          setBuffered(
            Array.from({ length: spans.length }, (_, i) => [
              spans.start(i),
              spans.end(i),
            ]),
          );
        }}
        onVolumeChange={({ currentTarget: v }) => {
          setVolume(v.volume);
          setMuted(v.muted);
        }}
        onPlay={() => {
          setPlaying(true);
          reveal();
        }}
        onPause={() => setPlaying(false)}
        onError={() => setFailed(true)}
      />
      {failed ? (
        <div className="absolute inset-0 grid place-content-center gap-2 text-center text-sm">
          媒体读取失败
          <button
            type="button"
            className="underline"
            onClick={() => {
              setFailed(false);
              video.current.load();
              toggle();
            }}
          >
            重试
          </button>
        </div>
      ) : (
        <>
          {!playing && !settings && (
            <button
              type="button"
              aria-label="播放视频"
              className="absolute top-1/2 left-1/2 z-10 grid size-[60px] -translate-x-1/2 -translate-y-1/2 place-items-center rounded-full border-[3px] border-white bg-accent shadow-sm hover:bg-link"
              onClick={toggle}
            >
              <Icon icon="lucide:play" fill="currentColor" size={26} />
            </button>
          )}
          {!controls && duration > 0 && (
            <span className="pointer-events-none absolute bottom-2 left-2 rounded bg-black/70 px-1.5 py-0.5 text-[13px] font-medium tabular-nums">
              {clock(Math.max(0, duration - time))}
            </span>
          )}
          <div
            className={
              "absolute inset-x-0 bottom-0 bg-gradient-to-t from-black/80 to-transparent px-1 pt-4 pb-1 transition-opacity duration-150 motion-reduce:transition-none has-focus-visible:pointer-events-auto has-focus-visible:opacity-100 " +
              (controls ? "opacity-100" : "pointer-events-none opacity-0")
            }
            onClick={(e) => {
              if (e.target === e.currentTarget) toggle();
            }}
            onTouchStart={(e) => e.stopPropagation()}
            onTouchEnd={(e) => e.stopPropagation()}
          >
            <Progress {...{ time, duration, buffered, seek }} />
            <div className="flex items-center">
              <Control
                label={playing ? "暂停" : "播放"}
                icon={playing ? "pause" : "play"}
                filled
                onClick={toggle}
              />
              <span className="mr-auto text-[12px] font-medium whitespace-nowrap tabular-nums">
                <span className="@max-[265px]:hidden">{clock(time)} / </span>
                {clock(duration)}
              </span>
              <div className="group/volume relative">
                <Control
                  label={silent ? "取消静音" : "静音"}
                  icon={
                    silent ? "volume-x" : volume < 0.5 ? "volume-1" : "volume-2"
                  }
                  onClick={mute}
                />
                <div className="absolute bottom-full left-1/2 hidden -translate-x-1/2 rounded-xl bg-black/80 p-2 group-hover/volume:flex group-focus-within/volume:flex">
                  <input
                    type="range"
                    aria-label="音量"
                    min="0"
                    max="1"
                    step="0.05"
                    value={muted ? 0 : volume}
                    className="h-20 w-4 cursor-pointer touch-none accent-white [direction:rtl] [writing-mode:vertical-lr]"
                    onChange={(e) => changeVolume(e.target.valueAsNumber)}
                  />
                </div>
              </div>
              <Control
                label="播放设置"
                icon="settings"
                aria-expanded={settings}
                onClick={() => setSettings(!settings)}
              />
              {pip !== null && (
                <Control
                  label={pip ? "退出画中画" : "画中画"}
                  icon="picture-in-picture-2"
                  onClick={() => display("pip")}
                />
              )}
              {onExpand && !fullscreen && (
                <Control
                  label="展开视频"
                  icon="expand"
                  onClick={() => onExpand()}
                />
              )}
              <Control
                label={fullscreen ? "退出全屏" : "全屏"}
                icon={fullscreen ? "minimize" : "maximize"}
                onClick={() => display("full")}
              />
            </div>
            {settings && (
              <div
                role="group"
                aria-label="播放速度"
                className="absolute right-2 bottom-10 grid w-52 max-w-[95%] grid-cols-4 gap-1 rounded-xl bg-black/90 p-2 text-[13px] shadow-xl"
              >
                <span className="grid place-items-center font-semibold">
                  倍速
                </span>
                {speeds.map((speed) => (
                  <button
                    type="button"
                    key={speed}
                    aria-label={speed + " 倍速"}
                    aria-pressed={rate === speed}
                    className="min-h-8 rounded-lg hover:bg-white/20 aria-pressed:bg-white aria-pressed:text-black"
                    onClick={() => {
                      video.current.playbackRate = speed;
                      setRate(speed);
                      box.current.focus({ preventScroll: true });
                      setSettings(false);
                    }}
                  >
                    {speed}×
                  </button>
                ))}
              </div>
            )}
          </div>
        </>
      )}
    </div>
  );
}
