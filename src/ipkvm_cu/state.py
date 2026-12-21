"""Per-target persistent session state, cross-process locking, and allowlist audit log."""

from __future__ import annotations

import contextlib
import fcntl
import json
import os
import tempfile
import time
from collections.abc import Iterator
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

from .coords import ActiveArea


def write_all_fd(fd: int, data: bytes) -> None:
    """Write entire buffer to file descriptor, handling partial writes."""
    view = memoryview(data)
    written = 0
    while written < len(view):
        n = os.write(fd, view[written:])
        if n <= 0:
            raise OSError("Short write returned 0 bytes")
        written += n


def _normalize_held_entries(raw: Any) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    if not isinstance(raw, list):
        return out
    for item in raw:
        if isinstance(item, dict) and "name" in item:
            out.append(
                {
                    "owner": str(item.get("owner", "")),
                    "name": str(item["name"]),
                    "pending": bool(item.get("pending", False)),
                }
            )
        elif isinstance(item, str) and item:
            out.append({"owner": "", "name": item, "pending": False})
    return out


@dataclass
class CalibrationProfile:
    target_name: str
    capture_w: int
    capture_h: int
    hid_mode: str
    active_area: ActiveArea
    residual_px: float
    validation_error_px: float
    version: str
    created_ts: float

    def to_dict(self) -> dict[str, Any]:
        return {
            "target_name": self.target_name,
            "capture_w": self.capture_w,
            "capture_h": self.capture_h,
            "hid_mode": self.hid_mode,
            "active_area": asdict(self.active_area),
            "residual_px": self.residual_px,
            "validation_error_px": self.validation_error_px,
            "version": self.version,
            "created_ts": self.created_ts,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> CalibrationProfile:
        aa = data["active_area"]
        return cls(
            target_name=str(data["target_name"]),
            capture_w=int(data["capture_w"]),
            capture_h=int(data["capture_h"]),
            hid_mode=str(data["hid_mode"]),
            active_area=ActiveArea(
                left=float(aa["left"]),
                top=float(aa["top"]),
                width=float(aa["width"]),
                height=float(aa["height"]),
            ),
            residual_px=float(data["residual_px"]),
            validation_error_px=float(data["validation_error_px"]),
            version=str(data["version"]),
            created_ts=float(data["created_ts"]),
        )


@dataclass
class TargetState:
    capture_w: int | None = None
    capture_h: int | None = None
    screen_w: int | None = None
    screen_h: int | None = None
    frame_ref: str | None = None
    last_screenshot_ts: float | None = None
    last_action_ts: float = 0.0
    cursor_hid: list[int] | None = None
    held_keys: list[dict[str, Any]] = field(default_factory=list)
    held_buttons: list[dict[str, Any]] = field(default_factory=list)
    input_dirty: bool = False
    calibration_version: str | None = None

    def has_pending_inputs(self) -> bool:
        return any(e.get("pending") for e in self.held_keys) or any(
            e.get("pending") for e in self.held_buttons
        )

    def add_held_key(self, owner: str, key: str, *, pending: bool = False) -> None:
        for e in self.held_keys:
            if e["owner"] == owner and e["name"] == key:
                e["pending"] = pending
                return
        self.held_keys.append({"owner": owner, "name": key, "pending": pending})

    def confirm_held_key(self, owner: str, key: str) -> None:
        for e in self.held_keys:
            if e["owner"] == owner and e["name"] == key:
                e["pending"] = False
                return

    def remove_held_key(self, owner: str, key: str) -> None:
        for i in range(len(self.held_keys) - 1, -1, -1):
            if self.held_keys[i]["name"] == key and (
                self.held_keys[i]["owner"] == owner or not owner
            ):
                self.held_keys.pop(i)
                return

    def add_held_button(self, owner: str, button: str, *, pending: bool = False) -> None:
        for e in self.held_buttons:
            if e["owner"] == owner and e["name"] == button:
                e["pending"] = pending
                return
        self.held_buttons.append({"owner": owner, "name": button, "pending": pending})

    def confirm_held_button(self, owner: str, button: str) -> None:
        for e in self.held_buttons:
            if e["owner"] == owner and e["name"] == button:
                e["pending"] = False
                return

    def remove_held_button(self, owner: str, button: str) -> None:
        for i in range(len(self.held_buttons) - 1, -1, -1):
            if self.held_buttons[i]["name"] == button and (
                self.held_buttons[i]["owner"] == owner or not owner
            ):
                self.held_buttons.pop(i)
                return

    def other_owners_hold_key(self, owner: str, key: str) -> bool:
        return any(e["name"] == key and e["owner"] != owner for e in self.held_keys)

    def other_owners_hold_button(self, owner: str, button: str) -> bool:
        return any(e["name"] == button and e["owner"] != owner for e in self.held_buttons)

    def held_key_names(self, owner: str | None = None) -> list[str]:
        if owner is None:
            return [e["name"] for e in self.held_keys]
        return [e["name"] for e in self.held_keys if e["owner"] == owner]

    def held_button_names(self, owner: str | None = None) -> list[str]:
        if owner is None:
            return [e["name"] for e in self.held_buttons]
        return [e["name"] for e in self.held_buttons if e["owner"] == owner]

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> TargetState:
        return cls(
            capture_w=data.get("capture_w"),
            capture_h=data.get("capture_h"),
            screen_w=data.get("screen_w"),
            screen_h=data.get("screen_h"),
            frame_ref=data.get("frame_ref"),
            last_screenshot_ts=data.get("last_screenshot_ts"),
            last_action_ts=float(data.get("last_action_ts", 0.0)),
            cursor_hid=data.get("cursor_hid"),
            held_keys=_normalize_held_entries(data.get("held_keys")),
            held_buttons=_normalize_held_entries(data.get("held_buttons")),
            input_dirty=bool(data.get("input_dirty", False)),
            calibration_version=data.get("calibration_version"),
        )


_AUDIT_ALLOWED_FIELDS: frozenset[str] = frozenset(
    {
        "ts",
        "target",
        "action",
        "status",
        "error_code",
        "coordinate",
        "start_coordinate",
        "region",
        "frame_ref",
        "duration_s",
        "repeat",
        "scroll_direction",
        "scroll_amount",
        "text_len",
        "key_count",
        "has_modifiers",
        "button",
        "channel",
        "image_name",
        "residual_px",
    }
)


class TargetStateStore:
    """Manages per-target state, calibration, exclusive file lock, and allowlisted audit logs."""

    def __init__(self, state_dir: Path, target_name: str) -> None:
        self.state_dir = state_dir
        self.target_name = target_name
        self.state_path = state_dir / "state.json"
        self.calibration_path = state_dir / "calibration.json"
        self.lock_path = state_dir / "target.lock"
        self.audit_path = state_dir / "audit.jsonl"
        self._ensure_dir()

    def _ensure_dir(self) -> None:
        self.state_dir.mkdir(parents=True, exist_ok=True)
        try:
            os.chmod(self.state_dir, 0o700)
        except OSError:
            pass

    @contextlib.contextmanager
    def lock(self) -> Iterator[None]:
        self._ensure_dir()
        fd = os.open(self.lock_path, os.O_CREAT | os.O_RDWR, 0o600)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX)
            yield
        finally:
            try:
                fcntl.flock(fd, fcntl.LOCK_UN)
            finally:
                os.close(fd)

    def _atomic_write_json(self, path: Path, payload: dict[str, Any]) -> None:
        self._ensure_dir()
        data = json.dumps(payload, indent=2, sort_keys=True).encode("utf-8")
        fd, tmp_name = tempfile.mkstemp(dir=self.state_dir, prefix=".tmp-", suffix=".json")
        closed = False
        try:
            os.fchmod(fd, 0o600)
            write_all_fd(fd, data)
            os.fsync(fd)
            os.close(fd)
            closed = True
            os.replace(tmp_name, path)
        except Exception:
            if not closed:
                with contextlib.suppress(OSError):
                    os.close(fd)
            with contextlib.suppress(OSError):
                os.unlink(tmp_name)
            raise

    def load_state(self) -> TargetState:
        if not self.state_path.is_file():
            return TargetState()
        try:
            data = json.loads(self.state_path.read_text(encoding="utf-8"))
            return TargetState.from_dict(data)
        except Exception:
            return TargetState(input_dirty=True)

    def save_state(self, state: TargetState) -> None:
        self._atomic_write_json(self.state_path, state.to_dict())

    def load_calibration(self) -> CalibrationProfile | None:
        if not self.calibration_path.is_file():
            return None
        try:
            data = json.loads(self.calibration_path.read_text(encoding="utf-8"))
            return CalibrationProfile.from_dict(data)
        except Exception:
            return None

    def save_calibration(self, profile: CalibrationProfile) -> None:
        self._atomic_write_json(self.calibration_path, profile.to_dict())

    def append_audit(self, action: str, status: str, **meta: Any) -> None:
        """Append one allowlisted JSONL audit record (never records raw text/OCR/secrets)."""
        self._ensure_dir()
        entry: dict[str, Any] = {
            "ts": round(time.time(), 3),
            "target": self.target_name,
            "action": action,
            "status": status,
        }
        for key, value in meta.items():
            if key in _AUDIT_ALLOWED_FIELDS and value is not None:
                entry[key] = value
        line = (json.dumps(entry, ensure_ascii=True, sort_keys=True) + "\n").encode("utf-8")
        fd = os.open(self.audit_path, os.O_CREAT | os.O_WRONLY | os.O_APPEND, 0o600)
        try:
            write_all_fd(fd, line)
        finally:
            os.close(fd)
