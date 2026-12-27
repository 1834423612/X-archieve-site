// Only exact hostnames are safe to pass to Next's allowedDevOrigins, which
// also supports wildcard patterns. The socket proxy additionally checks the port.
export function tailnetHosts() {
  const hosts = (process.env.ARCHIVE_TAILSCALE_HOSTS || "")
    .split(",")
    .map((entry) => entry.trim().toLowerCase())
    .filter(Boolean);
  for (const host of hosts) {
    if (
      !/^(?:[a-z0-9.-]+|\[[a-f0-9:]+\])$/.test(host) ||
      !URL.canParse("http://" + host) ||
      new URL("http://" + host).hostname !== host
    ) {
      throw new Error("ARCHIVE_TAILSCALE_HOSTS requires exact hostnames without ports");
    }
  }
  return hosts;
}
