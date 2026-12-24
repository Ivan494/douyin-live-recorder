"""Keep live H.264/HEVC parameter-set changes decodeable.

Douyin PK and co-stream segments often send a new AVC sequence header
(SPS/PPS) in the middle of one FLV pull. FFmpeg's FLV demuxer reports that
as packet side data. The Matroska muxer ignores it for H.264 ("Ignoring new
extradata") and keeps the first CodecPrivate, so later GOPs are decoded with
the wrong header.

The FLV muxer does write a fresh sequence header. Capture with ``-c copy``
into FLV, then split that file wherever the video sequence header bytes
change and concatenate the pieces. H.264 uses concat's automatic bitstream
filter; HEVC needs explicit in-band VPS/SPS/PPS. Both keep the source clock
across parameter changes and preserve the encoded media without re-encoding.
"""

from __future__ import annotations

import logging
import json
import math
import subprocess
import time
from contextlib import contextmanager
from contextvars import ContextVar
from pathlib import Path


logger = logging.getLogger(__name__)

# Classic FLV AVC codec id. Packet type 0 is the AVCDecoderConfigurationRecord.
_AVC_CODEC_ID = 7


class FinalizeDeadlineExceeded(RuntimeError):
    pass


class TimestampDiscontinuity(RuntimeError):
    pass


_finalize_budget = ContextVar("finalize_budget", default=None)


class FinalizeBudget:
    def __init__(self, seconds, base=240):
        self.deadline = time.monotonic() + seconds
        self.base = base
        self.flv_analysis = {}
        # Raw capture -> clock-stable sub-pieces written by split-at-reset.
        self.reset_epochs = {}

    def remaining(self):
        remaining = self.deadline - time.monotonic()
        if remaining <= 0:
            raise FinalizeDeadlineExceeded("Finalize deadline exhausted; raw parts preserved")
        return remaining

    def allowance(self, paths, cap=None):
        size = sum(Path(path).stat().st_size for path in paths)
        allowance = self.base + size / (1 << 30) * 120
        return min(allowance, self.remaining(), cap if cap is not None else math.inf)


@contextmanager
def finalize_budget(seconds, base=240):
    budget = FinalizeBudget(seconds, base)
    token = _finalize_budget.set(budget)
    try:
        yield budget
    finally:
        _finalize_budget.reset(token)


def check_finalize_deadline():
    budget = _finalize_budget.get()
    if budget is not None:
        budget.remaining()


def ffmpeg_live_capture_output_args(output_path):
    """Output-side FFmpeg args for one live capture file.

    FLV, not Matroska: a mid-stream sequence header must be stored, and the
    FLV muxer writes one when extradata changes. The path should end in
    ``.flv``; ``-f flv`` keeps the muxer from following a different suffix.
    """
    return [
        "-map",
        "0:v:0?",
        "-map",
        "0:a:0?",
        "-c",
        "copy",
        "-avoid_negative_ts",
        "make_zero",
        "-flush_packets",
        "1",
        "-f",
        "flv",
        str(output_path),
    ]


def ffmpeg_concat_copy_command(ffmpeg_executable, concat_path, output_path):
    """Stream-copy concat demuxer command used to publish the finished MKV."""
    return [
        str(ffmpeg_executable),
        "-hide_banner",
        "-nostdin",
        "-loglevel",
        "warning",
        "-xerror",
        "-y",
        "-f",
        "concat",
        "-safe",
        "0",
        "-i",
        str(concat_path),
        "-map",
        "0:v:0?",
        "-map",
        "0:a:0?",
        "-c",
        "copy",
        "-fflags",
        "+genpts",
        "-avoid_negative_ts",
        "make_zero",
        str(output_path),
    ]


def concat_list_line(path):
    normalized = Path(path).resolve().as_posix().replace("'", "'\\''")
    return "file '" + normalized + "'"


def ffmpeg_tolerant_concat_command(ffmpeg_executable, concat_path, output_path):
    """Let the muxer repair backwards DTS, retaining the strict stream maps."""
    command = ffmpeg_concat_copy_command(ffmpeg_executable, concat_path, output_path)
    command.remove("-xerror")
    # Input flags must precede -i. Do not discard valid B-frame DTS: igndts
    # caused repeated timestamps throughout the real incident's second input.
    command[command.index("-f"):command.index("-f")] = ["-fflags", "+genpts"]
    return command


