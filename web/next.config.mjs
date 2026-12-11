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

export default {
  devIndicators: false,
  poweredByHeader: false,
  async rewrites() {
    return [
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
              "base-uri 'self'; frame-ancestors 'none'; object-src 'none'; img-src 'self' data:; media-src 'self'; font-src 'self'; form-action 'self'",
          },
        ],
      },
    ];
  },
};
