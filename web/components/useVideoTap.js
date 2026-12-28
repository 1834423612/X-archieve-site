import { useEffect, useRef, useState } from "react";
import { jumpSeconds } from "./viewerPreferences";

const tapWindow = 275;

// Use completed clicks for mouse, pen and touch alike. MediaTrack already
// suppresses the synthetic click that can follow a swipe or a pinch.
export default function useVideoTap(video, expanded, toggle, seek) {
  const pending = useRef(null);
  const dismiss = useRef(null);
  const [feedback, show] = useState(null);

  function cancelTap() {
    clearTimeout(pending.current?.timer);
    pending.current = null;
  }

  useEffect(() => {
    if (!expanded) return;
    const outside = (e) => {
      if (!e.isPrimary || e.target !== video.current) cancelTap();
    };
    document.addEventListener("pointerdown", outside, true);
    document.addEventListener("keydown", cancelTap, true);
    return () => {
      document.removeEventListener("pointerdown", outside, true);
      document.removeEventListener("keydown", cancelTap, true);
      cancelTap();
    };
  }, [expanded, video]);

  useEffect(() => () => clearTimeout(dismiss.current), []);

  function tap(e) {
    const v = video.current;
    if (e.target !== v || !expanded || window.visualViewport?.scale > 1.01)
      return;
    const { clientX: x, clientY: y, timeStamp: time } = e;
    const rect = v.getBoundingClientRect();
    const right = x >= rect.left + rect.width / 2;
    const prev = pending.current;
    cancelTap();
    if (
      prev &&
      time - prev.time <= tapWindow &&
      right === prev.right &&
      Math.hypot(x - prev.x, y - prev.y) <= 48
    ) {
      const seconds = jumpSeconds()[right ? 1 : 0];
      if (!seek(v.currentTime + (right ? seconds : -seconds))) return;
      show({ seconds, right, time });
      clearTimeout(dismiss.current);
      dismiss.current = setTimeout(() => show(null), 700);
      return;
    }
    const timer = setTimeout(() => {
      pending.current = null;
      toggle();
    }, tapWindow);
    pending.current = { x, y, time, right, timer };
  }
  return { tap, cancelTap, feedback };
}
