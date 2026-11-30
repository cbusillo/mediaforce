from collections import OrderedDict
from concurrent.futures import Future, ThreadPoolExecutor
from dataclasses import dataclass
from pathlib import Path
from threading import Lock
from time import monotonic

import av
from av.stream import Disposition

from mediaforce.core.utils import file_fingerprint
from mediaforce.library.probe import stream_duration_seconds


@dataclass(frozen=True)
class PictureCheck:
    state: str
    stops_at: float | None = None
    duration: float | None = None


def check_picture(path: Path, duration: float) -> PictureCheck:
    try:
        with av.open(str(path)) as container:
            video = next((stream for stream in container.streams.video if not stream.disposition & Disposition.attached_pic), None)
            if video is None:
                return PictureCheck("unverified")
            declared = stream_duration_seconds({
                "duration": float(video.duration * video.time_base) if video.duration and video.time_base else None,
                "tags": video.metadata,
            }) or duration
            last = 0.0
            for packet in container.demux(video):
                if packet.is_corrupt:
                    return PictureCheck("damaged")
                if packet.pts is not None and packet.time_base:
                    last = max(last, float((packet.pts + (packet.duration or 0) - (packet.stream.start_time or 0)) * packet.time_base))
            if 0 < last < declared - max(declared * 0.02, 2.0):
                return PictureCheck("damaged", last, declared)
            return PictureCheck("checked")
    except av.InvalidDataError:
        return PictureCheck("damaged")


def _check_catalog_file(path: Path, duration: float, fingerprint: str) -> PictureCheck:
    try:
        if file_fingerprint(path, path.stat(), duration) != fingerprint:
            return PictureCheck("unavailable")
        result = check_picture(path, duration)
        if file_fingerprint(path, path.stat(), duration) != fingerprint:
            return PictureCheck("unavailable")
        return result
    except (OSError, ValueError, av.FFmpegError):
        return PictureCheck("unavailable")


_WORKERS = 2
_CACHE_LIMIT = 512
_RETRY_SECONDS = 60
_CHECKS = ThreadPoolExecutor(max_workers=_WORKERS, thread_name_prefix="picture-check")
_LOCK = Lock()
_pending: dict[tuple[str, str], Future[PictureCheck]] = {}
_results: OrderedDict[tuple[str, str], tuple[float, PictureCheck]] = OrderedDict()


def current_picture_check(path: Path, duration: float, stat_fingerprint: str, fingerprint: str) -> PictureCheck:
    with _LOCK:
        for key, check in list(_pending.items()):
            if check.done():
                del _pending[key]
                _results[key] = monotonic(), check.result()
                if len(_results) > _CACHE_LIMIT:
                    _results.popitem(last=False)
        source = stat_fingerprint, fingerprint
        if cached := _results.get(source):
            when, result = cached
            if result.state != "unavailable" or monotonic() - when < _RETRY_SECONDS:
                _results.move_to_end(source)
                return result
        if source not in _pending and len(_pending) < _WORKERS:
            _pending[source] = _CHECKS.submit(_check_catalog_file, path, duration, stat_fingerprint)
        return PictureCheck("checking")
