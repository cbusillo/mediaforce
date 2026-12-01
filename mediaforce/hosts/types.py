from dataclasses import dataclass, field

DEFAULT_HOST_CAPABILITIES = ("encode_queue",)
DEFAULT_HOST_MEDIA_ACCESS = "mounted"
DEFAULT_WAKE_WAIT_SECONDS = 60
REMOTE_STATUS_RETRY_DELAY_SECONDS = 1.0
REMOTE_SHELL_PATH = "/opt/homebrew/opt/ffmpeg-full/bin:/usr/local/opt/ffmpeg-full/bin:/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin"
FFMPEG_MISSING_ISSUE = "ffmpeg is not installed on the remote PATH."
AB_AV1_MISSING_ISSUE = "ab-av1 is not installed on the remote PATH."
SAMPLE_METRIC_MISSING_ISSUE = "ffmpeg is missing both libvmaf and xpsnr support required for sampled calibration."
# One second of a generated test pattern measured against itself: cheap, and it fails exactly
# when libvmaf cannot load a model.
VMAF_SELF_TEST_ARGS = (
    "-v", "error", "-f", "lavfi", "-i", "testsrc=d=1:s=64x64:r=5",
    "-f", "lavfi", "-i", "testsrc=d=1:s=64x64:r=5", "-lavfi", "libvmaf", "-f", "null", "-",
)
# ffmpeg's own words when libvmaf has no model to load. Seeing them in a failure means the
# computer is misconfigured; they say nothing about the file being encoded.
VMAF_MODEL_LOAD_FAILURE_MARKERS = ("could not load libvmaf model", "no such built-in model")


def is_vmaf_model_load_failure(message: str) -> bool:
    lowered = message.lower()
    return any(marker in lowered for marker in VMAF_MODEL_LOAD_FAILURE_MARKERS)


STORAGE_IO_FAILURE_MARKERS = (
    "input/output error",
    "resource busy",
    "stale nfs file handle",
    "device not configured",
    "socket is not connected",
)


def is_storage_io_failure(message: str) -> bool:
    """A read or write on the media share failed mid-encode; it says nothing about the source or the settings."""
    lowered = message.lower()
    return any(marker in lowered for marker in STORAGE_IO_FAILURE_MARKERS)


FFMPEG_STOP_SIGNAL_EXIT_MARKER = "exiting normally, received signal 15"


def is_stop_signal_exit(message: str) -> bool:
    return FFMPEG_STOP_SIGNAL_EXIT_MARKER in message.lower()


VMAF_MODEL_MISSING_ISSUE = (
    "ffmpeg lists libvmaf but cannot run a VMAF measurement on this computer, usually because libvmaf "
    "was built without its built-in models (that build step needs xxd). Rebuild or reinstall libvmaf with "
    "models before this computer measures quality."
)
SAMPLE_AV1_ENCODER_MISSING_ISSUE = "ffmpeg is missing libsvtav1 support required for sampled calibration."
LINUX_SAMPLE_CALIBRATION_UNSUPPORTED_ISSUE = "Sampled calibration is not supported on Linux hosts."
SOURCE_ROOT_READ_MISSING_ISSUE = "Mediaforce can't read the media folder on this computer:"
STAGING_ROOT_WRITE_MISSING_ISSUE = "Mediaforce can't write to its work folder on this computer:"


@dataclass(slots=True)
class HostStatus:
    key: str
    label: str
    mode: str
    priority: int
    capabilities: list[str]
    available: bool
    message: str
    missing_paths: list[str]
    repo_path: str | None = None
    ffmpeg_path: str | None = None
    platform: str = "unknown"
    videotoolbox_available: bool | None = None
    schedule_timezone: str | None = None
    utc_offset_minutes: int | None = None
    issues: list[str] = field(default_factory=list)
    missing_mounts: list[str] = field(default_factory=list)
    detail: str | None = None
    setup_supported: bool = False
    setup_requires_password: bool = False
    trust_reset_supported: bool = False
    probe_available: bool | None = None
    check_failure: str | None = None
    computer_model: str | None = None
    tool_target: dict[str, str] = field(default_factory=dict)
    tool_message: str | None = None
    size_search_tools: str | None = None
    repair_video_tools: bool = False
    dark_wake: bool = False
    tool_detail: str | None = None

    def hold_for_tool_update(self, message: str) -> None:
        self.available = False
        self.tool_message = message
        if not self.issues and not self.missing_mounts and not self.missing_paths:
            self.message = message
        self.issues.append(message)

    @property
    def can_update_tools(self) -> bool:
        return bool(self.tool_target and not self.missing_mounts and not self.setup_requires_password and
                    (self.platform == "linux" or (self.platform == "macos" and
                     "Xcode Command Line Tools are not installed on the remote Mac." not in self.issues)))


@dataclass(slots=True)
class HostSetupResult:
    ok: bool
    message: str
    detail: str | None = None
    performed_steps: list[str] = field(default_factory=list)
    requires_password: bool = False
    failure_kind: str | None = None


class HostReadinessError(RuntimeError):
    def __init__(self, message: str, *, failure_kind: str) -> None:
        super().__init__(message)
        self.failure_kind = failure_kind


__all__ = [
    "AB_AV1_MISSING_ISSUE",
    "DEFAULT_HOST_CAPABILITIES",
    "DEFAULT_HOST_MEDIA_ACCESS",
    "DEFAULT_WAKE_WAIT_SECONDS",
    "FFMPEG_MISSING_ISSUE",
    "HostSetupResult",
    "HostStatus",
    "HostReadinessError",
    "LINUX_SAMPLE_CALIBRATION_UNSUPPORTED_ISSUE",
    "REMOTE_SHELL_PATH",
    "REMOTE_STATUS_RETRY_DELAY_SECONDS",
    "SAMPLE_AV1_ENCODER_MISSING_ISSUE",
    "SAMPLE_METRIC_MISSING_ISSUE",
    "SOURCE_ROOT_READ_MISSING_ISSUE",
    "STAGING_ROOT_WRITE_MISSING_ISSUE",
    "VMAF_MODEL_MISSING_ISSUE",
    "VMAF_SELF_TEST_ARGS",
    "is_stop_signal_exit",
    "is_storage_io_failure",
    "is_vmaf_model_load_failure",
]
