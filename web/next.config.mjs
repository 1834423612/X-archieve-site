import { isAbsolute } from "node:path";
import { tailnetHosts } from "./server/tailnet.mjs";

const socketPath = process.env.ARCHIVE_API_SOCKET;
if (socketPath && !isAbsolute(socketPath)) {
  throw new Error("ARCHIVE_API_SOCKET must be an absolute path");
}

const origin = new URL(
  process.env.ARCHIVE_API_ORIGIN || "http://127.0.0.1:8810",
);
if (
  !["http:", "https:"].includes(origin.protocol) ||
  origin.pathname !== "/" ||
  origin.search ||
  origin.hash ||
  origin.username ||
  origin.password
) {
  throw new Error("ARCHIVE_API_ORIGIN must be an HTTP(S) origin");
}

const r2Origin = process.env.R2_DIRECT_ORIGIN;
if (r2Origin && !/^https:\/\/[0-9a-f]{32}\.r2\.cloudflarestorage\.com$/.test(r2Origin)) {
  throw new Error("Invalid R2_DIRECT_ORIGIN");
}
const mediaOrigin = (r2Origin || process.env.R2_SIGNED_ORIGIN || "").replace(/\/+$/, "");
if (mediaOrigin && !/^https:\/\/[a-z0-9-]+(?:\.[a-z0-9-]+)+$/.test(mediaOrigin)) {
  throw new Error("R2_SIGNED_ORIGIN must be a lowercase HTTPS origin");
}
const mediaSources = mediaOrigin ? "'self' " + mediaOrigin : "'self'";

export default {
  allowedDevOrigins: socketPath ? tailnetHosts() : [],
  devIndicators: false,
  poweredByHeader: false,
  async rewrites() {
    // External rewrites run before dynamic routes, including the socket handler.
    if (socketPath) return [];
    return [
      ...(mediaOrigin
        ? [{ source: "/api/media/:variant", destination: origin.origin + "/api/media/:variant?signed=1" }]
        : []),
      { source: "/api/:path*", destination: `${origin.origin}/api/:path*` },
    ];
  },
  async headers() {
    return [
      {
        source: "/:path*",
        headers: [
          { key: "X-Content-Type-Options", value: "nosniff" },
          { key: "Referrer-Policy", value: "no-referrer" },
          {
            key: "Content-Security-Policy",
            value:
              "base-uri 'self'; frame-ancestors 'none'; object-src 'none'; img-src " +
              mediaSources + " https://pbs.twimg.com/profile_images/ data:; media-src " + mediaSources + "; font-src 'self'; form-action 'self'",
          },
        ],
      },
    ];
  },
};