def validate_recording_duration(duration, expected=None):
    if not math.isfinite(duration) or duration <= 0:
        raise RuntimeError("Recording has no finite positive duration")
    if expected is not None:
        if not math.isfinite(expected) or expected <= 0:
            raise RuntimeError("Input recording has no finite positive duration")
        # A little container/frame padding is normal for very short clips.
        if duration < expected * 0.97 or duration > max(expected * 1.03, expected + 0.25):
            raise RuntimeError(f"Recording duration {duration:.3f}s differs from expected {expected:.3f}s")
    return duration


def probe_recording(path, ffprobe_executable, expected=None, process_kwargs=None):
    """Require media and a plausible duration before any publication/cleanup."""
    path = Path(path)
    if not path.is_file() or path.stat().st_size <= 0:
        raise RuntimeError(f"Recording was not created or is empty: {path}")
    budget = _finalize_budget.get()
    result = subprocess.run(
        [str(ffprobe_executable), "-v", "error", "-show_entries",
         "stream=codec_type:format=duration", "-of", "json", str(path)],
        text=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        stdin=subprocess.DEVNULL,
        timeout=budget.allowance([path], cap=60) if budget else 60,
        **(process_kwargs or {}),
    )
    check_finalize_deadline()
    if result.returncode != 0:
        raise RuntimeError(result.stderr.strip() or f"ffprobe could not validate {path}")
    payload = json.loads(result.stdout or "{}")
    if not any(s.get("codec_type") in {"audio", "video"} for s in payload.get("streams") or []):
        raise RuntimeError(f"Recording contains no audio or video streams: {path}")
    try:
        duration = float(payload.get("format", {}).get("duration", "nan"))
    except (TypeError, ValueError) as exc:
        raise RuntimeError(f"Recording duration is unavailable: {path}") from exc
    return validate_recording_duration(duration, expected)


def finalize_prepared_recording(ffmpeg_executable, inputs, concat_path, temporary,
                                work_dir, log, validate, duration_for, expected_duration,
                                timeout=240, process_kwargs=None, before_normalize=None):
    """Bounded stream-copy ladder; return verified staging files, never raw files.

    The caller checks raw-part stamps and atomically publishes the returned
    file(s). All staging names end in .finalizing.mkv, including split fallback.
    Callbacks keep trusted executable resolution and platform flags in callers.
    """
    # Standalone callers get the same total bound as the session worker.
    if _finalize_budget.get() is None:
        with finalize_budget(timeout):
            return finalize_prepared_recording(
                ffmpeg_executable, inputs, concat_path, temporary, work_dir, log,
                validate, duration_for, expected_duration, timeout, process_kwargs, before_normalize)
    temporary, work_dir = Path(temporary), Path(work_dir)
    failures = []

    budget = _finalize_budget.get()

    def attempt(label, manifest, output, expected, sources):
        check_finalize_deadline()
        command_builder = (ffmpeg_concat_copy_command if label == "strict concat"
                           else ffmpeg_tolerant_concat_command)
        command = command_builder(ffmpeg_executable, manifest, output)
        log.write(f"\n=== {label} ===\n{json.dumps(command, ensure_ascii=False)}\n")
        log.flush()
        try:
            output.unlink(missing_ok=True)
            result = subprocess.run(
                command, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                stderr=log, timeout=budget.allowance(sources), **(process_kwargs or {}),
            )
            check_finalize_deadline()
            if result.returncode != 0:
                raise RuntimeError(f"FFmpeg exited with code {result.returncode}")
            duration = validate(output, expected())
            check_finalize_deadline()
            log.write(f"Verified {output.name}: {duration:.3f}s\n")
            log.flush()
            return duration
        except (FinalizeDeadlineExceeded, TimestampDiscontinuity):
            raise
        except Exception as exc:
            # An OS timeout can consume all remaining time. Do not escalate
            # after the total deadline, even if this strategy was retryable.
            check_finalize_deadline()
            message = f"{label}: {exc}"
            failures.append(message)
            log.write(f"FAILED {message}\n")
            log.flush()
            logger.warning("Finalize strategy failed: %s", message)
            output.unlink(missing_ok=True)
            return None

    for label in ("strict concat", "timestamp-tolerant concat"):
        if attempt(label, concat_path, temporary, expected_duration, inputs) is not None:
            return [temporary]

    if before_normalize is not None:
        before_normalize()
    work_dir.mkdir(parents=True, exist_ok=True)
    normalized, durations = [], []
    for index, source in enumerate(inputs, 1):
        check_finalize_deadline()
        manifest = work_dir / "single.txt"
        manifest.write_text("ffconcat version 1.0\n" + concat_list_line(source) + "\n", encoding="utf-8")
        output = work_dir / f"part{index:04d}.finalizing.mkv"
        duration = attempt(f"normalize segment {index}/{len(inputs)}", manifest, output,
                           lambda source=source: duration_for(source), [source])
        if duration is None:
            # Publishing a subset would silently lose part of the recording.
            raise RuntimeError("; ".join(failures))
        normalized.append(output)
        durations.append(duration)

    manifest = work_dir / "normalized.txt"
    manifest.write_text("ffconcat version 1.0\n" + "".join(
        concat_list_line(path) + f"\nduration {duration:.6f}\n"
        for path, duration in zip(normalized, durations)), encoding="utf-8")
    if attempt("normalized concat", manifest, temporary, expected_duration, normalized) is not None:
        return [temporary]

    # Every piece was probed above. Also require collective coverage of the
    # original capture, so gaps or failed segments cannot produce false success.
    validate_recording_duration(sum(durations), expected_duration())
    check_finalize_deadline()
    log.write(f"\n=== split fallback: {len(normalized)} verified sequential outputs ===\n")
    log.flush()
    return normalized


