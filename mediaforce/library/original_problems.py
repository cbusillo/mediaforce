import logging
from enum import StrEnum

from mediaforce.encoding.plain_failure import known_failure_summary


_logger = logging.getLogger(__name__)


class OriginalProblem(StrEnum):
    INVALID_ID = "Invalid original approval identifier"
    ALREADY_COMPRESSED = "Mediaforce has already compressed this file"
    FORMAT_EXCEPTION = "This file's format needs a separate original-file exception or more file information"
    POSSIBLY_COMPRESSED = "Mediaforce cannot yet rule out an earlier compressed copy of this file"
    UNNEEDED_EXCEPTION = "This file has no codec or encoder match needing an exception"
    ITEM_UNAVAILABLE = "The named library item is unavailable"
    CHANGED_DURING_PREVIEW = "This file changed while preparing its list. Prepare it again."
    MISSING_OR_MOVING = "This file is missing or has an unfinished change"
    SCAN_REQUIRED = "Scan this file again before preparing its approval"
    CONFLICTING_APPROVALS = "This original has conflicting approvals"
    INVALID_FILE_LIST = "Name each file once and give its independent acquisition reason"
    INVALID_EXCEPTION = "Every exception must name one of these files and its reason"
    DISABLED_LIBRARY = "Enable this file's library before preparing its original-file approval"
    INCOMPLETE_LIST = "The original-file list is incomplete. Prepare it again."
    PREVIEW_CHANGED = "The original approval preview changed"
    PREVIEW_UNAVAILABLE = "The original approval preview is unavailable"
    CONFIRM_IN_APP = "Confirm this exact file list in the Mac app"
    MISSING_TIME_ZONE = "The saved Mac approval has no authentication time zone"
    RECEIPT_MISMATCH = "The Mac approval does not match its file list"
    FILE_CHANGED = "This file changed. Prepare an updated file list."
    CHANGED_BEFORE_SAVE = "This file changed before its approval could be saved"
    CONFLICTING_RESULT = "This approval has a conflicting result"
    OUTSIDE_LIST = "This file is outside the confirmed list"
    HISTORY_CHANGED = "This file's history changed. Prepare an updated file list."
    WRONG_HISTORY = "This file list refers to another original's history"
    NEW_HISTORY_REQUIRED = "This new original must have its own history"
    WRONG_ORIGINAL = "This file list refers to a different original"
    REUSED_IDENTITY = "This file list reuses a different original's identity"
    DECISION_CHANGED = "The original-file decision changed. Prepare an updated file list."
    WRONG_MEASUREMENTS = "This file list refers to measurements that do not belong to this original"
    SAVED_CHECKS_CHANGED = "The saved original-file checks are incomplete or changed. Prepare an updated file list."
    SOURCE_CHECKS_CHANGED = "This file or its original checks changed. Prepare an updated file list."
    OUTPUT_CHANGED = "This file or a matching compressed copy changed. Prepare an updated file list."
    APPROVAL_MISMATCH = "The approval does not match this exact preview"
    RESCAN = "The file changed since its library scan; scan it again before checking the original"
    KNOWN_OUTPUT = "A known Mediaforce output cannot be an original"
    LIBRARY_UNAVAILABLE = "The original's library is unavailable"
    CHANGED_BEFORE_RECORDING = "The file changed before its content check could be recorded"
    CURRENT_OUTPUT = "The current file is a known Mediaforce output"
    CHANGED_DURING_CHECK = "The file changed while checking its original; the check will retry"
    CHECK_FAILED = "Mediaforce couldn't check this file."

    @classmethod
    def from_saved(cls, reason: object) -> "OriginalProblem":
        return cls(reason) if isinstance(reason, str) and reason in cls else cls.CHECK_FAILED


def original_problem_reason(error: Exception) -> str:
    for reason in OriginalProblem:
        if len(error.args) == 1 and error.args[0] is reason:
            return reason.value
    _logger.error("Unexpected error checking an original file", exc_info=error)
    return OriginalProblem.CHECK_FAILED.value


def stopped_original_check_reason(detail: str | None) -> str:
    problem = OriginalProblem.from_saved(detail)
    if problem is OriginalProblem.CHANGED_DURING_CHECK:
        return "This file changed during its check."
    if problem is OriginalProblem.CHECK_FAILED:
        return known_failure_summary(detail or "") or problem.value
    return problem.value
