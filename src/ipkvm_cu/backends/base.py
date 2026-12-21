"""Abstract backend contract for IP-KVM implementations."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Protocol


@dataclass(frozen=True)
class SnapshotFrame:
    data: bytes
    captured_ts: float
    content_type: str = "image/jpeg"
    server_ts: str | None = None


@dataclass(frozen=True)
class Capabilities:
    backend_kind: str
    protocol_ok: bool
    streamer_online: bool
    capture_width: int
    capture_height: int
    captured_fps: int
    hid_online: bool
    keyboard_online: bool
    mouse_online: bool
    mouse_absolute: bool
    mouse_output: str
    keyboard_leds: dict[str, bool] = field(default_factory=dict)
    ocr_enabled: bool = False
    ocr_langs: list[str] = field(default_factory=list)
    msd_enabled: bool = False
    msd_online: bool = False
    msd_busy: bool = False
    msd_connected: bool = False
    msd_image: str | None = None
    msd_images: dict[str, Any] = field(default_factory=dict)
    power_backend: str = "none"  # "atx" | "gpio" | "none"
    power_channels: dict[str, str] = field(default_factory=dict)


class KvmBackend(Protocol):
    def close(self) -> None: ...
    def probe_capabilities(self) -> Capabilities: ...
    def snapshot(self) -> SnapshotFrame: ...
    def ocr(
        self, *, langs: list[str] | None = None, box: tuple[int, int, int, int] | None = None
    ) -> str: ...
    def move_abs(self, hid_x: int, hid_y: int) -> None: ...
    def mouse_button(self, button: str, *, state: bool | None = None) -> None: ...
    def mouse_wheel(self, delta_x: int, delta_y: int) -> None: ...
    def send_key(
        self, web_key: str, *, state: bool | None = None, finish: bool = False
    ) -> None: ...
    def send_shortcut(self, web_keys: list[str]) -> None: ...
    def print_text(self, text: str, *, keymap: str = "en-us", delay: float = 0.02) -> None: ...
    def reset_hid(self) -> None: ...
    def msd_status(self) -> dict[str, Any]: ...
    def msd_mount(self, image: str, *, cdrom: bool = True, rw: bool = False) -> dict[str, Any]: ...
    def msd_eject(self) -> dict[str, Any]: ...
    def power_status(self) -> dict[str, Any]: ...
    def power_action(self, action: str) -> dict[str, Any]: ...