def flv_playback_span_ms(path):
    """Milliseconds from the first media packet to the end of the last one.

    Returns None when ``path`` is not an FLV or has no media packets.
    A capture split at clock resets in this finalize budget is measured as
    the sum of its sub-pieces' own spans (the raw clock is not authoritative).
    """
    epochs = _registered_reset_epochs(path)
    if epochs is not None:
        return sum(flv_playback_span_ms(epoch) for epoch in epochs)
    start, end = _flv_media_bounds_ms(path)
    return max(1, end - start) if start is not None else None


def _flv_media_bounds_ms(path):
    return _analyze_flv(path)[0]


def _flv_cache_key(path):
    path = Path(path)
    stat = path.stat()
    return (path.resolve(), stat.st_size, stat.st_mtime_ns, stat.st_ctime_ns)


def _registered_reset_epochs(path):
    budget = _finalize_budget.get()
    if budget is None:
        return None
    try:
        return budget.reset_epochs.get(_flv_cache_key(path))
    except OSError:
        return None


def _analyze_flv(path):
    """One streaming pass for preparation and duration, cached for this call.

    Compare DTS per stream, not PTS (B-frame presentation order can vary).
    Permit 250 ms of reorder jitter, unwrap a clock crossing the uint32 edge,
    and reject other backwards epochs rather than trusting compressed min/max.
    """
    check_finalize_deadline()
    path = Path(path)
    budget = _finalize_budget.get()
    try:
        stat = path.stat()
        key = (path.resolve(), stat.st_size, stat.st_mtime_ns, stat.st_ctime_ns)
        if budget and key in budget.flv_analysis:
            return budget.flv_analysis[key]
        handle = path.open("rb")
    except OSError:
        return (None, None), False
    streams = {}
    first_seq, needs_preparation = None, False
    with handle:
        if _read_flv_header(handle) is None:
            return (None, None), False
        for tag_type, timestamp, body in _iter_tags(handle):
            if tag_type == 9 and (seq := _video_sequence_header(body)) is not None:
                needs_preparation |= (_video_codec(seq) == b"hvc1" or
                                      (first_seq is not None and seq != first_seq))
                if first_seq is None:
                    first_seq = seq
            if tag_type == 8 and not _is_audio_sequence_header(body):
                composition = 0
            elif tag_type == 9 and _is_video_media_packet(body):
                composition = 0
                if len(body) >= 5 and not body[0] & 0x80 and body[0] & 15 == 7:
                    composition = int.from_bytes(body[2:5], "big", signed=True)
                elif len(body) >= 8 and body[0] & 0x80 and body[0] & 15 == 1:
                    composition = int.from_bytes(body[5:8], "big", signed=True)
            else:
                continue
            state = streams.get(tag_type)
            if state is None:
                state = streams[tag_type] = {"start": timestamp + composition,
                    "end": timestamp + composition, "last": timestamp,
                    "high": timestamp, "offset": 0, "steps": {}}
            previous_raw = state["last"] - state["offset"]
            if previous_raw >= 0xFFFF0000 and timestamp <= 0xFFFF:
                state["offset"] += 1 << 32
            dts = timestamp + state["offset"]
            if dts < state["high"] - 250:
                raise TimestampDiscontinuity(
                    f"FLV timestamp reset in stream {tag_type}: {state['last']} -> {dts}; "
                    f"duration is not authoritative, raw capture must be preserved: {path}")
            pts = dts + composition
            step = dts - state["last"]
            if step > 0:
                state["steps"][step] = state["steps"].get(step, 0) + 1
            state["last"] = dts
            state["high"] = max(state["high"], dts)
            state["start"] = min(state["start"], pts)
            state["end"] = max(state["end"], pts)
    ends, starts = [], []
    for state in streams.values():
        counts = state["steps"]
        step = max(counts, key=lambda value: (counts[value], -value)) if counts else 1
        starts.append(state["start"])
        ends.append(state["end"] + step)
    result = ((min(starts), max(ends)) if ends else (None, None)), needs_preparation
    if budget:
        budget.flv_analysis[key] = result
    return result


