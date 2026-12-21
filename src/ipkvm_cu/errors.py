"""Exception hierarchy for ipkvm-computer-use."""

from __future__ import annotations


class IpkvmError(Exception):
    """Base error with a machine-readable error code."""

    code: str = "ipkvm_error"

    def __init__(self, message: str, *, code: str | None = None) -> None:
        super().__init__(message)
        if code is not None:
            self.code = code


class ConfigError(IpkvmError):
    code = "config_error"


class ProtocolError(IpkvmError):
    code = "protocol_error"


class AuthError(IpkvmError):
    code = "auth_error"


class HidOfflineError(IpkvmError):
    code = "hid_offline"


class CoordinateError(IpkvmError):
    code = "coordinate_error"


class SafetyError(IpkvmError):
    code = "safety_denied"


class DirtyInputError(IpkvmError):
    code = "input_dirty"


class StaleFrameError(IpkvmError):
    code = "stale_frame"


class TimeoutUnknownError(IpkvmError):
    """Raised when a non-idempotent hardware call timed out and state is unknown."""

    code = "timeout_unknown"


class CalibrationError(IpkvmError):
    code = "calibration_failed"
