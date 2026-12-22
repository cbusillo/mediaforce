from collections import OrderedDict
import json
import signal
import subprocess
import sys
from dataclasses import asdict, dataclass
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


_MAX_CONCURRENT_CHECKS = 2
_CHECK_TIMEOUT_SECONDS = 300
_CACHE_LIMIT = 512
_RETRY_SECONDS = 60
_LOCK = Lock()
_pending: dict[tuple[str, str], subprocess.Popen[bytes]] = {}
_results: OrderedDict[tuple[str, str], tuple[float, PictureCheck]] = OrderedDict()


def _collect_checks() -> None:
    for key, process in list(_pending.items()):
        if process.poll() is None:
            continue
        del _pending[key]
        output, _ = process.communicate()
        result = PictureCheck(**json.loads(output)) if process.returncode == 0 else PictureCheck("unavailable")
        _results[key] = monotonic(), result
        if len(_results) > _CACHE_LIMIT:
            _results.popitem(last=False)


def picture_check_inputs() -> object:
    with _LOCK:
        _collect_checks()
        now = monotonic()
        return frozenset((key, when, result.state == "unavailable" and now - when >= _RETRY_SECONDS)
                         for key, (when, result) in _results.items())


def current_picture_check(path: Path, duration: float, stat_fingerprint: str, fingerprint: str) -> PictureCheck:
    with _LOCK:
        _collect_checks()
        source = stat_fingerprint, fingerprint
        if cached := _results.get(source):
            when, result = cached
            if result.state != "unavailable" or monotonic() - when < _RETRY_SECONDS:
                _results.move_to_end(source)
                return result
        if source not in _pending and len(_pending) < _MAX_CONCURRENT_CHECKS:
            try:
                _pending[source] = subprocess.Popen(
                    [sys.executable, "-m", "mediaforce.library.picture_damage", str(path), str(duration),
                     stat_fingerprint, str(_CHECK_TIMEOUT_SECONDS)],
                    stdout=subprocess.PIPE,
                )
            except OSError:
                return PictureCheck("unavailable")
        return cached[1] if cached else PictureCheck("checking")


if __name__ == "__main__":
    source_path, declared_duration, catalog_fingerprint, timeout = sys.argv[1:]
    signal.alarm(int(timeout))
    print(json.dumps(asdict(_check_catalog_file(Path(source_path), float(declared_duration), catalog_fingerprint))))