# A tiny parameter-set transition sliver can have a non-positive start delta or
# zero coded video frames right before EOF. Drop slivers of up to 1s / 4MB
# instead of failing the session.
SLIVER_MAX_SPAN_MS = 1000
SLIVER_MAX_BYTES = 4 << 20


def _is_timeline_sliver(piece, bounds):
    try:
        size = Path(piece).stat().st_size
    except OSError:
        return False
    return bounds[1] - bounds[0] <= SLIVER_MAX_SPAN_MS and size <= SLIVER_MAX_BYTES


def _flv_has_video_media_packet(path):
    try:
        with Path(path).open("rb") as fh:
            if _read_flv_header(fh) is None:
                return True
            for tag_type, _ts, body in _iter_tags(fh):
                if tag_type == 9 and _is_video_media_packet(body):
                    return True
        return False
    except OSError:
        return True


def _drop_videoless_slivers(timed, notes):
    """Drop tiny split slivers with a video header but 0 coded video frames.

    A sequence header right before EOF followed by 1 audio packet produces an FLV
    with no video dimensions, causing FFmpeg matroska muxer exit code 234.
    """
    if len(timed) <= 1:
        return timed
    kept = []
    for piece, bounds in timed:
        if _is_timeline_sliver(piece, bounds) and not _flv_has_video_media_packet(piece):
            message = (f"videoless-sliver-drop: {piece.name} ({piece.stat().st_size} B, "
                       f"{bounds[0]}..{bounds[1]} ms) had 0 video frames")
            logger.warning("FLV videoless sliver dropped: %s", message)
            if notes is not None:
                notes.append(message)
            continue
        kept.append((piece, bounds))
    return kept if kept else timed


def _drop_timeline_slivers(timed, notes):
    """Drop tiny pieces that would otherwise get a non-positive concat duration."""
    timed = list(timed)
    index = 0
    while index < len(timed) - 1:
        (piece, bounds), (following, following_bounds) = timed[index], timed[index + 1]
        if following_bounds[0] - bounds[0] > 0:
            index += 1
            continue
        if _is_timeline_sliver(piece, bounds):
            drop = index
        elif _is_timeline_sliver(following, following_bounds):
            drop = index + 1
        else:
            index += 1
            continue
        dropped, dropped_bounds = timed.pop(drop)
        message = (f"sliver-drop: {dropped.name} ({dropped.stat().st_size} B, "
                   f"{dropped_bounds[0]}..{dropped_bounds[1]} ms) had no playback span before the next piece")
        logger.warning("FLV timeline sliver dropped: %s", message)
        if notes is not None:
            notes.append(message)
        # The previous kept piece now ends at a different successor.
        index = max(0, index - 1)
    return timed


