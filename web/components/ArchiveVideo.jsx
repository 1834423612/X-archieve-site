"use client";

import { useEffect, useLayoutEffect, useRef, useState } from "react";
import { enterView } from "./reading-position";
import { localMedia } from "./client";
import { mediaStatusLabel, previewErrorLabel } from "./useMediaAvailability";
import {
  rememberMuted,
  speeds,
  viewerMuted,
  viewerSpeed,
} from "./viewerPreferences";
import useVideoTap from "./useVideoTap";
import { useHoldSpeed } from "./useHoldSpeed";
import VideoSettings from "./VideoSettings";
import Icon from "./Icon";
import { mediaSurface } from "./mediaSurface";

const clamp = (n, max = 1) => Math.min(max, Math.max(0, n));
const percent = (n) => clamp(n) * 100 + "%";
const motion = "(prefers-reduced-motion: reduce)";
// Deliberately document-local. sessionStorage would also survive a reload.
let feedMuted;

function clock(seconds, padded = false) {
  const s = Math.floor(seconds || 0);
  const mm = Math.floor(s / 60) % 60;
  const two = (n) => String(n).padStart(2, "0");
  return (
    (s >= 3600 ? Math.floor(s / 3600) + ":" + two(mm) : padded ? two(mm) : mm) +
    ":" +
    two(s % 60)
  );
}

// A single observer arbitrates playback for the feed and the open viewer.
const players = new Map();
let observer, dialogs, active, reducedMotion;

function autoplayEnabled() {
  return (
    document.documentElement.dataset.autoplay !== "0" && !reducedMotion.matches
  );
}

function play(video, manual = false) {
  if (active !== video) active?.pause();
  active = video;
  if (!video) return;
  const state = players.get(video);
  state.manual = manual;
  // Let the media element wrap without requesting playback again on ended.
  // A manual pause or losing the viewport must always win over replay.
  video.loop = autoplayEnabled();
  const expanded = state.full || document.fullscreenElement?.contains(video);
  if (!expanded && (!manual || feedMuted !== undefined)) {
    video.muted = feedMuted ?? true;
    if (!video.muted && !video.volume) video.volume = 1;
  }
  video.play().catch((error) => {
    if (players.get(video) !== state || active !== video || state.paused)
      return;
    // Some browsers require another user gesture for each audible video.
    // Fall back for this element only, without changing the saved choice.
    if (!video.muted && error.name === "NotAllowedError") {
      video.muted = true;
      video.play().catch(() => players.get(video)?.ready());
    } else state.ready();
  });
}

function choosePlayer() {
  if (document.pictureInPictureElement || !players.size) return;
  const modal = document.querySelector("dialog:modal");
  const fullscreen = document.fullscreenElement;
  const allowAuto = autoplayEnabled();
  if (active && active.loop !== allowAuto) active.loop = allowAuto;
  let next;
  let best = 0;
  if (!document.hidden) {
    for (const [video, item] of players) {
      if (modal && !modal.contains(video)) continue;
      if (fullscreen && !fullscreen.contains(video)) continue;
      if (item.ratio < 0.5 || video.error) continue;
      const continuing = item.manual && video === active;
      if (!allowAuto && !continuing && !item.resume) continue;
      const score =
        item.ratio + (item.full ? 2 : 0) + (item.resume || continuing ? 1 : 0);
      // During a horizontal swipe another row can briefly become the only
      // fully visible player. Return to the leading visible row after snapping.
      if (
        score > best ||
        (score === best &&
          next &&
          video.getBoundingClientRect().top < next.getBoundingClientRect().top)
      ) {
        next = video;
        best = score;
      }
    }
  }
  if (next === active) return;
  const item = players.get(next);
  if (item?.resume) {
    // Preserve the position when a player returns from the viewer.
    if (!next.readyState) return play(null);
    item.resume = false;
    return play(next, true);
  }
  play(item?.paused ? null : next);
}

function observe(video, full, preference, resume, ready) {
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
        // Wait for the first visibility decision before painting a play button.
        // play() flips paused synchronously, before React receives "play".
        for (const { target } of changes) {
          if (target.paused) players.get(target)?.ready();
        }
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
    dialogs.observe(document.documentElement, {
      attributes: true,
      attributeFilter: ["data-autoplay"],
    });
    reducedMotion = matchMedia(motion);
    reducedMotion.addEventListener("change", choosePlayer);
    document.addEventListener("visibilitychange", choosePlayer);
    document.addEventListener("fullscreenchange", choosePlayer);
  }
  players.set(video, {
    ratio: 0,
    full,
    paused: preference.current,
    resume,
    ready,
  });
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
      reducedMotion.removeEventListener("change", choosePlayer);
      document.removeEventListener("visibilitychange", choosePlayer);
      document.removeEventListener("fullscreenchange", choosePlayer);
    }
  };
}

