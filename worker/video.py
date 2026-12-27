"""Verify local video and turn selected, finite HLS renditions into an offline MP4."""

import contextlib
import heapq
import io
import math
import os
import re
from collections import deque
from dataclasses import dataclass
from fractions import Fraction

import av
import m3u8

from .video_recovery import VideoValidationError


def no_external_file(*args):
    raise ValueError("Media may not open external resources")


def local_input(stack, path, format_name):
    file = stack.enter_context(path.open("rb"))
    return stack.enter_context(
        av.open(
            file,
            format=format_name,
            io_open=no_external_file,
            container_options={"protocol_whitelist": "pipe", "enable_drefs": "0"},
        )
    )


def check_mp4_boxes(path):
    size = path.stat().st_size
    required = {b"ftyp", b"moov", b"mdat"}
    with path.open("rb") as file:
        while file.tell() < size:
            start = file.tell()
            header = file.read(8)
            if len(header) != 8:
                raise VideoValidationError("video_truncated", "Truncated MP4 header")
            length = int.from_bytes(header[:4], "big")
            if length == 1:
                extended = file.read(8)
                if len(extended) != 8:
                    raise VideoValidationError("video_truncated", "Truncated MP4 box length")
                length = int.from_bytes(extended, "big")
            elif length == 0:
                length = size - start
            if length < file.tell() - start or start + length > size:
                raise VideoValidationError("video_truncated", "Truncated MP4 box")
            required.discard(header[4:])
            file.seek(start + length)
    if required:
        raise VideoValidationError("video_container", "Expected a self-contained MP4")


class _VideoTiming:
    """Match a long presentation interval to a nearby reordered MP4 sample."""

    def __init__(self):
        self.count = self.total = 0
        self.last_pts = None
        self.samples = deque(maxlen=5)
        self.pending = []
        self.reordered = False
        self.complete = True

    def observe(self, pts, duration, gap):
        self.count += 1
        if not duration or duration < 0:
            self.complete = False
        else:
            self.total += duration
            self.samples.append(duration)
        if gap:
            self.reordered = True
            self.pending.append((self.count, pts - self.last_pts))
        self.last_pts = pts
        for index, interval in self.pending.copy():
            if interval in self.samples:
                self.samples.remove(interval)
                self.pending.remove((index, interval))
            elif self.count - index >= 4:
                raise VideoValidationError("video_timeline", "No matching reordered video sample")

    def verify(self, stream):
        if self.reordered and (
            self.pending or not self.complete or not stream.codec_context.has_b_frames
            or stream.frames != self.count or not stream.duration
            or abs(self.total - stream.duration) > 1
        ):
            raise VideoValidationError("video_timeline", "Incomplete reordered video timeline")


def probe_video(path, expected=None, expect_audio=False):
    """Read through the actual video and audio streams, including decoder flush."""
    check_mp4_boxes(path)
    try:
        with contextlib.ExitStack() as stack:
            src = local_input(stack, path, "mov")
            videos, audios = list(src.streams.video), list(src.streams.audio)
            if len(videos) != 1 or len(audios) > 1 or (expect_audio and not audios):
                raise VideoValidationError("video_tracks", "Missing or unexpected playback tracks")
            video = videos[0]
            if video.codec_context.name not in {"h264", "hevc", "av1", "vp9", "mpeg4"}:
                raise VideoValidationError("video_codec", "Unsupported video codec")
            if not (
                0 < video.width <= 8192
                and 0 < video.height <= 8192
                and video.width * video.height <= 34_000_000
            ):
                raise VideoValidationError("video_dimensions", "Invalid video dimensions")
            streams = [video, *audios]
            for stream in streams:
                stream.codec_context.thread_count = 2
                stream.codec_context.options = {"err_detect": "explode", "max_pixels": "34000000"}
            spans = {}
            timing = _VideoTiming()
            for packet in src.demux(streams):
                for frame in packet.decode():
                    if frame.pts is None or frame.is_corrupt:
                        raise VideoValidationError("video_corrupt", "Corrupt playback frame")
                    start = float(frame.pts * frame.time_base)
                    duration = float((frame.duration or 0) * frame.time_base)
                    if not duration:
                        duration = (
                            frame.samples / frame.sample_rate
                            if packet.stream.type == "audio"
                            else float(1 / (video.average_rate or 25))
                        )
                    first, end = spans.get(packet.stream.index, (start, start))
                    gap = start - end > max(0.5, 3 * duration)
                    if packet.stream.index == video.index and expected is None:
                        if frame.time_base != video.time_base:
                            timing.complete = False
                        timing.observe(frame.pts, frame.duration, gap)
                    elif gap:
                        raise VideoValidationError("video_timeline", "Gap in playback timestamps")
                    spans[packet.stream.index] = first, max(end, start + duration)
            timing.verify(video)
            for stream in streams:
                if stream.index not in spans:
                    raise VideoValidationError("video_empty", "Empty playback stream")
                first, end = spans[stream.index]
                duration = end - first
                reference = (
                    expected
                    if expected is not None
                    else (float(stream.duration * stream.time_base) if stream.duration else duration)
                )
                if duration <= 0 or abs(duration - reference) > 0.5:
                    raise VideoValidationError("video_timeline", "Playback duration differs from declared timeline")
            duration = spans[video.index][1] - spans[video.index][0]
            return video.width, video.height, round(duration, 6), video.codec_context.name
    except av.FFmpegError as exc:
        raise VideoValidationError("video_decode", "Invalid or truncated video") from exc