def split_flv_on_timestamp_resets(source, directory):
    """Split one capture copy-only wherever a stream's own clock restarts.

    Uses the same rule as ``_analyze_flv`` (per-stream DTS, 250 ms jitter,
    uint32 wrap unwrapped). Each stream moves to its next sub-piece at its own
    reset, so packets still on the old clock stay with the old sub-piece. The
    latest sequence header of a stream is re-emitted before its first packet
    in every sub-piece (and after any change), so each sub-piece is a normal
    capture: HEVC parameter NALs are then handled by
    ``split_flv_on_parameter_sets`` exactly as for any other capture.
    """
    source, directory = Path(source), Path(directory)
    directory.mkdir(parents=True, exist_ok=True)
    handles, outputs = {}, []

    def target(epoch, header, timestamp, latest_seq, written_seq):
        if epoch not in handles:
            path = directory / f"{source.stem}-epoch-{epoch + 1:04d}.flv"
            handle = path.open("wb")
            handle.write(header)
            handle.write((0).to_bytes(4, "big"))
            handles[epoch] = handle
            outputs.append(path)
            # Video before audio, like the capture muxer: concat maps streams
            # by index, so every sub-piece must declare them in the same order.
            for kind in (9, 8):
                if latest_seq.get(kind) is not None:
                    _write_tag(handle, kind, timestamp, latest_seq[kind])
                    written_seq[(kind, epoch)] = latest_seq[kind]
        return handles[epoch]

    try:
        with source.open("rb") as src:
            header = _read_flv_header(src)
            if header is None:
                return [source]
            streams, latest_seq, written_seq = {}, {}, {}
            for tag_type, timestamp, body in _iter_tags(src):
                if tag_type == 18 or (tag_type == 9 and _is_sequence_end(body)):
                    continue
                if ((tag_type == 9 and _video_sequence_header(body) is not None)
                        or (tag_type == 8 and _is_audio_sequence_header(body))):
                    # Emitted before this stream's next packet, in its sub-piece.
                    latest_seq[tag_type] = body
                    continue
                media = tag_type == 8 or (tag_type == 9 and _is_video_media_packet(body))
                state = streams.get(tag_type)
                if media:
                    if state is None:
                        state = streams[tag_type] = {"epoch": 0, "last": timestamp,
                                                     "high": timestamp, "offset": 0}
                    previous_raw = state["last"] - state["offset"]
                    if previous_raw >= 0xFFFF0000 and timestamp <= 0xFFFF:
                        state["offset"] += 1 << 32
                    dts = timestamp + state["offset"]
                    if dts < state["high"] - 250:
                        state.update(epoch=state["epoch"] + 1, offset=0, high=timestamp)
                        dts = timestamp
                    state["last"] = dts
                    state["high"] = max(state["high"], dts)
                epoch = state["epoch"] if state is not None else 0
                handle = target(epoch, header, timestamp, latest_seq, written_seq)
                seq = latest_seq.get(tag_type)
                if seq is not None and written_seq.get((tag_type, epoch)) != seq:
                    _write_tag(handle, tag_type, timestamp, seq)
                    written_seq[(tag_type, epoch)] = seq
                _write_tag(handle, tag_type, timestamp, body)
        for handle in handles.values():
            handle.close()
        handles.clear()
    except Exception:
        for handle in handles.values():
            handle.close()
        for path in outputs:
            path.unlink(missing_ok=True)
        raise
    kept = []
    for path in outputs:
        if _flv_media_bounds_ms(path)[0] is None:
            path.unlink(missing_ok=True)  # work file only: no media packets
        else:
            kept.append(path)
    if not kept:
        raise ValueError("No media packets after splitting FLV at clock resets")
    logger.info("Split %s at clock resets into %s sub-piece(s).", source.name, len(kept))
    return kept


