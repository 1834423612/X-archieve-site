"""Plan a ZIP in Python, but let a private Worker read and assemble media in R2.

ZIP entries use STORE + a trailing data descriptor. Ranges are over complete
entries, not just payloads, so even a header/descriptor can straddle two equal
R2 parts. The returned CRCs complete the central directory locally without ever
fetching media to the application host.
"""

import contextlib
import os
import re
import zipfile
from dataclasses import dataclass
from time import monotonic
from uuid import UUID, uuid4

from . import edge_media, export_budget, export_storage
from .export_budget import PackError
from .media import bucket_client
from .portable import EXTENSIONS

PART = 5 * 1024**2
MAX_ENTRIES = 24
ETAG = re.compile(r"[a-f0-9]{32}(?:-[0-9]{1,5})?")


@dataclass
class Step:
    entries: list
    length: int


@dataclass
class Plan:
    steps: list
    headers: list
    offset: int
    usage: export_budget.Usage
    batches: dict


def _check(condition):
    if not condition:
        raise PackError("export_worker_response")


def _entry(bucket, name, row):
    sha = row["object_sha256"]
    key = row["location_key"]
    size = row["size_bytes"]
    ext = name.rsplit(".", 1)[-1]
    tag = (row["provider_etag"] or "").strip('"')
    if (
        row["backend"] != "r2"
        or row["storage_name"] != bucket
        or not re.fullmatch("[a-f0-9]{64}", sha)
        or not re.fullmatch(f"objects/{sha[:2]}/{sha}/[a-f0-9]{{32}}", key)
        or name != f"objects/{sha}.{ext}"
        or (ext not in EXTENSIONS.values() and ext != "bin")
        or (tag and not ETAG.fullmatch(tag))
        or type(size) is not int
        or not 0 < size <= 1024**3
    ):
        raise PackError("export_source")
    return key, ext, size, tag or None


def _batches(steps, pending):
    """One billed Upgrade per small group. Each solo step is one HTTP call.

    Bound even the pessimistic number of R2 operations (including a legacy
    digest) to 48 per connection. Never reconnect mid-batch or replay a POST.
    """
    cap = 1 if os.getenv("ARCHIVE_EXPORT_CHANNEL", "1") == "0" else 10
    batches = {}
    costs = []
    prefix = False
    for step in steps:
        # One write, optional prefix read, one range per record, and at
        # most one new split legacy entry needing a full-object digest.
        costs.append(len(step.entries) + int(prefix) + 2)
        prefix = step.length < PART
    if pending:
        costs.append(3)
    current = used = 0
    for index, cost in enumerate(costs, 1):
        if not current or batches[current] >= cap or used + cost > 48:
            current = index
            batches[current] = used = 0
        batches[current] += 1
        used += cost
    if len(batches) > export_budget.DAY_CALLS:
        raise PackError("export_daily_calls")
    return batches


def plan(bucket, path, refs):
    offset = length = reads = 0
    steps, headers, entries = [], [], []
    for name, row in refs.items():
        key, ext, size, tag = _entry(bucket, name, row)
        info = zipfile.ZipInfo(name)
        info.header_offset = offset
        info.file_size = info.compress_size = size
        info.external_attr = 0o600 << 16
        info.flag_bits = 8
        headers.append(info)
        total = 30 + len(name) + size + 16
        offset += total
        if offset > export_budget.MAX_BYTES:
            raise PackError("export_month_bytes")
        start = 0
        while start < total:
            end = min(total, start + PART - length)
            entries.append([key, ext, size, start, end, tag])
            reads += 1
            length += end - start
            start = end
            if length == PART or len(entries) == MAX_ENTRIES:
                steps.append(Step(entries, length))
                if len(steps) > export_budget.DAY_CALLS * 10:
                    raise PackError("export_daily_calls")
                if length == PART:
                    length = 0
                entries = []
        # A legacy range without either a sealed ETag or R2 checksum
        # may require one additional native full-object digest in the Worker.
        if (
            not tag
            and total > PART
            or not tag
            and info.header_offset // PART != (offset - 1) // PART
        ):
            reads += 1
    if entries:
        steps.append(Step(entries, length))

    # Only central directory records grow. Bound ZIP64 extensions and the
    # end-of-directory records without recompressing any of the metadata.
    with zipfile.ZipFile(path) as z:
        tail = (
            path.stat().st_size
            + sum(46 + len(h.filename) + 12 for h in headers)
            + 12 * len(z.filelist)
            + 98
        )
    pending = int(length > 0)
    regular = max(0, tail - (PART - length if pending else 0))
    batches = _batches(steps, pending)
    writes = 2 + len(steps) + pending * 2 + (regular + PART - 1) // PART
    reads += 1 + sum(s.length < PART for s in steps) + pending
    return Plan(
        steps,
        headers,
        offset,
        export_budget.Usage(offset + tail, len(batches), writes, reads),
        batches,
    )


