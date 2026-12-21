"""Python kvmd HTTP/REST backend (PiKVM and kvmd-based One-KVM)."""

from __future__ import annotations

import contextlib
import ssl
import time
from typing import Any

import httpx

from ..config import TargetConfig
from ..coords import HID_MAX, HID_MIN
from ..errors import (
    AuthError,
    HidOfflineError,
    IpkvmError,
    ProtocolError,
    SafetyError,
    TimeoutUnknownError,
)
from ..tunnel import SshTunnel
from .base import Capabilities, SnapshotFrame

WHEEL_MIN = -127
WHEEL_MAX = 127


class KvmdBackend:
    """Strict kvmd HTTP/REST adapter with TLS-preserving SSH tunnel and read-only enforcement."""

    def __init__(
        self,
        target: TargetConfig,
        *,
        read_only: bool = False,
        transport: httpx.BaseTransport | None = None,
        caps_ttl_s: float = 5.0,
    ) -> None:
        self._target = target
        self._read_only = read_only
        self._scheme, self._real_host, self._real_port = target.parsed_host_port
        self._tunnel: SshTunnel | None = None
        self._client: httpx.Client | None = None
        self._custom_transport = transport
        self._caps_ttl_s = max(0.0, float(caps_ttl_s))
        self._cached_caps: Capabilities | None = None
        self._cached_caps_ts: float = 0.0

    def _ensure_client(self) -> httpx.Client:
        if self._client is not None:
            return self._client

        local_tunnel: SshTunnel | None = None
        connect_base_url = self._target.base_url
        try:
            if self._target.ssh_jump and self._custom_transport is None:
                local_tunnel = SshTunnel(
                    self._target.ssh_jump,
                    self._real_host,
                    self._real_port,
                    known_hosts=self._target.ssh_known_hosts,
                    host_key_alias=self._target.ssh_host_key_alias,
                    connect_timeout_s=max(1, int(self._target.timeout_s)),
                )
                local_port = local_tunnel.start()
                connect_base_url = f"{self._scheme}://127.0.0.1:{local_port}"

            verify: bool | ssl.SSLContext | str
            if self._scheme == "https":
                if self._target.ca_cert:
                    verify = self._target.ca_cert
                elif self._target.allow_insecure_tls:
                    verify = False
                else:
                    verify = True
            else:
                verify = False

            default_port = 443 if self._scheme == "https" else 80
            host_header = (
                self._real_host
                if self._real_port == default_port
                else f"{self._real_host}:{self._real_port}"
            )
            headers = {
                "X-KVMD-User": self._target.username,
                "X-KVMD-Passwd": self._target.password,
                "Host": host_header,
            }

            kwargs: dict[str, Any] = {
                "base_url": connect_base_url,
                "headers": headers,
                "timeout": httpx.Timeout(self._target.timeout_s),
                "follow_redirects": False,
                "trust_env": False,
            }
            if self._custom_transport is not None:
                kwargs["transport"] = self._custom_transport
            else:
                kwargs["verify"] = verify

            client = httpx.Client(**kwargs)
        except Exception:
            if local_tunnel is not None:
                local_tunnel.close()
            raise

        self._tunnel = local_tunnel
        self._client = client
        return self._client

    def close(self) -> None:
        client = self._client
        tunnel = self._tunnel
        self._client = None
        self._tunnel = None
        try:
            if client is not None:
                client.close()
        finally:
            if tunnel is not None:
                tunnel.close()

    def _require_writable(self, op: str) -> None:
        if self._read_only:
            raise SafetyError(f"Operation {op!r} blocked: target is configured in read_only mode")

    def _request(
        self,
        method: str,
        path: str,
        *,
        params: dict[str, Any] | None = None,
        content: bytes | str | None = None,
        timeout_s: float | None = None,
        non_idempotent: bool = False,
    ) -> httpx.Response:
        client = self._ensure_client()
        extensions: dict[str, Any] = {}
        if self._tunnel is not None and self._scheme == "https":
            extensions["sni_hostname"] = self._real_host

        req_kwargs: dict[str, Any] = {}
        if params is not None:
            req_kwargs["params"] = params
        if content is not None:
            req_kwargs["content"] = content
        if timeout_s is not None:
            req_kwargs["timeout"] = httpx.Timeout(timeout_s)
        if extensions:
            req_kwargs["extensions"] = extensions

        try:
            resp = client.request(method, path, **req_kwargs)
        except httpx.TimeoutException as exc:
            if non_idempotent:
                raise TimeoutUnknownError(
                    f"Non-idempotent request {method} {path} timed out; target state is unknown. "
                    "Do not automatically retry without verifying target status."
                ) from exc
            raise ProtocolError(f"Request {method} {path} timed out", code="timeout") from exc
        except httpx.HTTPError as exc:
            if non_idempotent:
                raise TimeoutUnknownError(
                    f"Transport error on non-idempotent request {method} {path}: "
                    f"{exc.__class__.__name__}; target state is unknown."
                ) from exc
            raise ProtocolError(
                f"Transport error on {method} {path}: {exc.__class__.__name__}",
                code="transport_error",
            ) from exc

        if resp.status_code in {401, 403}:
            raise AuthError(
                f"kvmd authentication failed ({resp.status_code}) on {path}",
                code="auth_failed",
            )
        if 300 <= resp.status_code < 400:
            raise ProtocolError(
                f"Unexpected redirect ({resp.status_code}) on {path}; "
                "redirects are disabled to protect credentials",
                code="unexpected_redirect",
            )
        return resp

    def _request_json(
        self,
        method: str,
        path: str,
        *,
        params: dict[str, Any] | None = None,
        content: bytes | str | None = None,
        timeout_s: float | None = None,
        non_idempotent: bool = False,
        allow_404: bool = False,
    ) -> dict[str, Any] | None:
        resp = self._request(
            method,
            path,
            params=params,
            content=content,
            timeout_s=timeout_s,
            non_idempotent=non_idempotent,
        )
        if allow_404 and resp.status_code == 404:
            return None
        if non_idempotent and resp.status_code in {502, 503, 504}:
            raise TimeoutUnknownError(
                f"Gateway error HTTP {resp.status_code} on non-idempotent request {method} {path}; "
                "target state is unknown."
            )
        try:
            payload = resp.json()
        except Exception as exc:
            raise ProtocolError(
                f"Expected JSON from {path} (HTTP {resp.status_code}), got non-JSON body"
            ) from exc
        if not isinstance(payload, dict) or "ok" not in payload:
            raise ProtocolError(f"Unexpected non-kvmd JSON envelope from {path}")
        if resp.status_code >= 400 or not payload.get("ok"):
            err = payload.get("result") or {}
            err_name = err.get("error", "KvmdError") if isinstance(err, dict) else "KvmdError"
            err_msg = (
                err.get("error_msg", f"HTTP {resp.status_code}")
                if isinstance(err, dict)
                else str(err)
            )
            raise ProtocolError(f"kvmd error on {path}: {err_name}: {err_msg}", code="kvmd_error")
        result = payload.get("result")
        return result if isinstance(result, dict) else {}

    def probe_capabilities(self) -> Capabilities:
        streamer = self._request_json("GET", "/api/streamer")
        hid = self._request_json("GET", "/api/hid")
        if streamer is None or hid is None:
            raise ProtocolError("Target does not expose kvmd /api/streamer and /api/hid")

        src = (streamer.get("streamer") or {}).get("source") or {}
        res = src.get("resolution") or {}
        cap_w = int(res.get("width") or 0)
        cap_h = int(res.get("height") or 0)
        cap_fps = int(src.get("captured_fps") or 0)
        streamer_online = bool(src.get("online", False)) and cap_w > 0 and cap_h > 0

        kb = hid.get("keyboard") or {}
        mouse = hid.get("mouse") or {}
        kb_online = bool(kb.get("online", False))
        mouse_online = bool(mouse.get("online", False))
        hid_online = bool(hid.get("online", kb_online or mouse_online))
        mouse_abs = bool(mouse.get("absolute", False))
        mouse_out = str((mouse.get("outputs") or {}).get("active") or "")
        leds = {
            "caps": bool((kb.get("leds") or {}).get("caps", False)),
            "num": bool((kb.get("leds") or {}).get("num", False)),
            "scroll": bool((kb.get("leds") or {}).get("scroll", False)),
        }

        ocr_enabled = False
        ocr_langs: list[str] = []
        try:
            ocr_res = self._request_json("GET", "/api/streamer/ocr", allow_404=True)
            if ocr_res and isinstance(ocr_res.get("ocr"), dict):
                ocr_info = ocr_res["ocr"]
                ocr_enabled = bool(ocr_info.get("enabled", False))
                ocr_langs = list(ocr_info.get("langs", {}).get("available", []))
        except ProtocolError:
            ocr_enabled = False

        msd_enabled = False
        msd_online = False
        msd_busy = False
        msd_connected = False
        msd_image: str | None = None
        msd_images: dict[str, Any] = {}
        try:
            msd_res = self._request_json("GET", "/api/msd", allow_404=True)
            if msd_res:
                msd_enabled = bool(msd_res.get("enabled", False))
                msd_online = bool(msd_res.get("online", False))
                msd_busy = bool(msd_res.get("busy", False))
                drive = msd_res.get("drive") or {}
                msd_connected = bool(drive.get("connected", False))
                img_val = drive.get("image")
                msd_image = img_val.get("name") if isinstance(img_val, dict) else img_val
                storage = msd_res.get("storage") or {}
                if isinstance(storage.get("images"), dict):
                    msd_images = storage["images"]
        except ProtocolError:
            pass

        # Strict ATX vs GPIO resolution: only fall back to GPIO when ATX is explicitly 404 or
        # explicitly enabled=false. Probe errors/timeouts leave power_backend="unknown".
        power_backend = "none"
        power_channels: dict[str, str] = {}
        atx_explicitly_absent = False
        try:
            atx_res = self._request_json("GET", "/api/atx", allow_404=True)
            if atx_res is None:
                atx_explicitly_absent = True
            elif "enabled" not in atx_res or not isinstance(atx_res["enabled"], bool):
                power_backend = "unknown"
            elif atx_res["enabled"]:
                power_backend = "atx"
            else:
                atx_explicitly_absent = True
        except ProtocolError:
            power_backend = "unknown"

        if atx_explicitly_absent:
            try:
                gpio_res = self._request_json("GET", "/api/gpio", allow_404=True)
                if gpio_res:
                    outputs = (gpio_res.get("state") or {}).get("outputs") or {}
                    if not outputs and isinstance(gpio_res.get("scheme"), dict):
                        outputs = gpio_res["scheme"].get("outputs") or {}
                    for action_name, channel_name in self._target.gpio_power_channels.items():
                        if channel_name in outputs:
                            power_channels[action_name] = channel_name
                    if power_channels:
                        power_backend = "gpio"
            except ProtocolError:
                power_backend = "unknown"

        caps = Capabilities(
            backend_kind="kvmd",
            protocol_ok=True,
            streamer_online=streamer_online,
            capture_width=cap_w,
            capture_height=cap_h,
            captured_fps=cap_fps,
            hid_online=hid_online,
            keyboard_online=kb_online,
            mouse_online=mouse_online,
            mouse_absolute=mouse_abs,
            mouse_output=mouse_out,
            keyboard_leds=leds,
            ocr_enabled=ocr_enabled,
            ocr_langs=ocr_langs,
            msd_enabled=msd_enabled,
            msd_online=msd_online,
            msd_busy=msd_busy,
            msd_connected=msd_connected,
            msd_image=msd_image,
            msd_images=msd_images,
            power_backend=power_backend,
            power_channels=power_channels,
        )
        self._cached_caps = caps
        self._cached_caps_ts = time.monotonic()
        return caps

    def _get_fresh_caps(self) -> Capabilities:
        if (
            self._cached_caps is not None
            and self._caps_ttl_s > 0
            and (time.monotonic() - self._cached_caps_ts) < self._caps_ttl_s
        ):
            return self._cached_caps
        return self.probe_capabilities()

    def _poll_hid_endpoint_online(
        self,
        *,
        need_keyboard: bool = False,
        need_mouse: bool = False,
        attempts: int = 8,
        interval_s: float = 0.05,
        after_non_idempotent: bool = False,
    ) -> Capabilities:
        """Poll /api/hid briefly to avoid racing kvmd's async HID worker thread."""
        caps: Capabilities | None = None
        for idx in range(attempts):
            try:
                caps = self.probe_capabilities()
            except TimeoutUnknownError:
                raise
            except ProtocolError as exc:
                if after_non_idempotent and exc.code == "timeout":
                    raise TimeoutUnknownError(
                        "Post-action HID readiness probe timed out; target state is unknown."
                    ) from exc
                raise
            if not caps.hid_online:
                break
            kb_ok = (not need_keyboard) or caps.keyboard_online
            mouse_ok = (not need_mouse) or caps.mouse_online
            if kb_ok and mouse_ok:
                return caps
            if idx + 1 < attempts:
                time.sleep(interval_s)
        assert caps is not None
        return caps

    def _wake_keyboard_if_lazy(self) -> None:
        """Wake post-reboot lazy-online kvmd keyboard with a harmless ShiftLeft tap."""
        self._request_json(
            "POST",
            "/api/hid/events/send_key",
            params={"key": "ShiftLeft", "state": "true"},
        )
        try:
            self._request_json(
                "POST",
                "/api/hid/events/send_key",
                params={"key": "ShiftLeft", "state": "false"},
            )
        except Exception:
            # Best-effort release attempt before propagating
            with contextlib.suppress(Exception):
                self._request_json(
                    "POST",
                    "/api/hid/events/send_key",
                    params={"key": "ShiftLeft", "state": "false"},
                )
            raise
        caps = self._poll_hid_endpoint_online(need_keyboard=True)
        if not caps.hid_online or not caps.keyboard_online:
            raise HidOfflineError("Target USB keyboard is offline.")

    def _require_hid_ready(
        self,
        *,
        need_keyboard: bool = False,
        need_mouse: bool = False,
        need_abs_mouse: bool = False,
    ) -> bool:
        """Validate HID readiness.

        For post-reboot lazy-online kvmd keyboards (hid.online=True, keyboard.online=False),
        wakes and verifies the keyboard BEFORE returning so real keys/text are never dropped.
        Returns True when a mouse caller must post-verify after its own move/button report.
        """
        caps = self._get_fresh_caps()
        if (
            not caps.hid_online
            or (need_keyboard and not caps.keyboard_online)
            or ((need_mouse or need_abs_mouse) and not caps.mouse_online)
            or (need_abs_mouse and not caps.mouse_absolute)
        ):
            caps = self.probe_capabilities()

        if not caps.hid_online:
            raise HidOfflineError(
                "Target USB HID is offline: the target may be powered off, asleep, or disconnected."
            )
        if need_abs_mouse and not caps.mouse_absolute:
            raise HidOfflineError(
                f"Target mouse is not in absolute mode (active output={caps.mouse_output!r}); "
                "absolute coordinate input is refused."
            )
        if need_keyboard and not caps.keyboard_online:
            self._wake_keyboard_if_lazy()
        return bool((need_mouse or need_abs_mouse) and not caps.mouse_online)

    def _confirm_hid_woke(
        self,
        *,
        need_keyboard: bool = False,
        need_mouse: bool = False,
        after_non_idempotent: bool = False,
    ) -> None:
        caps = self._poll_hid_endpoint_online(
            need_keyboard=need_keyboard,
            need_mouse=need_mouse,
            after_non_idempotent=after_non_idempotent,
        )
        if not caps.hid_online:
            raise HidOfflineError(
                "Target USB HID is offline: the target may be powered off, asleep, or disconnected."
            )
        if need_keyboard and not caps.keyboard_online:
            raise HidOfflineError("Target USB keyboard is offline.")
        if need_mouse and not caps.mouse_online:
            raise HidOfflineError("Target USB mouse is offline.")

    def snapshot(self) -> SnapshotFrame:
        resp = self._request("GET", "/api/streamer/snapshot")
        ctype = resp.headers.get("content-type", "").split(";")[0].strip().lower()
        if resp.status_code != 200 or not ctype.startswith("image/"):
            raise ProtocolError(
                f"Unexpected snapshot response: HTTP {resp.status_code}, content-type={ctype!r}"
            )
        if not resp.content:
            raise ProtocolError("Received empty snapshot image from kvmd")
        server_ts = (
            resp.headers.get("x-timestamp")
            or resp.headers.get("etag")
            or resp.headers.get("last-modified")
        )
        return SnapshotFrame(
            data=resp.content,
            captured_ts=time.time(),
            content_type=ctype,
            server_ts=server_ts,
        )

    def ocr(
        self,
        *,
        langs: list[str] | None = None,
        box: tuple[int, int, int, int] | None = None,
    ) -> str:
        caps = self.probe_capabilities()
        if not caps.ocr_enabled:
            raise ProtocolError("OCR is not enabled on this kvmd device", code="ocr_unavailable")
        if langs:
            missing = [lang for lang in langs if lang not in caps.ocr_langs]
            if missing:
                raise ProtocolError(
                    f"Requested OCR languages unavailable on device: {missing} "
                    f"(available: {caps.ocr_langs})",
                    code="ocr_lang_missing",
                )
        params: dict[str, Any] = {"ocr": "true"}
        if langs:
            params["ocr_langs"] = ",".join(langs)
        if box is not None:
            left, top, right, bottom = box
            params.update(
                {
                    "ocr_left": left,
                    "ocr_top": top,
                    "ocr_right": right,
                    "ocr_bottom": bottom,
                }
            )
        resp = self._request(
            "GET",
            "/api/streamer/snapshot",
            params=params,
            timeout_s=self._target.ocr_timeout_s,
        )
        ctype = resp.headers.get("content-type", "").split(";")[0].strip().lower()
        if resp.status_code != 200 or ctype != "text/plain":
            raise ProtocolError(
                f"Unexpected OCR response: HTTP {resp.status_code}, content-type={ctype!r}",
                code="ocr_error",
            )
        return resp.text

    def move_abs(self, hid_x: int, hid_y: int) -> None:
        self._require_writable("move_abs")
        verify_mouse = self._require_hid_ready(need_abs_mouse=True)
        if not (HID_MIN <= hid_x <= HID_MAX and HID_MIN <= hid_y <= HID_MAX):
            raise IpkvmError(
                f"HID coordinate ({hid_x}, {hid_y}) outside [{HID_MIN}, {HID_MAX}]",
                code="hid_out_of_range",
            )
        self._request_json(
            "POST",
            "/api/hid/events/send_mouse_move",
            params={"to_x": hid_x, "to_y": hid_y},
        )
        if verify_mouse:
            self._confirm_hid_woke(need_mouse=True)

    def mouse_button(self, button: str, *, state: bool | None = None) -> None:
        self._require_writable("mouse_button")
        verify_mouse = self._require_hid_ready(need_mouse=True)
        if button not in {"left", "right", "middle", "up", "down"}:
            raise IpkvmError(f"Unsupported mouse button: {button!r}", code="invalid_button")
        params: dict[str, Any] = {"button": button}
        if state is not None:
            params["state"] = "true" if state else "false"
        self._request_json(
            "POST",
            "/api/hid/events/send_mouse_button",
            params=params,
            non_idempotent=True,
        )
        if verify_mouse:
            self._confirm_hid_woke(need_mouse=True, after_non_idempotent=True)

    def mouse_wheel(self, delta_x: int, delta_y: int) -> None:
        self._require_writable("mouse_wheel")
        verify_mouse = self._require_hid_ready(need_mouse=True)
        rem_x = int(delta_x)
        rem_y = int(delta_y)
        if rem_x == 0 and rem_y == 0:
            return
        sent_chunks = 0
        while rem_x != 0 or rem_y != 0:
            step_x = max(WHEEL_MIN, min(WHEEL_MAX, rem_x))
            step_y = max(WHEEL_MIN, min(WHEEL_MAX, rem_y))
            try:
                self._request_json(
                    "POST",
                    "/api/hid/events/send_mouse_wheel",
                    params={"delta_x": step_x, "delta_y": step_y},
                    non_idempotent=True,
                )
            except TimeoutUnknownError as exc:
                raise TimeoutUnknownError(
                    f"Mouse wheel chunk {sent_chunks + 1} timed out after {sent_chunks} "
                    "completed chunk(s); target scroll position is unknown."
                ) from exc
            sent_chunks += 1
            rem_x -= step_x
            rem_y -= step_y
        if verify_mouse:
            self._confirm_hid_woke(need_mouse=True, after_non_idempotent=True)

    def send_key(self, web_key: str, *, state: bool | None = None, finish: bool = False) -> None:
        self._require_writable("send_key")
        self._require_hid_ready(need_keyboard=True)
        params: dict[str, Any] = {"key": web_key}
        if state is not None:
            params["state"] = "true" if state else "false"
            if finish:
                params["finish"] = "true"
        self._request_json(
            "POST",
            "/api/hid/events/send_key",
            params=params,
            non_idempotent=True,
        )

    def send_shortcut(self, web_keys: list[str]) -> None:
        self._require_writable("send_shortcut")
        self._require_hid_ready(need_keyboard=True)
        if not web_keys:
            return
        self._request_json(
            "POST",
            "/api/hid/events/send_shortcut",
            params={"keys": ",".join(web_keys)},
            non_idempotent=True,
        )

    def print_text(self, text: str, *, keymap: str = "en-us", delay: float = 0.02) -> None:
        self._require_writable("print_text")
        self._require_hid_ready(need_keyboard=True)
        if not text:
            return
        timeout = max(self._target.timeout_s, len(text) * (max(delay, 0.02) * 4.0 + 0.04) + 10.0)
        self._request_json(
            "POST",
            "/api/hid/print",
            params={"keymap": keymap, "delay": str(delay), "limit": "0"},
            content=text.encode("utf-8"),
            timeout_s=timeout,
            non_idempotent=True,
        )

    def reset_hid(self) -> None:
        self._require_writable("reset_hid")
        self._request_json("POST", "/api/hid/reset")

    def msd_status(self) -> dict[str, Any]:
        res = self._request_json("GET", "/api/msd")
        return res or {}

    def msd_mount(self, image: str, *, cdrom: bool = True, rw: bool = False) -> dict[str, Any]:
        self._require_writable("msd_mount")
        status = self.msd_status()
        if not status.get("enabled") or not status.get("online"):
            raise ProtocolError("MSD is not enabled or online on this device", code="msd_offline")
        if status.get("busy"):
            raise ProtocolError("MSD is currently busy", code="msd_busy")
        drive = status.get("drive") or {}
        if drive.get("connected"):
            raise ProtocolError(
                "An MSD image is already connected; explicitly eject it first before mounting",
                code="msd_already_connected",
            )
        images = (status.get("storage") or {}).get("images") or {}
        if image not in images:
            raise ProtocolError(
                f"MSD image {image!r} not found on device (available: {sorted(images.keys())})",
                code="msd_image_not_found",
            )
        self._request_json(
            "POST",
            "/api/msd/set_params",
            params={
                "image": image,
                "cdrom": "true" if cdrom else "false",
                "rw": "true" if rw else "false",
            },
            non_idempotent=True,
        )
        self._request_json(
            "POST",
            "/api/msd/set_connected",
            params={"connected": "true"},
            non_idempotent=True,
        )
        return self.msd_status()

    def msd_eject(self) -> dict[str, Any]:
        self._require_writable("msd_eject")
        status = self.msd_status()
        if not status.get("enabled") or not status.get("online"):
            raise ProtocolError("MSD is not enabled or online on this device", code="msd_offline")
        if status.get("busy"):
            raise ProtocolError("MSD is currently busy", code="msd_busy")
        self._request_json(
            "POST",
            "/api/msd/set_connected",
            params={"connected": "false"},
            non_idempotent=True,
        )
        return self.msd_status()

    def power_status(self) -> dict[str, Any]:
        caps = self.probe_capabilities()
        if caps.power_backend == "atx":
            return {"backend": "atx", "state": self._request_json("GET", "/api/atx") or {}}
        if caps.power_backend == "gpio":
            return {
                "backend": "gpio",
                "channels": dict(caps.power_channels),
                "state": self._request_json("GET", "/api/gpio") or {},
            }
        return {"backend": caps.power_backend, "state": {}}

    def power_action(self, action: str) -> dict[str, Any]:
        self._require_writable(f"power:{action}")
        if action not in {"short", "long", "reset"}:
            raise IpkvmError(f"Unsupported power action: {action!r}", code="invalid_power_action")
        caps = self.probe_capabilities()
        if caps.power_backend == "unknown":
            raise ProtocolError(
                "Power capability probe was inconclusive (e.g. ATX probe timed out); "
                "refusing to guess power backend.",
                code="power_probe_unknown",
            )
        if caps.power_backend == "atx":
            atx_map = {"short": "power", "long": "power_long", "reset": "reset"}
            self._request_json(
                "POST",
                "/api/atx/click",
                params={"button": atx_map[action], "wait": "true"},
                non_idempotent=True,
            )
            return {"backend": "atx", "action": action, "status": "sent"}
        if caps.power_backend == "gpio":
            channel = caps.power_channels.get(action)
            if not channel:
                raise ProtocolError(
                    f"GPIO power channel for {action!r} is not available on device",
                    code="power_channel_missing",
                )
            self._request_json(
                "POST",
                "/api/gpio/pulse",
                params={"channel": channel, "delay": "0", "wait": "true"},
                non_idempotent=True,
            )
            return {"backend": "gpio", "channel": channel, "action": action, "status": "sent"}
        raise ProtocolError(
            "No ATX or GPIO power control available on this device", code="no_power"
        )