function Control({
  label,
  icon,
  filled,
  shortcut,
  className = "",
  children,
  ...props
}) {
  return (
    <button
      type="button"
      className={
        "relative grid size-9 shrink-0 place-items-center rounded-full hover:bg-white/15 active:bg-white/25 focus-visible:bg-white/20 focus-visible:-outline-offset-2 focus-visible:outline-white motion-safe:transition-[background-color,scale] motion-safe:duration-150 motion-safe:active:scale-95 @max-[234px]:size-8 @min-[650px]:size-10 " +
        className
      }
      aria-label={label}
      aria-keyshortcuts={shortcut}
      title={shortcut ? label + " (" + shortcut + ")" : label}
      {...props}
    >
      {children ?? (
        <Icon
          icon={"lucide:" + icon}
          size={icon === "settings" ? 17 : 18}
          className={
            "drop-shadow-sm @min-[650px]:size-[22px] " +
            (filled ? "[&_path]:fill-current [&_rect]:fill-current" : "")
          }
        />
      )}
    </button>
  );
}

function Progress({ time, duration, buffered, seek, scrub, expanded, scrubbing }) {
  const drag = useRef(null);
  const [preview, setPreview] = useState(null);
  const played = duration ? percent(time / duration) : "0%";
  function point(e) {
    const box = e.currentTarget.getBoundingClientRect();
    return clamp((e.clientX - box.left) / box.width);
  }
  function move(e) {
    if (drag.current !== null && drag.current !== e.pointerId) return;
    const fraction = point(e);
    setPreview(fraction);
    if (drag.current !== null) scrub(fraction * duration);
  }
  function cancel(e) {
    if (drag.current !== e.pointerId) return;
    drag.current = null;
    scrub(null);
    setPreview(null);
  }
  return (
    <div
      className={
        "group/seek relative z-10 flex items-center rounded-md has-focus-visible:outline-2 has-focus-visible:outline-white " +
        (expanded ? "-mb-1 h-6" : "-mb-0.5 h-8 @max-[245px]:h-6")
      }
    >
      {preview !== null && duration > 0 && (
        <span
          role="tooltip"
          className={expanded && scrubbing
            ? "pointer-events-none absolute bottom-[clamp(32px,9dvh,108px)] left-1/2 z-10 -translate-x-1/2 text-[22px] font-semibold whitespace-nowrap tabular-nums drop-shadow-md"
            : "pointer-events-none absolute bottom-full z-10 -translate-x-1/2 rounded-md bg-black/85 px-2 py-1 text-xs leading-4 font-semibold tabular-nums shadow-sm"}
          style={expanded && scrubbing ? undefined : { left: "clamp(30px, " + percent(preview) + ", 100% - 30px)" }}
        >
          {clock(duration * preview)}{expanded && scrubbing && " / " + clock(duration)}
        </span>
      )}
      <div
        className={
          "relative w-full origin-center rounded-full motion-safe:transition-[height,transform] motion-safe:duration-150 " +
          (expanded && scrubbing ? "h-3 bg-white/25" : "h-[5px] scale-y-[.6] " +
          (expanded
            ? "bg-white/20 pointer-fine:group-hover/seek:scale-y-100 group-has-focus-visible/seek:scale-y-100"
            : "bg-white/30 group-hover/seek:scale-y-100 group-focus-within/seek:scale-y-100"))
        }
      >
        {duration > 0 &&
          buffered.map(([start, end]) => (
            <span
              key={start}
              className={
                "absolute h-full rounded-full " +
                (expanded ? "bg-white/10" : "bg-white/40")
              }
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
      </div>
      <span
        data-seek-thumb
        className={
          "absolute top-1/2 size-3 -translate-x-1/2 -translate-y-1/2 rounded-full bg-white shadow-sm motion-safe:transition-[opacity,scale] motion-safe:duration-150 " +
          (expanded
            ? "opacity-0 group-active/seek:opacity-100 group-has-focus-visible/seek:opacity-100 pointer-fine:group-hover/seek:opacity-100"
            : "pointer-fine:scale-75 pointer-fine:opacity-0 group-hover/seek:scale-100 group-hover/seek:opacity-100 group-focus-within/seek:scale-100 group-focus-within/seek:opacity-100")
        }
        style={{ left: played }}
      />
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
        onChange={(e) => {
          if (drag.current === null) seek(e.target.valueAsNumber);
        }}
        onKeyDown={(e) => {
          const next = {
            ArrowRight: time + 5,
            ArrowLeft: time - 5,
            Home: 0,
            End: duration,
          };
          if (!Object.hasOwn(next, e.key)) return;
          e.preventDefault();
          seek(next[e.key]);
        }}
        onPointerMove={move}
        onPointerDown={(e) => {
          if (!e.isPrimary || e.button !== 0 || drag.current !== null) return;
          // The visible thumb spans the entire rail, unlike the browser's
          // inset range thumb. Match the pointer and only seek on release.
          e.preventDefault();
          e.currentTarget.setPointerCapture(e.pointerId);
          e.currentTarget.focus({ preventScroll: true });
          drag.current = e.pointerId;
          move(e);
        }}
        onPointerUp={(e) => {
          if (drag.current !== e.pointerId) return;
          drag.current = null;
          scrub(null);
          seek(duration * point(e));
          if (e.pointerType !== "mouse" || !e.currentTarget.matches(":hover"))
            setPreview(null);
        }}
        onPointerLeave={() => {
          if (drag.current === null) setPreview(null);
        }}
        onPointerCancel={cancel}
        onLostPointerCapture={cancel}
      />
    </div>
  );
}

export default function ArchiveVideo({
  item,
  viewer,
  onExpand,
  suspended = false,
  compact = false,
  playback,
}) {
  const src = localMedia(item.url);
  if (!src) {
    const pending = ["queued", "downloading", "retrying"].includes(item.status);
    return (
      <span className="flex items-center gap-2 rounded-2xl border border-line bg-surface px-3 py-3 text-sm text-secondary">
        <span className={pending ? "text-secondary" : "text-danger"}>
          <Icon icon={pending ? "lucide:clock" : "lucide:circle-alert"} size={18} />
        </span>
        {mediaStatusLabel(item)}
      </span>
    );
  }
  return (
    <Player
      key={src}
      {...{ src, item, viewer, compact, onExpand, suspended, playback }}
    />
  );
}

function Player({ src, item, viewer, compact, onExpand, suspended, playback }) {
  const full = !!viewer;
  const box = useRef(null);
  const video = useRef(null);
  const timer = useRef(null);
  const pointer = useRef("");
  const touch = useRef(null);
  const adjusting = useRef(false);
  const pausedByUser = useRef(false);
  const waiting = useRef(null);
  const [buffering, setBuffering] = useState(false);
  const [notice, setNotice] = useState("");
  const [ended, setEnded] = useState(false);
  const [time, setTime] = useState(0);
  const [previewTime, scrub] = useState(null);
  const [duration, setDuration] = useState(Number(item.duration) || 0);
  const [ratio, setRatio] = useState(
    item.width > 0 && item.height > 0 ? item.width / item.height : 16 / 9,
  );
  const [buffered, setBuffered] = useState([]);
  const [volume, setVolume] = useState(1);
  const [muted, setMuted] = useState(true);
  const [playing, setPlaying] = useState(false);
  const [ready, setReady] = useState(false);
  const [held, setHeld] = useState(false);
  const [visible, setVisible] = useState(false);
  const [localSettings, setLocalSettings] = useState(false);
  const settings = viewer?.settings ?? localSettings;
  const setSettings = viewer?.setSettings ?? setLocalSettings;
  const [rate, setRate] = useState(1);
  const [fullscreen, setFullscreen] = useState(false);
  const [pip, setPip] = useState(null);
  const [failed, setFailed] = useState(false);
  const silent = muted || !volume;
  const expanded = full || fullscreen;
  const controls = full
    ? !viewer.hidden
    : fullscreen
      ? visible
      : visible || settings || held || previewTime !== null;
  const { tap, cancelTap, feedback } = useVideoTap(
    video,
    expanded,
    () =>
      full
        ? viewer.setHidden((value) => !value)
        : setVisible((value) => !value),
    seek,
  );
  const holdSpeed = useHoldSpeed(video, expanded, cancelTap);
  const split = !!viewer?.split && !fullscreen;
  const scrubbing = previewTime !== null && expanded;
  const displayTime = previewTime ?? time;
  const remaining = Math.max(
    playing ? 1 : 0,
    Math.ceil(duration - displayTime),
  );

  function hide() {
    clearTimeout(timer.current);
    setVisible(false);
    setNotice("");
  }

  function reveal() {
    if (expanded) {
      clearTimeout(timer.current);
      timer.current = setTimeout(() => setNotice(""), 2500);
      if (full) viewer.setHidden(false);
      else setVisible(true);
      return;
    }
    setVisible(true);
    clearTimeout(timer.current);
    timer.current = setTimeout(() => {
      if (
        !adjusting.current &&
        (pointer.current !== "mouse" ||
          !box.current?.querySelector("[data-controls]:hover"))
      )
        setVisible(false);
      setNotice("");
    }, 2500);
  }

  function bufferingState(pending) {
    clearTimeout(waiting.current);
    if (!pending) {
      setBuffering(false);
      return;
    }
    // A normal seek often causes a brief wait. Avoid flashing the spinner.
    waiting.current = setTimeout(() => {
      if (!video.current?.paused) setBuffering(true);
    }, 600);
  }

  // A handoff belongs to this clip and this viewer session. A swipe back to
  // an earlier slide is also a handoff, even if both players are full size.
  useLayoutEffect(() => {
    if (suspended) return;
    const v = video.current;
    const memory = !full && playback ? enterView().fields : null;
    const key = "clip-" + src;
    const previous = playback?.current ?? memory?.get(key);
    const saved = previous?.src === src ? previous : null;
    if (playback) playback.current = null;
    const initialRate = full ? viewerSpeed(saved?.rate ?? 1) : saved?.rate ?? 1;
    function restorePosition() {
      v.currentTime = Number.isFinite(v.duration)
        ? clamp(saved.time, v.duration)
        : saved.time;
      v.playbackRate = initialRate;
      choosePlayer();
    }
    const initialMute = saved?.muted ?? true;
    v.muted = full ? viewerMuted(initialMute) : (feedMuted ?? initialMute);
    v.defaultPlaybackRate = v.playbackRate = initialRate;
    setRate(initialRate);
    v.volume = saved && (v.muted || saved.volume) ? saved.volume : 1;
    setMuted(v.muted);
    setVolume(v.volume);
    if (saved) {
      pausedByUser.current = saved.paused;
      setHeld(saved.paused);
      setTime(saved.time);
      if (v.readyState) restorePosition();
      else
        v.addEventListener("loadedmetadata", restorePosition, { once: true });
    }
    const stop = observe(v, full, pausedByUser, saved?.playing, () =>
      setReady(true),
    );
    return () => {
      v.removeEventListener("loadedmetadata", restorePosition);
      if (playback) {
        const state = players.get(v);
        // The browser also pauses unseen siblings. Only a deliberate pause
        // should keep a new slide from following the autoplay preference.
        playback.current =
          saved && !v.readyState
            ? saved
            : {
                src,
                time: v.currentTime,
                paused: state.paused || v.ended,
                playing: !v.paused || !!state.resume,
                rate: v.playbackRate,
                // Resuming a muted feed must never start playing it aloud.
                muted: v.muted || (full && initialMute),
                volume: v.volume,
              };
        // The feed owns sound. A position snapshot cannot opt in to audio.
        if (memory && playback.current.time > 0)
          memory.set(key, { ...playback.current, muted: true, playing: false });
      }
      stop();
    };
  }, [suspended, full, src, playback]);

  useEffect(() => {
    const v = video.current;
    let inlineMuted;
    const updateFull = () => {
      const entered = document.fullscreenElement === box.current;
      setFullscreen(entered);
      if (!entered) {
        if (inlineMuted !== undefined) {
          v.muted = feedMuted ?? inlineMuted;
          inlineMuted = undefined;
          setLocalSettings(false);
          setVisible(false);
        }
        return;
      }
      clearTimeout(timer.current);
      setVisible(true);
      if (!full) {
        inlineMuted = v.muted;
        v.muted = viewerMuted(v.muted);
        v.playbackRate = viewerSpeed(v.playbackRate);
        if (!v.muted && !v.volume) v.volume = 1;
      }
    };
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
      clearTimeout(waiting.current);
      document.removeEventListener("fullscreenchange", updateFull);
      v.removeEventListener("enterpictureinpicture", updatePip);
      v.removeEventListener("leavepictureinpicture", updatePip);
    };
  }, [full]);

  function toggle() {
    const v = video.current;
    const state = players.get(v);
    if (!state) return;
    state.resume = false;
    state.paused = !v.paused;
    setHeld(state.paused);
    if (v.paused) play(v, true);
    else v.pause();
    reveal();
  }

  function pressSurface(event) {
    if (settings) {
      setSettings(false);
      reveal();
      return;
    }
    if (expanded) {
      if (!touch.current?.moved) tap(event);
      return;
    }
    const type = event.nativeEvent.pointerType || pointer.current;
    if (type === "touch" || type === "pen") {
      // Decide on a completed tap, never on pointerdown during a scroll/swipe.
      if (touch.current?.moved) return;
      if (onExpand) return onExpand();
      if (!video.current.paused) {
        if (controls) {
          setHeld(false);
          hide();
        } else reveal();
        return;
      }
    }
    toggle();
  }

  function mute() {
    const v = video.current;
    if (!v.volume) v.volume = 1;
    v.muted = !silent;
    if (expanded) rememberMuted(v.muted);
    else feedMuted = v.muted;
  }

  function seek(seconds) {
    if (!duration) return false;
    const next = clamp(seconds, duration);
    setTime(next);
    video.current.currentTime = next;
    return true;
  }

  function changeVolume(value) {
    video.current.volume = clamp(value);
    video.current.muted = value <= 0;
    if (expanded) rememberMuted(video.current.muted);
    else if (feedMuted !== undefined) feedMuted = video.current.muted;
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
      else if (onExpand) onExpand();
      else {
        setNotice("此浏览器不支持视频全屏");
        reveal();
      }
    } catch {
      if (mode === "full" && !fullscreen && onExpand) return onExpand();
      setNotice(mode === "pip" ? "当前无法切换画中画" : "当前无法切换全屏");
      reveal();
    }
  }

  function keys(e) {
    if (e.ctrlKey || e.metaKey || e.altKey) return;
    const key = e.key.toLowerCase();
    if (
      e.target.tagName === "INPUT" &&
      (key.startsWith("arrow") || ["home", "end"].includes(key))
    ) {
      e.stopPropagation();
      return;
    }
    if ((key === " " || key === "enter") && e.target.tagName === "BUTTON")
      return;
    const shortcuts = {
      " ": toggle,
      k: toggle,
      m: mute,
      f: () => display("full"),
      p: pip !== null ? () => display("pip") : null,
      j: () => seek(video.current.currentTime - 10),
      l: () => seek(video.current.currentTime + 10),
      home: () => seek(0),
      end: () => seek(duration),
      arrowleft: () => seek(video.current.currentTime - 5),
      arrowright: () => seek(video.current.currentTime + 5),
      arrowup: () => changeVolume(volume + 0.1),
      arrowdown: () => changeVolume(volume - 0.1),
      escape: settings
        ? () => {
            box.current
              .querySelector("[data-settings]")
              ?.focus({ preventScroll: true });
            setSettings(false);
          }
        : null,
    };
    if (!Object.hasOwn(shortcuts, key) || !shortcuts[key]) return;
    e.stopPropagation();
    e.preventDefault();
    reveal();
    if (!e.repeat || key.startsWith("arrow") || key === "j" || key === "l")
      shortcuts[key]();
  }

  return (
    <div
      {...mediaSurface}
      ref={box}
      role="group"
      aria-label="视频播放器"
      data-scrubbing={scrubbing || undefined}
      data-video-split={split || undefined}
      tabIndex={0}
      className={
        "@container relative isolate min-h-0 w-full cursor-default overflow-hidden bg-black text-white select-none [-webkit-touch-callout:none] focus-visible:-outline-offset-2 " +
        (expanded
          ? "h-full"
          : compact
            ? "h-full rounded-lg"
            : "max-h-[508px] justify-self-start rounded-2xl")
      }
      style={
        expanded || compact
          ? undefined
          : {
              aspectRatio: ratio,
              width: "min(100%, " + Math.max(232, ratio * 508) + "px)",
            }
      }
      onClick={(e) => e.stopPropagation()}
      onKeyDown={keys}
      onPointerMove={(e) => {
        if (e.pointerType !== "mouse" || expanded) {
          const start = touch.current;
          if (
            start &&
            (e.pointerType !== "mouse" || e.buttons) &&
            Math.hypot(e.clientX - start.x, e.clientY - start.y) > 8
          ) {
            start.moved = true;
            cancelTap();
          }
          return;
        }
        pointer.current = "mouse";
        reveal();
      }}
      onPointerDown={(e) => {
        pointer.current = e.pointerType;
        touch.current =
          e.pointerType === "mouse" && !expanded
            ? null
            : {
                x: e.clientX,
                y: e.clientY,
                moved: !e.isPrimary,
              };
        if (e.target.closest("video,[data-preview-mute]")) return;
        if (expanded && settings) return;
        adjusting.current = e.target.tagName === "INPUT";
        if (
          settings &&
          !e.target.closest("[data-settings], [data-rates], video")
        )
          setSettings(false);
        reveal();
      }}
      onLostPointerCapture={() => {
        if (!adjusting.current) return;
        adjusting.current = false;
        reveal();
      }}
      onPointerUp={() => {
        if (!adjusting.current) return;
        adjusting.current = false;
        reveal();
      }}
      onPointerCancel={() => {
        if (touch.current) touch.current.moved = true;
        adjusting.current = false;
        cancelTap();
        if (!expanded) hide();
      }}
      onPointerLeave={(e) => {
        if (!expanded && e.pointerType === "mouse" && !adjusting.current)
          hide();
      }}
      onFocus={(e) => {
        if (e.target.matches(":focus-visible")) reveal();
      }}
      onBlur={(e) => {
        if (!expanded && !e.currentTarget.contains(e.relatedTarget))
          setSettings(false);
      }}
    >
      <video
        ref={video}
        src={src}
        muted={muted}
        playsInline
        controlsList="nodownload"
        draggable={false}
        preload={full && !suspended ? "metadata" : "none"}
        aria-label={item.alt || "归档视频"}
        className={
          "absolute inset-0 size-full cursor-pointer object-contain [-webkit-touch-callout:none] [-webkit-user-drag:none] " +
          (expanded ? "touch-pinch-zoom " : "") +
          (full && !fullscreen && controls && !split && !scrubbing
            ? "max-[899px]:portrait:object-[50%_40%]"
            : "")
        }
        onClick={split ? toggle : pressSurface}
        onLoadedMetadata={({ currentTarget: v }) => {
          if (v.videoHeight) setRatio(v.videoWidth / v.videoHeight);
        }}
        onDurationChange={({ currentTarget: v }) => {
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
        onRateChange={({ currentTarget: v }) => setRate(v.playbackRate)}
        onPlay={({ currentTarget: v }) => {
          // Native fullscreen and picture-in-picture also expose playback controls.
          if (v.paused) return;
          const state = players.get(v);
          if (!state) return v.pause();
          if (active !== v || state.paused) state.manual = true;
          state.paused = false;
          if (active !== v) {
            active?.pause();
            active = v;
          }
          setPlaying(true);
          setReady(true);
          setHeld(false);
          setEnded(false);
        }}
        onPlaying={() => bufferingState(false)}
        onCanPlay={() => bufferingState(false)}
        onWaiting={() => bufferingState(true)}
        onPause={({ currentTarget: v }) => {
          // A quick pause/play or a viewer handoff can leave a stale pause
          // event in the media task queue. Trust the current element.
          if (!v.paused) return;
          bufferingState(false);
          setPlaying(false);
          const state = players.get(v);
          if (state?.paused) return;
          if (
            state &&
            active === v &&
            !v.ended &&
            !v.error &&
            !document.hidden
          ) {
            state.paused = true;
            setHeld(true);
            return;
          }
          if (!expanded) {
            hide();
            setSettings(false);
          }
        }}
        onEnded={() => setEnded(true)}
        onError={() => {
          bufferingState(false);
          setFailed(video.current?.error?.code || -1);
          choosePlayer();
        }}
      />
      {failed ? (
        <div className="absolute inset-0 grid place-content-center gap-2 text-center text-sm">
          {previewErrorLabel(failed)}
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
          {!split && holdSpeed}
          {split && (
            <div data-controls className="absolute right-3 bottom-3 z-10 flex gap-2 [&>button]:size-10 [&>button]:bg-black/70">
              <Control label={silent ? "取消静音" : "静音"} icon={silent ? "volume-x" : "volume-2"} onClick={mute} />
              <Control label={playing ? "暂停" : "播放"} icon={playing ? "pause" : "play"} filled onClick={toggle} />
            </div>
          )}
          {buffering && !settings && (
            <span
              role="status"
              aria-label="正在缓冲"
              className="pointer-events-none absolute inset-0 grid place-items-center"
            >
              <span className="size-10 rounded-full border-[3px] border-white/35 border-t-white motion-safe:animate-spin" />
            </span>
          )}
          {notice && (!expanded || controls) && (
            <span
              role="status"
              className="pointer-events-none absolute inset-x-2 top-1/3 mx-auto w-fit rounded-lg bg-black/80 px-3 py-2 text-center text-xs"
            >
              {notice}
            </span>
          )}
          {expanded && feedback && (
            <span
              key={feedback.time}
              role="status"
              className={
                "pointer-events-none absolute top-1/2 z-10 flex h-12 -translate-y-1/2 items-center gap-2 rounded-full bg-neutral-700/70 px-4 text-[17px] font-semibold tabular-nums backdrop-blur-xl motion-safe:transition-[opacity,scale] motion-safe:duration-150 motion-safe:starting:scale-90 motion-safe:starting:opacity-0 " +
                (feedback.right ? "right-3" : "left-3 flex-row-reverse")
              }
            >
              {(feedback.right ? "+" : "−") + feedback.seconds + "秒"}
              <Icon
                icon={feedback.right ? "lucide:fast-forward" : "lucide:rewind"}
                size={16}
                className="[&_path]:fill-current"
              />
            </span>
          )}
          {!expanded &&
            ready &&
            !playing &&
            !held &&
            !settings &&
            !buffering && (
              <button
                type="button"
                aria-label={ended ? "重新播放" : "播放视频"}
                className="absolute top-1/2 left-1/2 z-10 grid size-12 @max-[252px]:top-[40%] @max-[252px]:size-11 -translate-x-1/2 -translate-y-1/2 place-items-center rounded-full bg-black/60 shadow-sm hover:bg-black/75 active:bg-black/85 motion-safe:transition-[background-color,scale] motion-safe:duration-150 motion-safe:active:scale-95"
                onClick={toggle}
              >
                <Icon
                  icon={ended ? "lucide:rotate-ccw" : "lucide:play"}
                  className={
                    ended ? "" : "translate-x-px [&_path]:fill-current"
                  }
                  size={21}
                />
              </button>
            )}
          {onExpand && !expanded && !settings && (
            <div
              className={
                "absolute top-2 right-2 z-10 rounded-full bg-black/55 has-focus-visible:pointer-events-auto has-focus-visible:opacity-100 motion-safe:transition-opacity motion-safe:duration-150 " +
                (controls ? "opacity-100" : "pointer-events-none opacity-0")
              }
            >
              <Control
                label="展开视频"
                icon="expand"
                onClick={() => onExpand()}
              />
            </div>
          )}
          <div
            data-controls
            hidden={split}
            inert={expanded && (!controls || split)}
            aria-hidden={expanded && !controls}
            data-video-controls={
              expanded ? (controls ? "open" : "hidden") : undefined
            }
            className={
              "peer/controls absolute inset-x-0 bottom-0 motion-safe:transition-opacity motion-safe:duration-150 motion-safe:ease-out " +
              (expanded
                ? "pb-[calc(6px+env(safe-area-inset-bottom))] before:pointer-events-none before:absolute before:inset-x-0 before:bottom-0 before:bg-linear-to-t before:from-black/85 before:via-black/55 before:to-transparent " +
                  (full && !fullscreen
                    ? "before:h-[calc(262px+env(safe-area-inset-bottom))] min-[900px]:before:h-32 [@media(max-height:480px)]:before:h-44 "
                    : "before:h-32 ")
                : "bg-linear-to-t from-black/75 to-transparent px-2 pb-2.5 has-focus-visible:pointer-events-auto has-focus-visible:opacity-100 @min-[650px]:px-3 @min-[650px]:pb-3 ") +
              (controls ? "opacity-100" : "pointer-events-none opacity-0")
            }
            onClick={(e) => {
              if (e.target === e.currentTarget) pressSurface(e);
            }}
            onTouchStart={(e) => e.stopPropagation()}
            onTouchEnd={(e) => e.stopPropagation()}
          >
            <Progress
              time={displayTime}
              {...{ duration, buffered, seek, scrub, expanded, scrubbing }}
            />
            <div
              className={
                "relative flex items-center " +
                (expanded
                  ? "gap-1.5 px-3.5 [&_button]:size-10 max-[349px]:gap-0 max-[349px]:px-1 max-[899px]:[&>span]:text-left"
                  : "")
              }
            >
              <Control
                className="@max-[112px]:hidden"
                shortcut="K"
                label={playing ? "暂停" : "播放"}
                icon={playing ? "pause" : "play"}
                filled
                onClick={toggle}
              />
              <span
                className={
                  "min-w-0 flex-1 truncate pr-1.5 text-right text-sm whitespace-nowrap tabular-nums drop-shadow-sm @max-[234px]:text-xs " +
                  (expanded ? (scrubbing ? "invisible" : "font-normal text-white/70") : "font-medium")
                }
                aria-hidden="true"
              >
                <span
                  data-clock
                  className={
                    expanded ? "@max-[300px]:hidden" : "@max-[340px]:hidden"
                  }
                >
                  {clock(displayTime, !expanded)}
                  <span className={expanded ? "" : "text-white/50"}>
                    {" "}
                    / {clock(duration, !expanded)}
                  </span>
                </span>
                <span
                  data-clock
                  className={
                    expanded
                      ? "hidden @max-[300px]:inline"
                      : "hidden @min-[144px]:@max-[340px]:inline"
                  }
                >
                  {clock(remaining, true)}
                </span>
              </span>
              <div
                className={
                  "group/volume relative @max-[76px]:hidden " +
                  (expanded ? "max-[899px]:order-1" : "")
                }
              >
                <Control
                  shortcut="M"
                  label={silent ? "取消静音" : "静音"}
                  icon={
                    silent ? "volume-x" : volume < 0.5 ? "volume-1" : "volume-2"
                  }
                  onClick={mute}
                />
                <div className="absolute bottom-full left-1/2 z-20 hidden -translate-x-1/2 rounded-full bg-black/85 p-2.5 shadow-lg pointer-fine:group-hover/volume:flex group-has-focus-visible/volume:flex @max-[170px]:!hidden">
                  <input
                    type="range"
                    aria-label="音量"
                    min="0"
                    max="1"
                    step="0.05"
                    value={muted ? 0 : volume}
                    className="h-20 @max-[245px]:h-14 w-4 cursor-pointer touch-none accent-white [direction:rtl] [writing-mode:vertical-lr]"
                    onChange={(e) => changeVolume(e.target.valueAsNumber)}
                  />
                </div>
              </div>
              <Control
                label="播放设置"
                icon="settings"
                data-settings
                className="@max-[214px]:hidden aria-expanded:bg-white/20"
                aria-expanded={settings}
                onClick={() => setSettings(!settings)}
              >
                {expanded ? (
                  <>
                    <span className="text-[19px] font-semibold min-[900px]:hidden">
                      {rate}x
                    </span>
                    <Icon
                      icon="lucide:settings"
                      className="max-[899px]:hidden"
                      size={18}
                    />
                  </>
                ) : null}
              </Control>
              {pip !== null && (
                <Control
                  shortcut="P"
                  className={
                    "@max-[276px]:hidden " +
                    (expanded ? "max-[899px]:order-3" : "")
                  }
                  label={pip ? "退出画中画" : "画中画"}
                  icon="picture-in-picture-2"
                  onClick={() => display("pip")}
                />
              )}
              <Control
                shortcut="F"
                className={
                  expanded ? "max-[899px]:order-2" : "@max-[171px]:hidden"
                }
                label={fullscreen ? "退出全屏" : "全屏"}
                icon={
                  fullscreen
                    ? "minimize-2"
                    : expanded
                      ? "maximize-2"
                      : "maximize"
                }
                onClick={() => display("full")}
              />
            </div>
            {settings && !expanded && (
              <div
                role="group"
                data-rates
                aria-label="播放速度"
                className="absolute right-1.5 bottom-10 z-20 grid w-56 max-w-[95%] grid-cols-4 gap-1 rounded-xl bg-black/90 p-2 text-[13px] tabular-nums shadow-xl ring-1 ring-white/15 @min-[330px]:pointer-coarse:bottom-12 @min-[650px]:bottom-14"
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
                      box.current
                        .querySelector("[data-settings]")
                        ?.focus({ preventScroll: true });
                      setSettings(false);
                    }}
                  >
                    {speed}×
                  </button>
                ))}
              </div>
            )}
          </div>
          {settings && expanded && (
            <VideoSettings
              {...{ video, src, rate, speeds }}
              postHref={viewer?.postHref}
              close={() => setSettings(false)}
            />
          )}
          {!expanded && !controls && !buffering && (
            <>
              {duration > 0 && (playing || (ready && time === 0)) && (
                <span
                  data-preview-time
                  aria-hidden="true"
                  className="pointer-events-none absolute bottom-3 left-3 rounded-md bg-black/65 px-1.5 py-0.5 text-[13px] leading-4 font-bold text-white tabular-nums peer-has-focus-visible/controls:hidden motion-safe:transition-opacity motion-safe:delay-100 motion-safe:duration-100 motion-safe:starting:opacity-0"
                >
                  {clock(remaining)}
                </span>
              )}
              {playing && (
                <button
                  type="button"
                  data-preview-mute
                  tabIndex={-1}
                  aria-label={silent ? "开启声音" : "关闭声音"}
                  className="absolute right-0.5 bottom-0.5 hidden size-11 place-items-center rounded-full pointer-coarse:grid peer-has-focus-visible/controls:hidden"
                  onClick={mute}
                >
                  <span className="grid size-6 place-items-center rounded-full bg-black/65">
                    <Icon
                      icon={silent ? "lucide:volume-x" : "lucide:volume-2"}
                      size={15}
                    />
                  </span>
                </button>
              )}
            </>
          )}
        </>
      )}
    </div>
  );
}
