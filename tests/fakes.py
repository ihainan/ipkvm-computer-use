"""Strict fake kvmd HTTP transport with independent key table and post-action fault injection."""

from __future__ import annotations

import io
import json
from typing import Any

import httpx
from PIL import Image, ImageDraw

from ipkvm_cu.coords import HID_MAX, HID_MIN, HID_SPAN, ActiveArea

# Independent copy of kvmd WEB_TO_EVDEV keys (not imported from production keys.py)
_FAKE_KVMD_KEYS: frozenset[str] = frozenset(
    {
        "AltLeft",
        "AltRight",
        "ArrowDown",
        "ArrowLeft",
        "ArrowRight",
        "ArrowUp",
        "AudioVolumeDown",
        "AudioVolumeMute",
        "AudioVolumeUp",
        "Backquote",
        "Backslash",
        "Backspace",
        "BracketLeft",
        "BracketRight",
        "CapsLock",
        "Comma",
        "ContextMenu",
        "ControlLeft",
        "ControlRight",
        "Convert",
        "Delete",
        "Digit0",
        "Digit1",
        "Digit2",
        "Digit3",
        "Digit4",
        "Digit5",
        "Digit6",
        "Digit7",
        "Digit8",
        "Digit9",
        "End",
        "Enter",
        "Equal",
        "Escape",
        "F1",
        "F2",
        "F3",
        "F4",
        "F5",
        "F6",
        "F7",
        "F8",
        "F9",
        "F10",
        "F11",
        "F12",
        "F20",
        "Home",
        "Insert",
        "IntlBackslash",
        "IntlRo",
        "IntlYen",
        "KanaMode",
        "KeyA",
        "KeyB",
        "KeyC",
        "KeyD",
        "KeyE",
        "KeyF",
        "KeyG",
        "KeyH",
        "KeyI",
        "KeyJ",
        "KeyK",
        "KeyL",
        "KeyM",
        "KeyN",
        "KeyO",
        "KeyP",
        "KeyQ",
        "KeyR",
        "KeyS",
        "KeyT",
        "KeyU",
        "KeyV",
        "KeyW",
        "KeyX",
        "KeyY",
        "KeyZ",
        "MetaLeft",
        "MetaRight",
        "Minus",
        "NonConvert",
        "NumLock",
        "Numpad0",
        "Numpad1",
        "Numpad2",
        "Numpad3",
        "Numpad4",
        "Numpad5",
        "Numpad6",
        "Numpad7",
        "Numpad8",
        "Numpad9",
        "NumpadAdd",
        "NumpadDecimal",
        "NumpadDivide",
        "NumpadEnter",
        "NumpadMultiply",
        "NumpadSubtract",
        "PageDown",
        "PageUp",
        "Pause",
        "Period",
        "Power",
        "PrintScreen",
        "Quote",
        "ScrollLock",
        "Semicolon",
        "ShiftLeft",
        "ShiftRight",
        "Slash",
        "Space",
        "Tab",
    }
)