def _split_capture_at_resets(part, directory, notes):
    try:
        _analyze_flv(part)
        return [part]
    except TimestampDiscontinuity as exc:
        reason = str(exc).split(";")[0]
    epochs = split_flv_on_timestamp_resets(part, directory)
    budget = _finalize_budget.get()
    if budget is not None:
        budget.reset_epochs[_flv_cache_key(part)] = epochs
    spans = [flv_playback_span_ms(epoch) for epoch in epochs]
    message = (f"split-at-reset: {part.name} ({reason}); {len(epochs)} clock-stable sub-piece(s) "
               f"placed back to back by their own spans {spans} ms = {sum(spans)} ms expected")
    logger.warning("FLV clock reset recovery: %s", message)
    if notes is not None:
        notes.append(message)
    return epochs


def prepare_recording_parts(parts, work_dir, notes=None, split_resets=False):
    """Return concat inputs and their manifest, retaining each capture's clock.

    Non-FLV parts (recordings already started as Matroska) are left as-is so
    an in-progress session from an older build can still be finalized.
    Pieces from ONE capture retain their original timestamps. Their actual
    start-time differences position them on that same timeline; estimating
    each piece's duration would remove gaps or overlap B-frames.
    Only separate reconnect captures are placed back to back.
    Recovery (described in ``notes`` when given): a zero-span sliver piece is
    dropped; if pieces of one capture still do not advance, every piece is
    placed back to back by its own playback span. With ``split_resets`` a
    capture whose own clock goes backwards is split into clock-stable
    sub-pieces that are treated as separate captures (back to back). Callers
    must verify the published duration against the capture spans
    (``flv_playback_span_ms`` in the same finalize budget) before trusting it.
    """
    root = Path(work_dir)
    sources = [Path(part) for part in parts]
    if split_resets:
        sources = [epoch for part in sources
                   for epoch in _split_capture_at_resets(part, root / f"reset-{part.stem}", notes)]
    expanded = []
    lines = ["ffconcat version 1.0"]
    for source_index, part in enumerate(sources):
        check_finalize_deadline()
        pieces = split_flv_on_parameter_sets(part, root / f"{source_index:04d}-{part.stem}")
        if pieces == [part]:
            expanded.extend(pieces)
            lines.append(concat_list_line(part))
            if source_index < len(sources) - 1:
                span = flv_playback_span_ms(part)
                if span is not None:
                    lines.append(f"duration {span / 1000:.3f}")
            continue
        timed = [(piece, _flv_media_bounds_ms(piece)) for piece in pieces]
        # A final sequence header without media is not a concat input.
        timed = [(piece, bounds) for piece, bounds in timed if bounds[0] is not None]
        timed = _drop_videoless_slivers(timed, notes)
        timed = _drop_timeline_slivers(timed, notes)
        if not timed:
            raise ValueError("No media packets after preparing FLV capture")
        back_to_back = any(timed[index + 1][1][0] <= bounds[0]
                           for index, (_piece, bounds) in enumerate(timed[:-1]))
        if back_to_back:
            message = (f"back-to-back: {part.name} pieces do not advance on one clock; "
                       f"placing {len(timed)} piece(s) by their own playback spans")
            logger.warning("FLV timeline reset recovery: %s", message)
            if notes is not None:
                notes.append(message)
        expanded.extend(piece for piece, _bounds in timed)
        for index, (piece, bounds) in enumerate(timed):
            lines.append(concat_list_line(piece))
            if back_to_back:
                if index < len(timed) - 1 or source_index < len(sources) - 1:
                    lines.append(f"duration {max(1, bounds[1] - bounds[0]) / 1000:.3f}")
                continue
            if index < len(timed) - 1:
                duration = timed[index + 1][1][0] - bounds[0]
                if duration <= 0:
                    raise ValueError("FLV timeline reset; raw capture must be preserved")
                lines.append(f"duration {duration / 1000:.3f}")
            elif source_index < len(sources) - 1:
                # The next independent capture starts after this whole input,
                # not after the duration of only its last parameter-set piece.
                end = _flv_media_bounds_ms(part)[1]
                lines.append(f"duration {(end - bounds[0]) / 1000:.3f}")
    return expanded, "\n".join(lines) + "\n"