@dataclass
class Budget:
    remaining: int

    def copy(self, chunks, dest, limit):
        size = 0
        for chunk in chunks:
            size += len(chunk)
            self.remaining -= len(chunk)
            if self.remaining < 0 or size > limit:
                raise VideoValidationError("video_size", "HLS exceeds configured size limit")
            dest.write(chunk)
        if not size:
            raise ValueError("Empty HLS resource")
        return size


def playlist(url, chunks, budget):
    buf = io.BytesIO()
    budget.copy(chunks, buf, 1024 * 1024)
    text = buf.getvalue().decode("utf-8")
    if re.search(r"#EXT-X-(?:SESSION-)?KEY", text, re.IGNORECASE):
        raise VideoValidationError("video_hls_protected", "Encrypted HLS playlists are unsupported")
    if not text.startswith("#EXTM3U") or any(
        tag in text
        for tag in (
            "#EXT-X-CONTENT-STEERING",
            "#EXT-X-GAP",
            "#EXT-X-DISCONTINUITY:",
            "#EXT-X-PART:",
            "#EXT-X-SKIP:",
            "#EXT-X-I-FRAMES-ONLY",
            "#EXT-X-PRELOAD-HINT:",
            "#EXT-X-DEFINE:",
        )
    ):
        raise ValueError("Unsupported or incomplete HLS playlist")
    try:
        result = m3u8.loads(text, uri=url)
    except (TypeError, KeyError, IndexError, ValueError) as exc:
        raise ValueError("Invalid HLS playlist") from exc
    if any(k and (k.method != "NONE" or k.uri) for k in result.keys):
        raise VideoValidationError("video_hls_protected", "Encrypted HLS playlists are unsupported")
    return result


def byte_range(value, url, previous):
    if not value:
        return None
    match = re.fullmatch(r"([1-9]\d{0,18})(?:@(\d{1,19}))?", value)
    if not match:
        raise ValueError("Invalid HLS byte range")
    if match[2] is None and (not previous or previous[0] != url):
        raise ValueError("Missing HLS byte-range offset")
    return int(match[2]) if match[2] is not None else previous[1], int(match[1])


def track_parts(pl, validate):
    if pl.is_variant or not pl.is_endlist or not 0 < len(pl.segments) <= 4096:
        raise ValueError("Expected a finite HLS media playlist")
    first = pl.segments[0].init_section
    parts = []
    if first:
        validate(first.absolute_uri)
        parts.append((first.absolute_uri, byte_range(first.byterange, first.absolute_uri, None)))
    previous = None
    total = 0
    for segment in pl.segments:
        if (
            segment.discontinuity
            or segment.gap_tag
            or not segment.uri
            or segment.init_section != first
            or not segment.duration
            or not math.isfinite(segment.duration)
            or segment.duration <= 0
        ):
            raise ValueError("Incomplete or discontinuous HLS media")
        url = segment.absolute_uri
        validate(url)
        span = byte_range(segment.byterange, url, previous)
        previous = (url, sum(span)) if span else None
        parts.append((url, span))
        total += segment.duration
    return parts, total, "mov" if first else "mpegts"