class _Tail:
    """Seekable view of a metadata file that starts after a remote ZIP prefix."""

    def __init__(self, file, offset):
        self.file = file
        self.offset = offset

    def tell(self):
        return self.file.tell() + self.offset

    def seek(self, pos):
        if pos < self.offset:
            raise PackError("export_worker_response")
        self.file.seek(pos - self.offset)
        return pos

    def write(self, data):
        return self.file.write(data)

    def flush(self):
        self.file.flush()


def _finish_directory(path, layout, crcs):
    _check(len(crcs) == len(layout.headers))
    if not crcs:
        return
    for info, crc in zip(layout.headers, crcs, strict=True):
        info.CRC = crc
    with zipfile.ZipFile(path) as original:
        start, infos = original.start_dir, original.infolist()
        for info in infos:
            info.header_offset += layout.offset
    # Preserve the existing compressed local entries byte-for-byte. Replace
    # only the central directory with a directory for the final object.
    with path.open("r+b") as raw:
        raw.seek(start)
        with zipfile.ZipFile(_Tail(raw, layout.offset), "w") as out:
            out.filelist.extend(layout.headers + infos)
        raw.truncate()
    _check(path.stat().st_size + layout.offset <= layout.usage.bytes)


def _receipt(response, step, part, length, count, stage):
    _check(
        isinstance(response, dict)
        and response.get("step") == step
        and response.get("part") == part
        and response.get("bytes") == length
    )
    crcs = response.get("completed")
    carry = response.get("carry")
    tag = response.get("etag")
    _check(
        isinstance(crcs, list)
        and len(crcs) == count
        and all(type(v) is int and 0 <= v < 2**32 for v in [*crcs, response.get("crc")])
        and (carry is None or (isinstance(carry, str) and ETAG.fullmatch(carry)))
        and isinstance(tag, str)
        and (
            ETAG.fullmatch(tag)
            if stage
            else re.fullmatch(r"[a-zA-Z0-9_+=/.-]{1,512}", tag)
        )
    )


def _part(n, tag):
    return {"PartNumber": n, "ETag": '"' + tag.strip('"') + '"'}