def split_flv_on_parameter_sets(source, directory):
    """Split ``source`` into FLVs that each carry one video sequence header.

    Stable AVC and non-FLV files are returned unchanged. HEVC also needs
    its VPS/SPS/PPS in the first coded packet: concat's automatic bitstream
    conversion only handles H.264, so splitting alone silently misdecodes
    subsequent HEVC pieces. All media timestamps remain on the source clock.
    """
    source = Path(source)
    if not _flv_needs_preparation(source):
        return [source]

    directory = Path(directory)
    directory.mkdir(parents=True, exist_ok=True)
    outputs = []
    current = None
    try:
        with source.open("rb") as src:
            header = _read_flv_header(src)
            if header is None:
                return [source]
            current_seq = None
            last_audio_seq = None
            hevc_prefix = b""
            index = 0

            def close_current():
                nonlocal current
                if current is not None:
                    current.close()
                    current = None

            def start_segment(seq_body=None, timestamp=0):
                nonlocal current, index
                close_current()
                index += 1
                path = directory / f"{source.stem}-param-{index:04d}.flv"
                current = path.open("wb")
                outputs.append(path)
                current.write(header)
                current.write((0).to_bytes(4, "big"))
                if seq_body is not None:
                    _write_tag(current, 9, timestamp, seq_body)
                if last_audio_seq is not None:
                    _write_tag(current, 8, 0, last_audio_seq)

            start_segment()
            for tag_type, timestamp, body in _iter_tags(src):
                if tag_type == 18 or (tag_type == 9 and _is_sequence_end(body)):
                    continue
                if tag_type == 8 and _is_audio_sequence_header(body):
                    # A new piece already carries the cached AAC config.
                    # Re-emitting the identical header creates needless new
                    # extradata and can corrupt FFmpeg's MKV header rewrite.
                    if body == last_audio_seq:
                        continue
                    last_audio_seq = body
                if tag_type == 9 and (seq := _video_sequence_header(body)) is not None:
                    if seq != current_seq:
                        if current_seq is not None:
                            if _video_codec(seq) != _video_codec(current_seq):
                                raise ValueError("Video codec changed; raw capture must be preserved")
                            if _video_codec(seq) not in (b"avc1", b"hvc1"):
                                raise ValueError("Unsupported codec change; raw capture must be preserved")
                            if (_video_codec(seq) == b"hvc1" and len(seq) > 26 and len(current_seq) > 26
                                    and (seq[26] & 3) != (current_seq[26] & 3)):
                                # MKV has one NAL length size for the entire track.
                                raise ValueError("HEVC NAL length size changed; raw capture must be preserved")
                            start_segment(body, timestamp)
                        else:
                            _write_tag(current, tag_type, timestamp, body)
                        current_seq = seq
                        hevc_prefix = _hevc_parameter_prefix(seq)
                    continue
                if tag_type == 9 and hevc_prefix:
                    offset = _hevc_coded_payload_offset(body)
                    if offset is not None:
                        body = body[:offset] + hevc_prefix + body[offset:]
                        hevc_prefix = b""
                _write_tag(current, tag_type, timestamp, body)
        close_current()
    except Exception:
        if current is not None:
            current.close()
        for path in outputs:
            path.unlink(missing_ok=True)
        raise

    written = [path for path in outputs if path.exists() and path.stat().st_size > len(b"FLV")]
    if not written:
        return [source]
    logger.info(
        "Prepared %s as %s parameter-stable FLV segment(s).",
        source.name,
        len(written),
    )
    return written


def _flv_needs_preparation(path):
    return _analyze_flv(path)[1]


def _video_codec(sequence_header):
    return sequence_header[1:5] if sequence_header[0] & 0x80 else b"avc1"