class CappedFile:
    def __init__(self, file, limit):
        self.file, self.limit = file, limit
        self.seek, self.tell = file.seek, file.tell

    def write(self, data):
        if self.tell() + len(data) > self.limit:
            raise ValueError("Remuxed MP4 exceeds configured spool limit")
        return self.file.write(data)


def remux(tracks, output, max_output):
    def packets(container, mapping, shift):
        for packet in container.demux(list(mapping)):
            if packet.dts is None:
                continue
            stream = packet.stream
            offset = round(shift / packet.time_base)
            packet.dts -= offset
            if packet.pts is not None:
                packet.pts -= offset
            packet.stream = mapping[stream]
            yield packet.dts * packet.time_base, packet

    with contextlib.ExitStack() as stack:
        file = stack.enter_context(output.open("xb"))
        dest = stack.enter_context(av.open(CappedFile(file, max_output), "w", format="mp4"))
        iterators = []
        for i, (path, fmt) in enumerate(tracks):
            src = local_input(stack, path, fmt)
            streams = list(src.streams.audio[:1] if i else src.streams.video[:1])
            if not streams:
                raise ValueError("Missing HLS media track")
            if not i and len(tracks) == 1:
                streams.extend(src.streams.audio[:1])
            mapping = {s: dest.add_stream_from_template(s) for s in streams}
            # Alternate renditions carry a common presentation timeline. The same
            # origin preserves audio/video offsets and MP4 converts TS time bases.
            if not i:
                origin = Fraction(src.start_time or 0, av.time_base)
            elif abs(Fraction(src.start_time or 0, av.time_base) - origin) > 0.5:
                raise ValueError("HLS audio and video start times differ")
            iterators.append(packets(src, mapping, origin))
        for _, packet in heapq.merge(*iterators, key=lambda entry: entry[0]):
            dest.mux(packet)


def capture_hls(url, chunks, output, limit, fetch, validate):
    """Fetch playlists and fragments ourselves. The demuxer only sees local bytes."""
    budget = Budget(limit)
    master = playlist(url, chunks, budget)

    def read_playlist(address):
        validate(address)
        with fetch(address) as (resolved, parts):
            return playlist(resolved, parts, budget)

    if master.is_variant:
        if not master.playlists:
            raise ValueError("Empty HLS master playlist")

        def quality(item):
            info = item.stream_info
            width, height = info.resolution or (0, 0)
            return width * height, info.bandwidth or 0

        rendition = max(master.playlists, key=quality)
        selected = [read_playlist(rendition.absolute_uri)]
        if group := rendition.stream_info.audio:
            choices = [m for m in master.media if m.type == "AUDIO" and m.group_id == group]
            if not choices:
                raise ValueError("Missing declared HLS audio group")
            audio = max(choices, key=lambda m: (m.default == "YES", m.autoselect == "YES"))
            if audio.uri:
                selected.append(read_playlist(audio.absolute_uri))
        expect_audio = bool(
            rendition.stream_info.audio or "mp4a" in (rendition.stream_info.codecs or "")
        )
    else:
        selected, expect_audio = [master], False
    plans = [track_parts(pl, validate) for pl in selected]
    if len(plans) > 1 and abs(plans[0][1] - plans[1][1]) > 0.5:
        raise ValueError("HLS audio and video durations differ")
    tracks = []
    spool_limit = int(os.getenv("ARCHIVE_MAX_SPOOL_BYTES", 2 * limit))
    input_size = 0
    for i, (parts, duration, fmt) in enumerate(plans):
        path = output.parent / f"track-{i}"
        with path.open("xb") as dest:
            for address, span in parts:
                with fetch(address, span) as (_, fragment):
                    size = budget.copy(
                        fragment, dest, min(spool_limit - input_size, span[1] if span else limit)
                    )
                if span and size != span[1]:
                    raise ValueError("Truncated HLS byte range")
                input_size += size
        tracks.append((path, fmt))
    try:
        remux(tracks, output, min(limit, spool_limit - input_size))
        probe_video(output, expected=plans[0][1], expect_audio=expect_audio)
    except av.FFmpegError as exc:
        raise ValueError("HLS rendition cannot be remuxed") from exc
