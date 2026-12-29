"""Serve one local or object-store byte stream, including single-range downloads."""

import contextlib

from flask import Response, abort, request
from werkzeug.http import parse_range_header


def serve_bytes(size, content_type, open_stream):
    start, end = 0, size
    status = 200
    headers = {"Accept-Ranges": "bytes"}
    if val := request.headers.get("Range"):
        header = parse_range_header(val)
        pair = header.range_for_length(size) if header else None
        if pair is None:
            return Response(status=416, headers={"Content-Range": f"bytes */{size}"})
        start, end = pair
        status = 206
        headers["Content-Range"] = f"bytes {start}-{end - 1}/{size}"
    headers["Content-Length"] = str(end - start)
    if request.method == "HEAD":
        return Response(status=status, headers=headers, content_type=content_type)
    try:
        stream = open_stream(start, end - 1)
    except FileNotFoundError:
        abort(410)

    def chunks():
        remaining = end - start
        with contextlib.closing(stream):
            while remaining:
                data = stream.read(min(256 * 1024, remaining))
                if not data:
                    break
                remaining -= len(data)
                yield data

    response = Response(
        chunks(), status=status, headers=headers, content_type=content_type
    )
    response.call_on_close(stream.close)
    return response