def _hevc_parameter_prefix(sequence_header):
    """Copy hvcC parameter NALs into length-prefixed packet form (no encoding)."""
    if _video_codec(sequence_header) != b"hvc1":
        return b""
    config = sequence_header[5:]
    if len(config) < 23 or config[0] != 1:
        raise ValueError("Invalid HEVC configuration; raw capture must be preserved")
    length_size = (config[21] & 3) + 1
    offset = 23
    prefix = bytearray()
    types = set()
    for _ in range(config[22]):
        if offset + 3 > len(config):
            raise ValueError("Truncated HEVC parameter array")
        nal_type = config[offset] & 0x3F
        count = int.from_bytes(config[offset + 1:offset + 3], "big")
        offset += 3
        for _ in range(count):
            if offset + 2 > len(config):
                raise ValueError("Truncated HEVC parameter length")
            size = int.from_bytes(config[offset:offset + 2], "big")
            offset += 2
            if size < 2 or offset + size > len(config) or size >= 1 << (8 * length_size):
                raise ValueError("Invalid HEVC parameter size")
            if nal_type in (32, 33, 34):
                prefix.extend(size.to_bytes(length_size, "big"))
                prefix.extend(config[offset:offset + size])
                types.add(nal_type)
            offset += size
    if types != {32, 33, 34}:
        raise ValueError("Missing HEVC VPS/SPS/PPS; raw capture must be preserved")
    return bytes(prefix)


def _hevc_coded_payload_offset(body):
    if len(body) < 5 or not body[0] & 0x80 or body[1:5] != b"hvc1":
        return None
    packet_type = body[0] & 0x0F
    if packet_type == 1 and len(body) >= 8:  # CodedFrames, signed composition offset
        return 8
    if packet_type == 3:  # CodedFramesX, zero composition offset
        return 5
    return None


def _read_flv_header(handle):
    prefix = handle.read(9)
    if len(prefix) < 9 or prefix[:3] != b"FLV":
        return None
    header_size = int.from_bytes(prefix[5:9], "big")
    if header_size < 9:
        return None
    rest = handle.read(header_size - 9)
    if len(rest) != header_size - 9:
        return None
    if len(handle.read(4)) != 4:
        return None
    return prefix + rest


def _iter_tags(handle):
    while True:
        check_finalize_deadline()
        tag_header = handle.read(11)
        if not tag_header:
            return
        if len(tag_header) < 11:
            return
        size = int.from_bytes(tag_header[1:4], "big")
        timestamp = int.from_bytes(tag_header[4:7], "big") | (tag_header[7] << 24)
        body = handle.read(size)
        previous = handle.read(4)
        if len(body) != size or len(previous) != 4:
            return
        yield tag_header[0], timestamp, body


def _video_sequence_header(body):
    """Return the tag body when it is an AVC or enhanced-FLV sequence header."""
    if len(body) < 5:
        return None
    if body[0] & 0x80:
        # Enhanced RTMP: the low nibble is the packet type. 0 = sequence start.
        if (body[0] & 0x0F) == 0:
            return body
        return None
    if (body[0] & 0x0F) == _AVC_CODEC_ID and body[1] == 0:
        return body
    return None


def _is_sequence_end(body):
    if not body:
        return False
    if body[0] & 0x80:
        return (body[0] & 0x0F) == 2
    return len(body) > 1 and (body[0] & 0x0F) == _AVC_CODEC_ID and body[1] == 2


def _is_video_media_packet(body):
    if not body:
        return False
    if body[0] & 0x80:
        # Enhanced packet type 4 is metadata (e.g. color information), not a frame.
        return len(body) >= 5 and (body[0] & 15) in (1, 3)
    if body[0] & 15 == _AVC_CODEC_ID:
        return len(body) >= 5 and body[1] == 1
    return body[0] >> 4 != 5


def _is_audio_sequence_header(body):
    # AAC sound format is 10. Packet type 0 is AudioSpecificConfig.
    return len(body) > 1 and (body[0] >> 4) == 10 and body[1] == 0


def _write_tag(handle, tag_type, timestamp, body):
    timestamp = max(0, int(timestamp)) & 0xFFFFFFFF
    size = len(body)
    handle.write(bytes((
        tag_type,
        (size >> 16) & 0xFF,
        (size >> 8) & 0xFF,
        size & 0xFF,
        (timestamp >> 16) & 0xFF,
        (timestamp >> 8) & 0xFF,
        timestamp & 0xFF,
        (timestamp >> 24) & 0xFF,
        0,
        0,
        0,
    )))
    handle.write(body)
    handle.write((11 + size).to_bytes(4, "big"))