def _send(s3, edge, ticket, layout, path, bucket, key, account_id, validate_lease):
    target = {"Bucket": bucket, "Key": key}
    upload = None
    pieces = set()
    parts, crcs = [], []
    prefix = carry = None
    crc = 0
    last_check = monotonic()

    def check(force=False):
        nonlocal last_check
        if force or monotonic() - last_check > 20:
            validate_lease()
            last_check = monotonic()
        ticket.check()

    def step(n, entries, length, meta=None):
        nonlocal crc, carry, prefix
        stage = meta is None and length < PART
        part = len(parts) + 1
        if stage:
            pieces.add(key + f".piece-{n}")
        check()
        if n in layout.batches:
            edge.start_group(layout.batches[n])
        result = edge.call(
            "pack",
            {
                "key": key,
                "uploadId": upload,
                "step": n,
                "part": part,
                "crc": crc,
                "carry": carry,
                "from": prefix,
                "entries": entries,
                "meta": meta,
                "stage": stage,
            },
        )
        completed = sum(
            end == 30 + len("objects/") + 64 + 1 + len(ext) + size + 16
            for _, ext, size, _, end, _ in entries
        )
        _receipt(result, n, part, length, completed, stage)
        crc, carry = result["crc"], result["carry"]
        crcs.extend(result["completed"])
        tag = result["etag"]
        prefix = [length, tag] if stage else None
        if not stage:
            parts.append(_part(part, tag))

    try:
        check(True)
        upload = s3.create_multipart_upload(
            **target,
            ContentType="application/zip",
            ContentDisposition=export_storage.disposition(account_id),
            CacheControl="private, no-store",
        )["UploadId"]
        for i, block in enumerate(layout.steps, 1):
            step(i, block.entries, block.length)
        _check(not carry and crc == 0)
        _finish_directory(path, layout, crcs)
        size = layout.offset + path.stat().st_size
        _check(size <= layout.usage.bytes)
        with path.open("rb") as data:
            if prefix:
                # Complete the final media part with just enough *metadata*.
                tail = data.read(PART - prefix[0])
                check()
                pieces.add(key + ".meta")
                saved = s3.put_object(
                    Bucket=bucket,
                    Key=key + ".meta",
                    Body=tail,
                    ContentType="application/octet-stream",
                    CacheControl="private, no-store",
                    IfNoneMatch="*",
                )
                tag = saved["ETag"].strip('"')
                _check(ETAG.fullmatch(tag))
                step(len(layout.steps) + 1, [], prefix[0] + len(tail), [len(tail), tag])
            while chunk := data.read(PART):
                check()
                part = len(parts) + 1
                result = s3.upload_part(
                    **target, UploadId=upload, PartNumber=part, Body=chunk
                )
                parts.append(_part(part, result["ETag"]))

        check(True)
        s3.complete_multipart_upload(
            **target, UploadId=upload, MultipartUpload={"Parts": parts}
        )
        upload = None
        check()
        if s3.head_object(**target)["ContentLength"] != size:
            raise PackError("export_storage")
        return bucket, key, size
    except BaseException:
        if upload:
            with contextlib.suppress(*export_storage.STORAGE_ERRORS):
                s3.abort_multipart_upload(**target, UploadId=upload)
        # A lost Complete acknowledgement can leave a final ZIP. Never touch
        # any earlier lease's generation, a media key or another user's package.
        with contextlib.suppress(*export_storage.STORAGE_ERRORS):
            s3.delete_object(**target)
        raise
    finally:
        edge.end_group()
        # The bucket's one-day prefix rule covers a process crash. Delete
        # only keys belonging to this fresh, cryptographically random prefix.
        for piece in pieces:
            with contextlib.suppress(*export_storage.STORAGE_ERRORS):
                s3.delete_object(Bucket=bucket, Key=piece)


def assemble(eid, path, account_id, refs, validate_lease, *, reserve=None):
    bucket = os.getenv("R2_BUCKET")
    if (
        not bucket
        or os.getenv("ARCHIVE_STORAGE") != "r2"
        or not edge_media.configured()
    ):
        raise PackError("export_config")
    key = f"{export_storage.PREFIX}{UUID(str(eid))}/{uuid4().hex}.zip"
    layout = plan(bucket, path, refs)
    validate_lease()
    ticket = (reserve or export_budget.reserve)(layout.usage)
    try:
        with (
            edge_media.Client() as edge,
            contextlib.closing(bucket_client(single_attempt=True)) as s3,
        ):
            return _send(
                s3, edge, ticket, layout, path, bucket, key, account_id, validate_lease
            )
    except PackError:
        raise
    except edge_media.EdgeError as exc:
        code = {
            "edge_pack_source_changed": "export_source",
            "edge_resource_limit": "export_worker_limit",
            "edge_daily_limit": "export_worker_limit",
            "edge_auth": "export_config",
            "edge_wrong_bucket": "export_config",
            "edge_config": "export_config",
        }.get(exc.code, "export_worker")
        raise PackError(code) from exc
    except export_storage.STORAGE_ERRORS as exc:
        raise PackError("export_storage") from exc
