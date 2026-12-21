import os
import subprocess
import sys
from collections.abc import Iterator
from contextlib import contextmanager, suppress
from pathlib import Path
from typing import TextIO

from mediaforce.ops.login_item import LOGIN_ITEM_LOG_ROTATION_BYTES, SERVICE_STDERR_LOG, SERVICE_STDOUT_LOG, active_service_log


@contextmanager
def _rotate_stream(stream: TextIO, path: Path) -> Iterator[None]:
    descriptor = stream.fileno()
    original = os.dup(descriptor)
    limit = f"{LOGIN_ITEM_LOG_ROTATION_BYTES}B"
    try:
        with subprocess.Popen(
            ["/usr/sbin/rotatelogs", "-f", "-T", "-n", "2", "-L", str(active_service_log(path)), str(path), limit],
            stdin=subprocess.PIPE, stdout=subprocess.DEVNULL,
        ) as rotator:
            assert rotator.stdin is not None
            try:
                stream.flush()
                os.dup2(rotator.stdin.fileno(), descriptor)
                rotator.stdin.close()
                yield
            finally:
                with suppress(BrokenPipeError):
                    stream.flush()
                os.dup2(original, descriptor)
                try:
                    rotator.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    rotator.kill()
    finally:
        os.close(original)


def main() -> int:
    import truststore

    truststore.inject_into_ssl()
    if "service" in sys.argv[1:]:
        from mediaforce.cli import main as cli_main

        return cli_main()
    stdout_log = os.environ.pop(SERVICE_STDOUT_LOG, None)
    stderr_log = os.environ.pop(SERVICE_STDERR_LOG, None)
    if stdout_log is not None and stderr_log is not None:
        with _rotate_stream(sys.stdout, Path(stdout_log)), _rotate_stream(sys.stderr, Path(stderr_log)):
            return _run_web()
    return _run_web()


def _run_web() -> int:
    from mediaforce.web.app import main as web_main

    web_main()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