class FakeKvmdTransport(httpx.BaseTransport):
    """Strict kvmd simulator with pre-action, post-action timeout, and independent HID flags."""

    def __init__(
        self,
        *,
        username: str = "admin",
        password: str = "secret",
        capture_size: tuple[int, int] = (1920, 1080),
        active_area: ActiveArea | None = None,
        draw_cursor: bool = True,
        hid_online: bool = True,
        keyboard_online: bool | None = None,
        mouse_online: bool | None = None,
        mouse_absolute: bool = True,
        ocr_enabled: bool = True,
        ocr_langs: list[str] | None = None,
        ocr_text: str = "Install Ubuntu 26.04 LTS",
        power_mode: str = "gpio",
        msd_images: dict[str, Any] | None = None,
    ) -> None:
        self.username = username
        self.password = password
        self.capture_size = capture_size
        self.active_area = active_area or ActiveArea.full(*capture_size)
        self.draw_cursor = draw_cursor
        self.hid_online = hid_online
        self.keyboard_online = hid_online if keyboard_online is None else keyboard_online
        self.mouse_online = hid_online if mouse_online is None else mouse_online
        self.lazy_hid_wake = False
        self.mouse_absolute = mouse_absolute
        self.ocr_enabled = ocr_enabled
        self.ocr_langs = ocr_langs if ocr_langs is not None else ["eng", "chi_sim"]
        self.ocr_text = ocr_text
        self.power_mode = power_mode
        self.msd_images = msd_images if msd_images is not None else {"ubuntu.iso": {"size": 1024}}
        self.msd_connected = False
        self.msd_image: str | None = None
        self.msd_cdrom = True
        self.msd_rw = False
        self.msd_busy = False

        self.cursor_hid: tuple[int, int] = (0, 0)
        self.held_buttons: set[str] = set()
        self.held_keys: set[str] = set()
        self.events: list[dict[str, Any]] = []
        self.frame_counter = 0
        self.animated_noise = False
        self.small_patch_toggle = False
        self.fail_on_path: dict[str, Exception | int] = {}
        self.timeout_after_apply_once: set[str] = set()
        self.fail_next_button_release = False
        self.fail_on_key_press: str | None = None
        self.redirect_path: str | None = None
        self.emit_server_ts: bool = True
        self.atx_raw_result: dict[str, Any] | None = None
        self.http_504_after_apply_once: set[str] = set()

    def _json_resp(self, payload: dict[str, Any], status_code: int = 200) -> httpx.Response:
        return httpx.Response(
            status_code=status_code,
            headers={"content-type": "application/json"},
            content=json.dumps(payload).encode("utf-8"),
        )

    def _err(self, name: str, msg: str, status_code: int = 400) -> httpx.Response:
        return self._json_resp(
            {"ok": False, "result": {"error": name, "error_msg": msg}},
            status_code=status_code,
        )

    def _render_frame(self) -> bytes:
        self.frame_counter += 1
        w, h = self.capture_size
        img = Image.new("RGB", (w, h), (10, 10, 10))
        draw = ImageDraw.Draw(img)

        aa = self.active_area
        draw.rectangle(
            [int(aa.left), int(aa.top), int(aa.left + aa.width - 1), int(aa.top + aa.height - 1)],
            fill=(40, 50, 65),
        )
        draw.rectangle([100, 100, 260, 160], fill=(70, 110, 180))

        if self.small_patch_toggle:
            draw.rectangle([500, 500, 509, 509], fill=(255, 255, 255))

        if self.animated_noise:
            val = (self.frame_counter * 73) % 255
            draw.rectangle(
                [w // 4, h // 4, 3 * w // 4, 3 * h // 4],
                fill=(val, (val + 90) % 255, 180),
            )

        if self.draw_cursor:
            u = (self.cursor_hid[0] - HID_MIN) / HID_SPAN
            v = (self.cursor_hid[1] - HID_MIN) / HID_SPAN
            cx = round(aa.left + u * (aa.width - 1))
            cy = round(aa.top + v * (aa.height - 1))
            # Draw standard arrow cursor with solid vertical left edge and hotspot at (cx, cy)
            draw.polygon([(cx, cy), (cx + 11, cy + 11), (cx, cy + 15)], fill=(255, 255, 255))
            draw.line([(cx, cy), (cx, cy + 15)], fill=(255, 255, 255), width=2)
            draw.point((cx, cy), fill=(255, 255, 255))

        buf = io.BytesIO()
        img.save(buf, format="JPEG", quality=95)
        return buf.getvalue()

    def _maybe_post_timeout(self, path: str) -> httpx.Response | None:
        if path in self.timeout_after_apply_once:
            self.timeout_after_apply_once.discard(path)
            raise httpx.ReadTimeout(f"Simulated post-apply timeout on {path}")
        if path in self.http_504_after_apply_once:
            self.http_504_after_apply_once.discard(path)
            return httpx.Response(
                status_code=504,
                headers={"content-type": "text/html"},
                content=b"<html>504 Gateway Timeout</html>",
            )
        return None

    def handle_request(self, request: httpx.Request) -> httpx.Response:
        path = request.url.path
        params = dict(request.url.params)

        if self.redirect_path and path == self.redirect_path:
            return httpx.Response(status_code=302, headers={"location": "https://evil.example/"})

        u = request.headers.get("X-KVMD-User")
        p = request.headers.get("X-KVMD-Passwd")
        if not u or not p:
            return self._err("UnauthorizedError", "Missing auth headers", status_code=401)
        if u != self.username or p != self.password:
            return self._err("ForbiddenError", "Invalid credentials", status_code=403)

        if path in self.fail_on_path:
            f = self.fail_on_path[path]
            if isinstance(f, Exception):
                raise f
            return self._err("InjectedError", "Injected failure", status_code=f)

        if path == "/api/streamer" and request.method == "GET":
            return self._json_resp(
                {
                    "ok": True,
                    "result": {
                        "streamer": {
                            "source": {
                                "online": True,
                                "captured_fps": 60,
                                "resolution": {
                                    "width": self.capture_size[0],
                                    "height": self.capture_size[1],
                                },
                            }
                        }
                    },
                }
            )

        if path == "/api/streamer/ocr" and request.method == "GET":
            return self._json_resp(
                {
                    "ok": True,
                    "result": {
                        "ocr": {
                            "enabled": self.ocr_enabled,
                            "langs": {"available": list(self.ocr_langs), "default": ["eng"]},
                        }
                    },
                }
            )

        if path == "/api/streamer/snapshot" and request.method == "GET":
            if params.get("ocr") == "true":
                if not self.ocr_enabled:
                    return self._err("UnavailableError", "OCR disabled", status_code=503)
                req_langs = [s for s in params.get("ocr_langs", "").split(",") if s]
                for lang in req_langs:
                    if lang not in self.ocr_langs:
                        return self._err(
                            "ValidatorError", f"Invalid OCR lang {lang}", status_code=400
                        )
                return httpx.Response(
                    status_code=200,
                    headers={"content-type": "text/plain; charset=utf-8"},
                    content=self.ocr_text.encode("utf-8"),
                )
            headers = {"content-type": "image/jpeg"}
            if self.emit_server_ts:
                headers["x-timestamp"] = f"{1700000000 + self.frame_counter}.000000"
            return httpx.Response(
                status_code=200,
                headers=headers,
                content=self._render_frame(),
            )

        if path == "/api/hid" and request.method == "GET":
            return self._json_resp(
                {
                    "ok": True,
                    "result": {
                        "online": self.hid_online,
                        "keyboard": {
                            "online": self.keyboard_online,
                            "leds": {"caps": False, "num": True, "scroll": False},
                        },
                        "mouse": {
                            "online": self.mouse_online,
                            "absolute": self.mouse_absolute,
                            "outputs": {"active": "usb" if self.mouse_absolute else "usb_rel"},
                        },
                    },
                }
            )

        if path == "/api/hid/events/send_mouse_move" and request.method == "POST":
            tx = int(params["to_x"])
            ty = int(params["to_y"])
            if not (HID_MIN <= tx <= HID_MAX and HID_MIN <= ty <= HID_MAX):
                return self._err("ValidatorError", "Mouse move out of range", status_code=400)
            self.cursor_hid = (tx, ty)
            if self.lazy_hid_wake and self.hid_online:
                self.mouse_online = True
            self.events.append({"op": "move", "to_x": tx, "to_y": ty})
            self._maybe_post_timeout(path)
            return self._json_resp({"ok": True, "result": {}})

        if path == "/api/hid/events/send_mouse_button" and request.method == "POST":
            btn = params.get("button", "")
            if btn not in {"left", "right", "middle", "up", "down"}:
                return self._err("ValidatorError", "Invalid button", status_code=400)
            state = params.get("state")
            if state == "false" and self.fail_next_button_release:
                self.fail_next_button_release = False
                return self._err("HidError", "Simulated release failure", status_code=500)
            if state == "true":
                self.held_buttons.add(btn)
            elif state == "false":
                self.held_buttons.discard(btn)
            self.events.append({"op": "button", "button": btn, "state": state})
            self._maybe_post_timeout(path)
            return self._json_resp({"ok": True, "result": {}})

        if path == "/api/hid/events/send_mouse_wheel" and request.method == "POST":
            dx = int(params["delta_x"])
            dy = int(params["delta_y"])
            if not (-127 <= dx <= 127 and -127 <= dy <= 127):
                return self._err("ValidatorError", "Wheel delta out of range", status_code=400)
            self.events.append({"op": "wheel", "delta_x": dx, "delta_y": dy})
            gw = self._maybe_post_timeout(path)
            if gw is not None:
                return gw
            return self._json_resp({"ok": True, "result": {}})

        if path == "/api/hid/events/send_key" and request.method == "POST":
            key = params.get("key", "")
            if key not in _FAKE_KVMD_KEYS:
                return self._err("ValidatorError", f"Invalid key {key}", status_code=400)
            state = params.get("state")
            if state == "true" and self.fail_on_key_press == key:
                self.fail_on_key_press = None
                return self._err(
                    "HidError", f"Simulated key press failure for {key}", status_code=500
                )
            if state == "true":
                self.held_keys.add(key)
            elif state == "false":
                self.held_keys.discard(key)
            if self.lazy_hid_wake and self.hid_online:
                self.keyboard_online = True
            self.events.append({"op": "key", "key": key, "state": state})
            self._maybe_post_timeout(path)
            return self._json_resp({"ok": True, "result": {}})

        if path == "/api/hid/events/send_shortcut" and request.method == "POST":
            keys = [k for k in params.get("keys", "").split(",") if k]
            for k in keys:
                if k not in _FAKE_KVMD_KEYS:
                    return self._err("ValidatorError", f"Invalid key {k}", status_code=400)
            self.events.append({"op": "shortcut", "keys": keys})
            self._maybe_post_timeout(path)
            return self._json_resp({"ok": True, "result": {}})

        if path == "/api/hid/print" and request.method == "POST":
            if "keymap" not in params or "delay" not in params or "limit" not in params:
                return self._err("ValidatorError", "Missing print params", status_code=400)
            text = request.content.decode("utf-8")
            self.events.append({"op": "print", "text": text, "delay": params.get("delay")})
            self._maybe_post_timeout(path)
            return self._json_resp({"ok": True, "result": {}})

        if path == "/api/hid/reset" and request.method == "POST":
            self.held_buttons.clear()
            self.held_keys.clear()
            self.events.append({"op": "reset"})
            return self._json_resp({"ok": True, "result": {}})

        if path == "/api/msd" and request.method == "GET":
            return self._json_resp(
                {
                    "ok": True,
                    "result": {
                        "enabled": True,
                        "online": True,
                        "busy": self.msd_busy,
                        "drive": {
                            "connected": self.msd_connected,
                            "image": self.msd_image,
                            "cdrom": self.msd_cdrom,
                            "rw": self.msd_rw,
                        },
                        "storage": {"images": self.msd_images},
                    },
                }
            )

        if path == "/api/msd/set_params" and request.method == "POST":
            img_name = params.get("image")
            if img_name not in self.msd_images:
                return self._err("NotFoundError", "Image not found", status_code=404)
            self.msd_image = img_name
            self.msd_cdrom = params.get("cdrom") == "true"
            self.msd_rw = params.get("rw") == "true"
            self.events.append(
                {
                    "op": "msd_set_params",
                    "image": img_name,
                    "cdrom": self.msd_cdrom,
                    "rw": self.msd_rw,
                }
            )
            return self._json_resp({"ok": True, "result": {}})

        if path == "/api/msd/set_connected" and request.method == "POST":
            self.msd_connected = params.get("connected") == "true"
            self.events.append({"op": "msd_set_connected", "connected": self.msd_connected})
            return self._json_resp({"ok": True, "result": {}})

        if path == "/api/atx" and request.method == "GET":
            if self.atx_raw_result is not None:
                return self._json_resp({"ok": True, "result": self.atx_raw_result})
            return self._json_resp({"ok": True, "result": {"enabled": self.power_mode == "atx"}})

        if path == "/api/atx/click" and request.method == "POST":
            if self.power_mode != "atx":
                return self._err("UnavailableError", "ATX disabled", status_code=503)
            self.events.append({"op": "atx_click", "button": params.get("button")})
            return self._json_resp({"ok": True, "result": {}})

        if path == "/api/gpio" and request.method == "GET":
            outputs = (
                {"short_button": {}, "long_button": {}, "reset_button": {}}
                if self.power_mode == "gpio"
                else {}
            )
            return self._json_resp({"ok": True, "result": {"state": {"outputs": outputs}}})

        if path == "/api/gpio/pulse" and request.method == "POST":
            ch = params.get("channel")
            if self.power_mode != "gpio" or ch not in {
                "short_button",
                "long_button",
                "reset_button",
            }:
                return self._err("ValidatorError", f"Unknown channel {ch}", status_code=400)
            self.events.append({"op": "gpio_pulse", "channel": ch})
            return self._json_resp({"ok": True, "result": {}})

        return self._err("NotFoundError", f"Unhandled path {path}", status_code=404)
