// Explicit choices in the expanded player outlive a clip and its feed session.
// If storage is unavailable, keep the choice for this tab's lifetime.
const fallback = new Map();

function read(key) {
  if (fallback.has(key)) return fallback.get(key);
  try {
    return localStorage.getItem(key);
  } catch {
    return null;
  }
}

function write(key, value) {
  try {
    localStorage.setItem(key, value);
    fallback.delete(key);
  } catch {
    fallback.set(key, value);
  }
}

const audioKey = "archive.viewer.sound";

export function viewerMuted(initial) {
  const sound = read(audioKey);
  return sound === "on" ? false : sound === "off" ? true : initial;
}

export function rememberMuted(muted) {
  write(audioKey, muted ? "off" : "on");
}
