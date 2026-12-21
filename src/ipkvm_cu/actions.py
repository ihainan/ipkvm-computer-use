"""Unified Computer Use and out-of-band hardware ActionEngine."""

from __future__ import annotations

import contextlib
import math
import os
import tempfile
import time
import uuid
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from .backends.base import Capabilities, KvmBackend
from .config import AppConfig
from .coords import ActiveArea, CoordinateMapper
from .errors import (
    CoordinateError,
    DirtyInputError,
    IpkvmError,
    SafetyError,
    StaleFrameError,
)
from .keys import parse_key_combo, parse_modifiers, validate_type_text
from .state import CalibrationProfile, TargetState, TargetStateStore, write_all_fd
from .vision import (
    calibrate_pointer,
    crop_zoom,
    decode_image,
    draw_grid,
    encode_image,
    frame_hash,
    max_tile_diff,
    resize_for_budget,
)

ConfirmCallback = Callable[[str, dict[str, Any]], bool]


@dataclass(frozen=True)
class ImageResult:
    data: bytes
    media_type: str
    width: int
    height: int
    capture_width: int
    capture_height: int
    frame_ref: str
    captured_ts: float
    region: tuple[int, int, int, int] | None = None
    crop_hash: str | None = None


class ActionEngine:
    """Thread/process-safe Computer Use executor backed by any KvmBackend."""

    def __init__(
        self,
        config: AppConfig,
        backend: KvmBackend,
        *,
        state_store: TargetStateStore | None = None,
        confirm_callback: ConfirmCallback | None = None,
        sleep_fn: Callable[[float], None] = time.sleep,
        monotonic_fn: Callable[[], float] = time.monotonic,
        session_id: str | None = None,
    ) -> None:
        self.config = config
        self.backend = backend
        self.store = state_store or TargetStateStore(config.target_state_dir, config.target.name)
        self.confirm_callback = confirm_callback
        self._sleep = sleep_fn
        self._monotonic = monotonic_fn
        self.session_id = session_id or uuid.uuid4().hex[:12]

    def close(self) -> None:
        self.backend.close()

    # ----- Internal guards & helpers -----

    def _require_writable(self, action: str) -> None:
        if self.config.safety.read_only:
            self.store.append_audit(action, "denied", error_code="read_only")
            raise SafetyError(f"Action {action!r} blocked: read_only mode is enabled")

    def _require_clean_input(self, state: TargetState, action: str) -> None:
        if state.input_dirty or state.has_pending_inputs():
            self.store.append_audit(action, "denied", error_code="input_dirty")
            raise DirtyInputError(
                "Input state is dirty or has unconfirmed pending key/button press. "
                "Run release-all (kvm_release_all) before issuing further input."
            )

    def _require_expected_frame(
        self, state: TargetState, expect_frame: str | None, action: str
    ) -> None:
        if expect_frame is None:
            return
        if not state.frame_ref or state.frame_ref != expect_frame:
            self.store.append_audit(action, "denied", error_code="stale_frame")
            raise StaleFrameError(
                f"Expected frame_ref {expect_frame!r}, got {state.frame_ref!r}. "
                "Take a fresh screenshot before acting."
            )

    def _require_host_approval(self, category: str, action: str, details: dict[str, Any]) -> None:
        self._require_writable(action)
        if category == "power" and not self.config.safety.allow_power:
            self.store.append_audit(action, "denied", error_code="policy_power_disabled")
            raise SafetyError(
                "Power actions are disabled by host policy "
                "(set safety.allow_power = true to enable)."
            )
        if category == "msd" and not self.config.safety.allow_msd:
            self.store.append_audit(action, "denied", error_code="policy_msd_disabled")
            raise SafetyError(
                "Virtual media write actions are disabled by host policy "
                "(set safety.allow_msd = true to enable)."
            )
        if self.confirm_callback is None:
            self.store.append_audit(action, "denied", error_code="no_confirm_hook")
            raise SafetyError(
                f"Action {action!r} requires a trusted host confirmation callback; "
                "unattended execution is refused."
            )
        try:
            approved = bool(self.confirm_callback(action, details))
        except Exception as exc:
            self.store.append_audit(action, "denied", error_code="confirm_hook_error")
            raise SafetyError(f"Host confirmation hook failed closed for {action!r}") from exc
        if not approved:
            self.store.append_audit(action, "denied", error_code="user_rejected")
            raise SafetyError(f"Action {action!r} rejected by host confirmation.")

    def _active_area_for(self, cap_w: int, cap_h: int) -> tuple[ActiveArea, str | None]:
        cal = self.store.load_calibration()
        if cal is not None and cal.capture_w == cap_w and cal.capture_h == cap_h:
            try:
                cal.active_area.validate(cap_w, cap_h)
                return cal.active_area, cal.version
            except CoordinateError:
                pass
        return ActiveArea.full(cap_w, cap_h), None

    def _basis_frame_ref(
        self, raw: bytes, cap_w: int, cap_h: int, sw: int, sh: int, cal_ver: str | None
    ) -> str:
        prefix = f"{cap_w}x{cap_h}:{sw}x{sh}:{cal_ver or 'none'}:".encode()
        return frame_hash(prefix + raw)

    def _build_mapper(
        self, state: TargetState, *, require_fresh_ref: bool = True
    ) -> CoordinateMapper:
        if (
            state.capture_w is None
            or state.capture_h is None
            or state.screen_w is None
            or state.screen_h is None
            or (require_fresh_ref and state.frame_ref is None)
        ):
            raise StaleFrameError(
                "No active full-screen coordinate basis (screen changed or calibrated); "
                "take a fresh screenshot first."
            )

        active, cal_ver = self._active_area_for(state.capture_w, state.capture_h)
        if require_fresh_ref and state.calibration_version != cal_ver:
            raise StaleFrameError(
                "Calibration profile changed since the last screenshot; "
                "take a fresh screenshot first."
            )
        return CoordinateMapper(
            (state.capture_w, state.capture_h),
            (state.screen_w, state.screen_h),
            active,
        )

    def _validate_coord_pair(self, coord: Any) -> tuple[int, int]:
        if not isinstance(coord, (list, tuple)) or len(coord) != 2:
            raise CoordinateError(f"Expected coordinate [x, y], got {coord!r}")
        x, y = coord
        if (
            isinstance(x, bool)
            or isinstance(y, bool)
            or not isinstance(x, int)
            or not isinstance(y, int)
        ):
            raise CoordinateError(f"Coordinates must be integer pairs [x, y], got {coord!r}")
        return x, y

    def _record_action_ts(self, state: TargetState) -> None:
        state.last_action_ts = time.time()
        self.store.save_state(state)

    def _safe_save_state(self, state: TargetState) -> None:
        with contextlib.suppress(Exception):
            self.store.save_state(state)

    def _release_key_list(self, state: TargetState, keys: list[str]) -> Exception | None:
        first_err: Exception | None = None
        for k in reversed(keys):
            try:
                if not state.other_owners_hold_key(self.session_id, k):
                    self.backend.send_key(k, state=False, finish=False)
                state.remove_held_key(self.session_id, k)
                self._safe_save_state(state)
            except Exception as exc:
                state.input_dirty = True
                self._safe_save_state(state)
                if first_err is None:
                    first_err = exc
        return first_err

    @contextlib.contextmanager
    def _hold_keys(self, state: TargetState, keys: list[str]) -> Iterator[None]:
        """WAL-safe key hold context: records pending before pressing, rolls back on failure."""
        if not keys:
            yield
            return
        attempted: list[str] = []
        try:
            for k in keys:
                state.add_held_key(self.session_id, k, pending=True)
                self.store.save_state(state)
                attempted.append(k)
                try:
                    self.backend.send_key(k, state=True, finish=False)
                except Exception:
                    state.input_dirty = True
                    self._safe_save_state(state)
                    raise
                state.confirm_held_key(self.session_id, k)
                self.store.save_state(state)
            yield
        except BaseException:
            if attempted:
                self._release_key_list(state, attempted)
            raise
        else:
            rel_err = self._release_key_list(state, attempted)
            if rel_err is not None:
                raise rel_err

    def _wait_settle(self, state: TargetState) -> None:
        if state.last_action_ts <= 0:
            return
        settle_s = self.config.timing.settle_ms / 1000.0
        elapsed = time.time() - state.last_action_ts
        if elapsed < settle_s:
            self._sleep(settle_s - elapsed)

    # ----- Standard 17 Computer Use tools -----

    def screenshot(self, *, grid: bool = False) -> ImageResult:
        with self.store.lock():
            state = self.store.load_state()
            self._wait_settle(state)
            snap = self.backend.snapshot()
            native = decode_image(snap.data)
            cap_w, cap_h = native.size
            resized = resize_for_budget(
                native,
                max_long_edge=self.config.vision.max_long_edge,
                max_visual_tokens=self.config.vision.max_visual_tokens,
                patch_size=self.config.vision.patch_size,
            )
            sw, sh = resized.size
            out_img = draw_grid(resized) if grid else resized
            fmt = self.config.vision.screenshot_format
            encoded = encode_image(out_img, fmt=fmt, jpeg_quality=self.config.vision.jpeg_quality)
            _, cal_ver = self._active_area_for(cap_w, cap_h)
            ref = self._basis_frame_ref(snap.data, cap_w, cap_h, sw, sh, cal_ver)

            if state.capture_w != cap_w or state.capture_h != cap_h:
                state.cursor_hid = None
            state.capture_w, state.capture_h = cap_w, cap_h
            state.screen_w, state.screen_h = sw, sh
            state.frame_ref = ref
            state.last_screenshot_ts = snap.captured_ts
            state.calibration_version = cal_ver
            self.store.save_state(state)
            self.store.append_audit("screenshot", "ok", frame_ref=ref)
            return ImageResult(
                data=encoded,
                media_type=f"image/{fmt}",
                width=sw,
                height=sh,
                capture_width=cap_w,
                capture_height=cap_h,
                frame_ref=ref,
                captured_ts=snap.captured_ts,
            )

    def zoom(
        self, region: list[int] | tuple[int, int, int, int], *, grid: bool = False
    ) -> ImageResult:
        with self.store.lock():
            state = self.store.load_state()
            self._wait_settle(state)
            mapper = self._build_mapper(state)
            snap = self.backend.snapshot()
            native = decode_image(snap.data)
            cap_w, cap_h = native.size
            if (cap_w, cap_h) != (mapper.capture_w, mapper.capture_h):
                # Invalidate stale coordinate basis rather than mismatching zoom vs click coords
                state.capture_w = None
                state.capture_h = None
                state.screen_w = None
                state.screen_h = None
                state.frame_ref = None
                state.cursor_hid = None
                self.store.save_state(state)
                raise StaleFrameError(
                    f"Capture resolution changed from {mapper.capture_w}x{mapper.capture_h} "
                    f"to {cap_w}x{cap_h}; take a fresh full screenshot before zooming."
                )

            zoomed, _box = crop_zoom(
                native,
                mapper,
                region,
                max_long_edge=self.config.vision.max_long_edge,
                max_visual_tokens=self.config.vision.max_visual_tokens,
                patch_size=self.config.vision.patch_size,
                grid=grid,
            )
            fmt = self.config.vision.screenshot_format
            encoded = encode_image(zoomed, fmt=fmt, jpeg_quality=self.config.vision.jpeg_quality)
            crop_ref = frame_hash(encoded)
            basis_ref = state.frame_ref or frame_hash(snap.data)
            self.store.append_audit("zoom", "ok", region=list(region), frame_ref=basis_ref)
            return ImageResult(
                data=encoded,
                media_type=f"image/{fmt}",
                width=zoomed.size[0],
                height=zoomed.size[1],
                capture_width=cap_w,
                capture_height=cap_h,
                frame_ref=basis_ref,
                captured_ts=snap.captured_ts,
                region=(region[0], region[1], region[2], region[3]),
                crop_hash=crop_ref,
            )

    def cursor_position(self) -> tuple[int, int]:
        with self.store.lock():
            state = self.store.load_state()
            if state.cursor_hid is None or len(state.cursor_hid) != 2:
                raise CoordinateError(
                    "Cursor position is unknown "
                    "(no pointer move has been commanded since the last reset/calibration)."
                )
            mapper = self._build_mapper(state, require_fresh_ref=False)
            px, py = mapper.hid_to_screenshot(int(state.cursor_hid[0]), int(state.cursor_hid[1]))
            self.store.append_audit("cursor_position", "ok", coordinate=[px, py])
            return px, py

    def mouse_move(
        self,
        coordinate: list[int] | tuple[int, int],
        *,
        expect_frame: str | None = None,
    ) -> dict[str, Any]:
        x, y = self._validate_coord_pair(coordinate)
        with self.store.lock():
            self._require_writable("mouse_move")
            state = self.store.load_state()
            self._require_clean_input(state, "mouse_move")
            self._require_expected_frame(state, expect_frame, "mouse_move")
            mapper = self._build_mapper(state)
            hx, hy, clamped = mapper.screenshot_to_hid(
                x, y, allow_clamp=self.config.safety.allow_move_clamp
            )
            self.backend.move_abs(hx, hy)
            state.cursor_hid = [hx, hy]
            self._record_action_ts(state)
            self.store.append_audit("mouse_move", "ok", coordinate=[x, y])
            return {"coordinate": [x, y], "clamped": clamped}

    def _do_click(
        self,
        action: str,
        button: str,
        *,
        clicks: int = 1,
        coordinate: list[int] | tuple[int, int] | None = None,
        modifiers: str | None = None,
        expect_frame: str | None = None,
    ) -> dict[str, Any]:
        mod_keys = parse_modifiers(modifiers)
        coord_pair = self._validate_coord_pair(coordinate) if coordinate is not None else None
        with self.store.lock():
            self._require_writable(action)
            state = self.store.load_state()
            self._require_clean_input(state, action)
            self._require_expected_frame(state, expect_frame, action)

            if coord_pair is not None:
                mapper = self._build_mapper(state)
                hx, hy, _ = mapper.screenshot_to_hid(
                    coord_pair[0], coord_pair[1], allow_clamp=False
                )
                self.backend.move_abs(hx, hy)
                state.cursor_hid = [hx, hy]
                self.store.save_state(state)

            with self._hold_keys(state, mod_keys):
                for idx in range(clicks):
                    if idx > 0:
                        self._sleep(self.config.timing.double_click_delay_ms / 1000.0)
                    self.backend.mouse_button(button)

            self._record_action_ts(state)
            self.store.append_audit(
                action,
                "ok",
                coordinate=list(coord_pair) if coord_pair else None,
                button=button,
                has_modifiers=bool(mod_keys),
            )
            return {
                "action": action,
                "button": button,
                "clicks": clicks,
                "coordinate": list(coord_pair) if coord_pair else None,
            }

    def left_click(
        self,
        coordinate: list[int] | tuple[int, int] | None = None,
        *,
        modifiers: str | None = None,
        expect_frame: str | None = None,
    ) -> dict[str, Any]:
        return self._do_click(
            "left_click",
            "left",
            clicks=1,
            coordinate=coordinate,
            modifiers=modifiers,
            expect_frame=expect_frame,
        )

    def right_click(
        self,
        coordinate: list[int] | tuple[int, int] | None = None,
        *,
        modifiers: str | None = None,
        expect_frame: str | None = None,
    ) -> dict[str, Any]:
        return self._do_click(
            "right_click",
            "right",
            clicks=1,
            coordinate=coordinate,
            modifiers=modifiers,
            expect_frame=expect_frame,
        )

    def middle_click(
        self,
        coordinate: list[int] | tuple[int, int] | None = None,
        *,
        modifiers: str | None = None,
        expect_frame: str | None = None,
    ) -> dict[str, Any]:
        return self._do_click(
            "middle_click",
            "middle",
            clicks=1,
            coordinate=coordinate,
            modifiers=modifiers,
            expect_frame=expect_frame,
        )

    def double_click(
        self,
        coordinate: list[int] | tuple[int, int] | None = None,
        *,
        modifiers: str | None = None,
        expect_frame: str | None = None,
    ) -> dict[str, Any]:
        return self._do_click(
            "double_click",
            "left",
            clicks=2,
            coordinate=coordinate,
            modifiers=modifiers,
            expect_frame=expect_frame,
        )

    def triple_click(
        self,
        coordinate: list[int] | tuple[int, int] | None = None,
        *,
        modifiers: str | None = None,
        expect_frame: str | None = None,
    ) -> dict[str, Any]:
        return self._do_click(
            "triple_click",
            "left",
            clicks=3,
            coordinate=coordinate,
            modifiers=modifiers,
            expect_frame=expect_frame,
        )

    def left_mouse_down(self, *, expect_frame: str | None = None) -> dict[str, Any]:
        with self.store.lock():
            self._require_writable("left_mouse_down")
            state = self.store.load_state()
            self._require_clean_input(state, "left_mouse_down")
            self._require_expected_frame(state, expect_frame, "left_mouse_down")
            state.add_held_button(self.session_id, "left", pending=True)
            self.store.save_state(state)
            try:
                self.backend.mouse_button("left", state=True)
            except Exception:
                state.input_dirty = True
                self._safe_save_state(state)
                raise
            state.confirm_held_button(self.session_id, "left")
            self._record_action_ts(state)
            self.store.append_audit("left_mouse_down", "ok", button="left")
            return {"button": "left", "state": "down"}

    def left_mouse_up(self) -> dict[str, Any]:
        with self.store.lock():
            self._require_writable("left_mouse_up")
            state = self.store.load_state()
            if not state.other_owners_hold_button(self.session_id, "left"):
                try:
                    self.backend.mouse_button("left", state=False)
                except Exception:
                    state.input_dirty = True
                    self._safe_save_state(state)
                    raise
            state.remove_held_button(self.session_id, "left")
            self._record_action_ts(state)
            self.store.append_audit("left_mouse_up", "ok", button="left")
            return {"button": "left", "state": "up"}

    def left_click_drag(
        self,
        start_coordinate: list[int] | tuple[int, int],
        coordinate: list[int] | tuple[int, int],
        *,
        modifiers: str | None = None,
        expect_frame: str | None = None,
    ) -> dict[str, Any]:
        sx, sy = self._validate_coord_pair(start_coordinate)
        ex, ey = self._validate_coord_pair(coordinate)
        mod_keys = parse_modifiers(modifiers)

        with self.store.lock():
            self._require_writable("left_click_drag")
            state = self.store.load_state()
            self._require_clean_input(state, "left_click_drag")
            self._require_expected_frame(state, expect_frame, "left_click_drag")
            mapper = self._build_mapper(state)

            shx, shy, _ = mapper.screenshot_to_hid(sx, sy, allow_clamp=False)
            ehx, ehy, _ = mapper.screenshot_to_hid(ex, ey, allow_clamp=False)

            dist_px = math.hypot(ex - sx, ey - sy)
            steps = max(1, math.ceil(dist_px / max(1, self.config.timing.drag_step_px)))
            step_delay_s = self.config.timing.drag_step_delay_ms / 1000.0

            self.backend.move_abs(shx, shy)
            state.cursor_hid = [shx, shy]
            self.store.save_state(state)

            with self._hold_keys(state, mod_keys):
                state.add_held_button(self.session_id, "left", pending=True)
                self.store.save_state(state)
                button_attempted = True
                try:
                    try:
                        self.backend.mouse_button("left", state=True)
                    except Exception:
                        state.input_dirty = True
                        self._safe_save_state(state)
                        raise
                    state.confirm_held_button(self.session_id, "left")
                    self.store.save_state(state)

                    for i in range(1, steps + 1):
                        frac = i / steps
                        ix = sx + (ex - sx) * frac
                        iy = sy + (ey - sy) * frac
                        ihx, ihy, _ = mapper.screenshot_to_hid(ix, iy, allow_clamp=False)
                        self.backend.move_abs(ihx, ihy)
                        state.cursor_hid = [ihx, ihy]
                        if step_delay_s > 0 and i < steps:
                            self._sleep(step_delay_s)
                finally:
                    if button_attempted:
                        try:
                            if not state.other_owners_hold_button(self.session_id, "left"):
                                self.backend.mouse_button("left", state=False)
                            state.remove_held_button(self.session_id, "left")
                            self._safe_save_state(state)
                        except Exception:
                            state.input_dirty = True
                            self._safe_save_state(state)
                            raise

            state.cursor_hid = [ehx, ehy]
            self._record_action_ts(state)
            self.store.append_audit(
                "left_click_drag",
                "ok",
                start_coordinate=[sx, sy],
                coordinate=[ex, ey],
                has_modifiers=bool(mod_keys),
            )
            return {"start_coordinate": [sx, sy], "coordinate": [ex, ey], "steps": steps}

    def scroll(
        self,
        scroll_direction: str,
        scroll_amount: int,
        *,
        coordinate: list[int] | tuple[int, int] | None = None,
        modifiers: str | None = None,
        expect_frame: str | None = None,
    ) -> dict[str, Any]:
        direction = scroll_direction.strip().lower()
        if direction not in {"up", "down", "left", "right"}:
            raise IpkvmError(
                f"scroll_direction must be one of up/down/left/right, got {scroll_direction!r}",
                code="invalid_scroll",
            )
        if (
            isinstance(scroll_amount, bool)
            or not isinstance(scroll_amount, int)
            or scroll_amount < 1
        ):
            raise IpkvmError(
                f"scroll_amount must be a positive integer, got {scroll_amount!r}",
                code="invalid_scroll",
            )
        mod_keys = parse_modifiers(modifiers)
        coord_pair = self._validate_coord_pair(coordinate) if coordinate is not None else None

        delta_map = {
            "up": (0, scroll_amount),
            "down": (0, -scroll_amount),
            "left": (-scroll_amount, 0),
            "right": (scroll_amount, 0),
        }
        dx, dy = delta_map[direction]

        with self.store.lock():
            self._require_writable("scroll")
            state = self.store.load_state()
            self._require_clean_input(state, "scroll")
            self._require_expected_frame(state, expect_frame, "scroll")

            if coord_pair is not None:
                mapper = self._build_mapper(state)
                hx, hy, _ = mapper.screenshot_to_hid(
                    coord_pair[0], coord_pair[1], allow_clamp=False
                )
                self.backend.move_abs(hx, hy)
                state.cursor_hid = [hx, hy]
                self.store.save_state(state)

            with self._hold_keys(state, mod_keys):
                self.backend.mouse_wheel(dx, dy)

            self._record_action_ts(state)
            self.store.append_audit(
                "scroll",
                "ok",
                coordinate=list(coord_pair) if coord_pair else None,
                scroll_direction=direction,
                scroll_amount=scroll_amount,
                has_modifiers=bool(mod_keys),
            )
            return {
                "scroll_direction": direction,
                "scroll_amount": scroll_amount,
                "coordinate": list(coord_pair) if coord_pair else None,
            }

    def type_text(
        self,
        text: str,
        *,
        delay_s: float | None = None,
        expect_frame: str | None = None,
    ) -> dict[str, Any]:
        validated = validate_type_text(text, max_chars=self.config.safety.max_type_chars)
        eff_delay = self.config.timing.type_delay_s if delay_s is None else float(delay_s)
        if not math.isfinite(eff_delay) or eff_delay < 0 or eff_delay > 5.0:
            raise IpkvmError("type delay_s must be finite in [0, 5.0]", code="invalid_delay")

        with self.store.lock():
            self._require_writable("type")
            state = self.store.load_state()
            self._require_clean_input(state, "type")
            self._require_expected_frame(state, expect_frame, "type")
            self.backend.print_text(validated, delay=eff_delay)
            self._record_action_ts(state)
            self.store.append_audit("type", "ok", text_len=len(validated))
            return {"typed_chars": len(validated)}

    def key(
        self,
        text: str,
        *,
        repeat: int = 1,
        expect_frame: str | None = None,
    ) -> dict[str, Any]:
        if isinstance(repeat, bool) or not isinstance(repeat, int):
            raise IpkvmError("repeat must be an integer", code="invalid_repeat")
        if repeat < 1 or repeat > self.config.safety.max_key_repeat:
            raise IpkvmError(
                f"repeat must be between 1 and {self.config.safety.max_key_repeat}, got {repeat}",
                code="invalid_repeat",
            )
        web_keys = parse_key_combo(text)

        with self.store.lock():
            self._require_writable("key")
            state = self.store.load_state()
            self._require_clean_input(state, "key")
            self._require_expected_frame(state, expect_frame, "key")
            for idx in range(repeat):
                if idx > 0:
                    self._sleep(0.03)
                if len(web_keys) == 1:
                    self.backend.send_key(web_keys[0])
                else:
                    self.backend.send_shortcut(web_keys)
            self._record_action_ts(state)
            self.store.append_audit("key", "ok", key_count=len(web_keys), repeat=repeat)
            return {"key_count": len(web_keys), "repeat": repeat}

    def hold_key(
        self,
        text: str,
        duration: int,
        *,
        expect_frame: str | None = None,
    ) -> dict[str, Any]:
        if isinstance(duration, bool) or not isinstance(duration, int):
            raise IpkvmError(
                "hold_key duration must be a positive integer (seconds)",
                code="invalid_duration",
            )
        if duration < 1 or duration > self.config.safety.max_hold_key_s:
            raise IpkvmError(
                f"hold_key duration must be 1..{self.config.safety.max_hold_key_s} seconds",
                code="invalid_duration",
            )
        web_keys = parse_key_combo(text)

        with self.store.lock():
            self._require_writable("hold_key")
            state = self.store.load_state()
            self._require_clean_input(state, "hold_key")
            self._require_expected_frame(state, expect_frame, "hold_key")
            with self._hold_keys(state, web_keys):
                self._sleep(float(duration))
            self._record_action_ts(state)
            self.store.append_audit("hold_key", "ok", key_count=len(web_keys), duration_s=duration)
            return {"key_count": len(web_keys), "duration": duration}

    def wait(self, duration: int) -> dict[str, Any]:
        if isinstance(duration, bool) or not isinstance(duration, int):
            raise IpkvmError(
                "wait duration must be a positive integer (seconds)",
                code="invalid_duration",
            )
        if duration < 1 or duration > self.config.safety.max_wait_s:
            raise IpkvmError(
                f"wait duration must be between 1 and {self.config.safety.max_wait_s} seconds",
                code="invalid_duration",
            )
        with self.store.lock():
            self._sleep(float(duration))
            state = self.store.load_state()
            self._record_action_ts(state)
            self.store.append_audit("wait", "ok", duration_s=duration)
            return {"duration": duration}

    # ----- Out-of-band hardware tools & cleanup -----

    def status(self) -> dict[str, Any]:
        with self.store.lock():
            caps: Capabilities = self.backend.probe_capabilities()
            state = self.store.load_state()
            cal = self.store.load_calibration()
            self.store.append_audit("kvm_status", "ok")
            return {
                "target": self.config.target.name,
                "read_only": self.config.safety.read_only,
                "backend": caps.backend_kind,
                "streamer": {
                    "online": caps.streamer_online,
                    "capture_size": [caps.capture_width, caps.capture_height],
                    "fps": caps.captured_fps,
                },
                "hid": {
                    "online": caps.hid_online,
                    "keyboard_online": caps.keyboard_online,
                    "mouse_online": caps.mouse_online,
                    "mouse_absolute": caps.mouse_absolute,
                    "mouse_output": caps.mouse_output,
                    "leds": caps.keyboard_leds,
                },
                "ocr": {"enabled": caps.ocr_enabled, "langs": caps.ocr_langs},
                "msd": {
                    "enabled": caps.msd_enabled,
                    "online": caps.msd_online,
                    "busy": caps.msd_busy,
                    "connected": caps.msd_connected,
                    "image": caps.msd_image,
                    "images": sorted(caps.msd_images.keys()),
                },
                "power": {
                    "backend": caps.power_backend,
                    "channels": caps.power_channels,
                },
                "session": {
                    "session_id": self.session_id,
                    "frame_ref": state.frame_ref,
                    "screenshot_size": [state.screen_w, state.screen_h] if state.screen_w else None,
                    "input_dirty": state.input_dirty,
                    "held_keys": state.held_key_names(),
                    "held_buttons": state.held_button_names(),
                    "calibration_valid": bool(
                        cal
                        and cal.capture_w == caps.capture_width
                        and cal.capture_h == caps.capture_height
                    ),
                },
            }

    def cleanup_held_inputs(self) -> dict[str, Any]:
        """Release only keys/buttons owned by this session_id (never disrupts other sessions)."""
        with self.store.lock():
            state = self.store.load_state()
            owned_buttons = state.held_button_names(self.session_id)
            owned_keys = state.held_key_names(self.session_id)
            if not owned_buttons and not owned_keys:
                return {
                    "released_keys": 0,
                    "released_buttons": 0,
                    "input_dirty": state.input_dirty,
                }
            if self.config.safety.read_only:
                return {
                    "released_keys": 0,
                    "released_buttons": 0,
                    "input_dirty": state.input_dirty,
                }

            rel_buttons = 0
            rel_keys = 0
            failed = False

            for btn in reversed(owned_buttons):
                try:
                    if not state.other_owners_hold_button(self.session_id, btn):
                        self.backend.mouse_button(btn, state=False)
                    state.remove_held_button(self.session_id, btn)
                    rel_buttons += 1
                except Exception:
                    failed = True

            for key in reversed(owned_keys):
                try:
                    if not state.other_owners_hold_key(self.session_id, key):
                        self.backend.send_key(key, state=False, finish=False)
                    state.remove_held_key(self.session_id, key)
                    rel_keys += 1
                except Exception:
                    failed = True

            if failed:
                state.input_dirty = True
            self.store.save_state(state)
            self.store.append_audit("cleanup_held_inputs", "error" if failed else "ok")
            return {
                "released_keys": rel_keys,
                "released_buttons": rel_buttons,
                "input_dirty": state.input_dirty,
            }

    def release_all(self) -> dict[str, Any]:
        """Target-wide recovery: releases all tracked inputs across sessions and resets HID."""
        with self.store.lock():
            self._require_writable("kvm_release_all")
            state = self.store.load_state()
            for btn in reversed(state.held_button_names()):
                with contextlib.suppress(Exception):
                    self.backend.mouse_button(btn, state=False)
            for key in reversed(state.held_key_names()):
                with contextlib.suppress(Exception):
                    self.backend.send_key(key, state=False, finish=False)
            try:
                self.backend.reset_hid()
            except Exception:
                state.input_dirty = True
                self._safe_save_state(state)
                raise
            state.held_buttons.clear()
            state.held_keys.clear()
            state.input_dirty = False
            self._record_action_ts(state)
            self.store.append_audit("kvm_release_all", "ok")
            return {"status": "released", "input_dirty": False}

    def ocr(
        self,
        *,
        langs: list[str] | None = None,
        region: list[int] | tuple[int, int, int, int] | None = None,
    ) -> dict[str, Any]:
        with self.store.lock():
            state = self.store.load_state()
            box: tuple[int, int, int, int] | None = None
            if region is not None:
                mapper = self._build_mapper(state)
                box = mapper.region_to_capture_box(region)
            text = self.backend.ocr(langs=langs, box=box)
            self.store.append_audit(
                "kvm_ocr",
                "ok",
                region=list(region) if region is not None else None,
            )
            return {"text": text, "region": list(region) if region is not None else None}

    def wait_stable(
        self,
        *,
        wait_change: bool = False,
        timeout_s: float = 30.0,
        poll_interval_s: float = 0.4,
        change_threshold: float = 0.03,
        stable_threshold: float = 0.01,
        stable_frames: int = 3,
        min_stable_ms: int = 800,
    ) -> dict[str, Any]:
        if (
            not math.isfinite(timeout_s)
            or timeout_s <= 0
            or timeout_s > self.config.safety.max_wait_s
        ):
            raise IpkvmError("wait_stable timeout_s out of range", code="invalid_duration")
        if not math.isfinite(poll_interval_s) or poll_interval_s <= 0:
            raise IpkvmError(
                "wait_stable poll_interval_s must be positive", code="invalid_duration"
            )
        with self.store.lock():
            start = self._monotonic()
            deadline = start + timeout_s
            first_snap = self.backend.snapshot()
            baseline = decode_image(first_snap.data)
            prev_img = baseline
            prev_hash = frame_hash(first_snap.data)
            prev_server_ts = first_snap.server_ts

            detected_change = False
            stable_count = 0
            stable_since: float | None = None
            tile_size = self.config.vision.tile_size
            last_diff = 0.0

            while True:
                now = self._monotonic()
                remaining = deadline - now
                if remaining <= 0:
                    break
                self._sleep(min(poll_interval_s, remaining))
                if self._monotonic() > deadline:
                    break

                snap = self.backend.snapshot()
                if self._monotonic() > deadline:
                    break
                cur_hash = frame_hash(snap.data)
                cur_img = decode_image(snap.data)

                if cur_hash != prev_hash:
                    diff_from_base = max_tile_diff(baseline, cur_img, tile_size=tile_size)
                    if diff_from_base > change_threshold:
                        detected_change = True

                if wait_change and not detected_change:
                    prev_img = cur_img
                    prev_hash = cur_hash
                    prev_server_ts = snap.server_ts
                    stable_count = 0
                    stable_since = None
                    continue

                # Require proof of a fresh server capture (distinct server_ts or distinct bytes)
                has_fresh_frame = cur_hash != prev_hash or (
                    snap.server_ts is not None and snap.server_ts != prev_server_ts
                )
                if not has_fresh_frame:
                    continue

                diff_prev = (
                    0.0
                    if cur_hash == prev_hash
                    else max_tile_diff(prev_img, cur_img, tile_size=tile_size)
                )
                last_diff = diff_prev
                if diff_prev <= stable_threshold:
                    cur_mono = self._monotonic()
                    if stable_since is None:
                        stable_since = cur_mono
                    stable_count += 1
                    elapsed_stable_ms = (cur_mono - stable_since) * 1000.0
                    if (
                        stable_count >= stable_frames
                        and elapsed_stable_ms >= min_stable_ms
                        and cur_mono <= deadline
                    ):
                        self.store.append_audit("kvm_wait_stable", "ok", frame_ref=cur_hash)
                        return {
                            "stable": True,
                            "changed": detected_change,
                            "elapsed_s": round(cur_mono - start, 2),
                            "frame_ref": cur_hash,
                            "last_max_tile_diff": round(last_diff, 5),
                        }
                else:
                    stable_count = 0
                    stable_since = None
                prev_img = cur_img
                prev_hash = cur_hash
                prev_server_ts = snap.server_ts

            self.store.append_audit("kvm_wait_stable", "timeout")
            return {
                "stable": False,
                "changed": detected_change,
                "elapsed_s": round(self._monotonic() - start, 2),
                "frame_ref": prev_hash,
                "last_max_tile_diff": round(last_diff, 5),
            }

    def calibrate(self) -> dict[str, Any]:
        with self.store.lock():
            self._require_writable("kvm_calibrate")
            state = self.store.load_state()
            self._require_clean_input(state, "kvm_calibrate")
            caps = self.backend.probe_capabilities()
            if not caps.mouse_online or not caps.mouse_absolute:
                raise SafetyError("Pointer calibration requires an online absolute USB mouse.")

            # Invalidate stale screenshot ref and pointer position before moving pointer
            state.frame_ref = None
            state.cursor_hid = None
            self.store.save_state(state)

            res = calibrate_pointer(
                self.backend,
                settle_s=max(0.15, self.config.timing.settle_ms / 1000.0),
                max_residual_px=self.config.vision.max_calibration_residual_px,
            )
            version = f"cal-{int(time.time())}"
            profile = CalibrationProfile(
                target_name=self.config.target.name,
                capture_w=res.capture_size[0],
                capture_h=res.capture_size[1],
                hid_mode="absolute",
                active_area=res.active_area,
                residual_px=res.residual_px,
                validation_error_px=res.validation_error_px,
                version=version,
                created_ts=time.time(),
            )
            self.store.save_calibration(profile)
            state.calibration_version = version
            state.cursor_hid = [res.final_hid[0], res.final_hid[1]]
            state.frame_ref = None
            self._record_action_ts(state)
            self.store.append_audit("kvm_calibrate", "ok", residual_px=res.residual_px)
            return {
                "version": version,
                "capture_size": list(res.capture_size),
                "active_area": {
                    "left": round(res.active_area.left, 2),
                    "top": round(res.active_area.top, 2),
                    "width": round(res.active_area.width, 2),
                    "height": round(res.active_area.height, 2),
                },
                "residual_px": res.residual_px,
                "validation_error_px": res.validation_error_px,
            }

    def msd_status(self) -> dict[str, Any]:
        with self.store.lock():
            res = self.backend.msd_status()
            self.store.append_audit("kvm_msd_status", "ok")
            return res

    def msd_mount(self, image: str, *, cdrom: bool = True, rw: bool = False) -> dict[str, Any]:
        with self.store.lock():
            self._require_host_approval(
                "msd",
                "kvm_msd_mount",
                {"image": image, "cdrom": cdrom, "rw": rw, "target": self.config.target.name},
            )
            res = self.backend.msd_mount(image, cdrom=cdrom, rw=rw)
            self.store.append_audit("kvm_msd_mount", "ok", image_name=image)
            return res

    def msd_eject(self) -> dict[str, Any]:
        with self.store.lock():
            self._require_host_approval(
                "msd",
                "kvm_msd_eject",
                {"target": self.config.target.name},
            )
            res = self.backend.msd_eject()
            self.store.append_audit("kvm_msd_eject", "ok")
            return res

    def power_status(self) -> dict[str, Any]:
        with self.store.lock():
            res = self.backend.power_status()
            self.store.append_audit("kvm_power_status", "ok")
            return res

    def power_action(self, action: str) -> dict[str, Any]:
        with self.store.lock():
            self._require_host_approval(
                "power",
                f"kvm_power_{action}",
                {"action": action, "target": self.config.target.name},
            )
            res = self.backend.power_action(action)
            self.store.append_audit(
                "kvm_power",
                "ok",
                channel=res.get("channel") or res.get("backend"),
            )
            return res


def save_image_private(path: str | Path, data: bytes) -> Path:
    """Atomically write an image file with restrictive 0600 permissions."""
    out = Path(path).expanduser()
    out.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(dir=out.parent, prefix=".tmp-img-")
    closed = False
    try:
        os.fchmod(fd, 0o600)
        write_all_fd(fd, data)
        os.fsync(fd)
        os.close(fd)
        closed = True
        os.replace(tmp_name, out)
    except Exception:
        if not closed:
            with contextlib.suppress(OSError):
                os.close(fd)
        with contextlib.suppress(OSError):
            os.unlink(tmp_name)
        raise
    return out
