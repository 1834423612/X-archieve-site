import { forward } from "../../../server/archive-socket.mjs";

export const runtime = "nodejs";
export const dynamic = "force-dynamic";

function proxy(request) {
  return forward(
    request,
    process.env.ARCHIVE_API_SOCKET,
    Boolean(process.env.R2_DIRECT_ORIGIN || process.env.R2_SIGNED_ORIGIN),
  );
}

export {
  proxy as GET,
  proxy as HEAD,
  proxy as POST,
  proxy as PUT,
  proxy as PATCH,
  proxy as DELETE,
  proxy as OPTIONS,
};
