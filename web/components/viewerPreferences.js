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

export const speeds = [0.5, 0.75, 1, 1.25, 1.5, 1.75, 2];
const speedKey = "archive.viewer.speed";

export function viewerSpeed(initial) {
  const saved = Number(read(speedKey));
  return speeds.includes(saved) ? saved : initial;
}

export function rememberSpeed(speed) {
  if (speeds.includes(speed)) write(speedKey, String(speed));
}

const audioKey = "archive.viewer.sound";

export function viewerMuted(initial) {
  const sound = read(audioKey);
  return sound === "on" ? false : sound === "off" ? true : initial;
}

export function rememberMuted(muted) {
  write(audioKey, muted ? "off" : "on");
}

const jumpsKey = "archive.viewer.seek";

export function validSeconds(value) {
  const seconds = Number(value);
  return Number.isInteger(seconds) && seconds >= 1 && seconds <= 120;
}

export function jumpSeconds() {
  const pair = read(jumpsKey)?.split(",");
  return pair?.length === 2 && pair.every(validSeconds)
    ? pair.map(Number)
    : [10, 10];
}

// Commit each valid field separately. An empty draft on the other side
// must not discard a change when the sheet closes or the tab reloads.
export function rememberJump(index, value) {
  if (!validSeconds(value)) return;
  const pair = jumpSeconds();
  if (pair[index] === Number(value)) return;
  pair[index] = Number(value);
  write(jumpsKey, pair.join(","));
}
