import os
import subprocess
import sys
import traceback
from collections.abc import Iterator
from contextlib import contextmanager, suppress
from pathlib import Path
from typing import TextIO

from mediaforce.ops.login_item import LOGIN_ITEM_LOG_ROTATION_BYTES, LoginItemPaths, active_service_log, latest_service_log
from mediaforce.ops.runtime_install import bundled_app_path


@contextmanager
def _rotate_stream(stream: TextIO, path: Path) -> Iterator[None]:
    active = active_service_log(path)
    alternate = path.with_suffix(path.suffix + ".1")
    if latest_service_log(path) == active and alternate.exists() and active.samefile(alternate):
        alternate.replace(path)
    descriptor = stream.fileno()
    original = os.dup(descriptor)
    limit = f"{LOGIN_ITEM_LOG_ROTATION_BYTES}B"
    try:
        with subprocess.Popen(
            ["/usr/sbin/rotatelogs", "-f", "-T", "-n", "2", "-L", str(active), str(path), limit],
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
    service_command = "service" in sys.argv[1:]
    if not service_command and (bundle := bundled_app_path()) is not None:
        paths = LoginItemPaths(bundle, Path.home())
        if os.environ.get("XPC_SERVICE_NAME") == paths.label:
            with _rotate_stream(sys.stdout, paths.stdout_log), _rotate_stream(sys.stderr, paths.stderr_log):
                try:
                    return _run_command(service_command)
                except SystemExit as exc:
                    if isinstance(exc.code, str):
                        print(exc.code, file=sys.stderr)
                        return 1
                    raise
                except Exception:
                    traceback.print_exc()
                    return 1
    return _run_command(service_command)


def _run_command(service_command: bool) -> int:
    import truststore

    truststore.inject_into_ssl()
    if service_command:
        from mediaforce.cli import main as cli_main

        return cli_main()
    from mediaforce.web.app import main as web_main

    web_main()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
