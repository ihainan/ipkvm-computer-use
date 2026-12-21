"""Optional stdio MCP server front end sharing ActionEngine (MCP 1.x)."""

from __future__ import annotations

import argparse
import base64
import contextlib
import json
import sys
from typing import Any

try:
    from mcp.types import ImageContent
except ImportError:  # pragma: no cover
    ImageContent = Any  # type: ignore[assignment,misc]

from .actions import ActionEngine, ImageResult
from .backends.kvmd import KvmdBackend
from .config import load_config


def _require_strict_int(val: Any, name: str) -> int:
    if isinstance(val, bool) or not isinstance(val, int):
        raise ValueError(f"{name} must be an integer, not {type(val).__name__}")
    return val


def _require_strict_int_list(val: Any, length: int, name: str) -> list[int]:
    if not isinstance(val, list) or len(val) != length:
        raise ValueError(f"{name} must be a list of {length} integers")
    return [_require_strict_int(v, f"{name}[]") for v in val]


def build_mcp_server(engine: ActionEngine, *, grid_screenshots: bool = False) -> Any:
    """Create a FastMCP server bound to `engine` returning native MCP ImageContent blocks."""
    try:
        from mcp.server.fastmcp import FastMCP
    except ImportError as exc:
        raise ImportError(
            "MCP 1.x dependency not installed. Install with: uv sync --extra mcp"
        ) from exc

    mcp = FastMCP(f"ipkvm-computer-use:{engine.config.target.name}")

    def _to_mcp_image(res: ImageResult) -> ImageContent:
        return ImageContent(
            type="image",
            data=base64.b64encode(res.data).decode("ascii"),
            mimeType=res.media_type,
        )

    @mcp.tool()
    def screenshot() -> ImageContent:
        """Capture a fresh full-screen screenshot."""
        return _to_mcp_image(engine.screenshot(grid=grid_screenshots))

    @mcp.tool()
    def zoom(region: list[int]) -> ImageContent:
        """Crop and zoom a full-screen pixel region [x0, y0, x1, y1]."""
        rect = _require_strict_int_list(region, 4, "region")
        return _to_mcp_image(engine.zoom(rect, grid=grid_screenshots))

    @mcp.tool()
    def cursor_position() -> str:
        """Return last commanded pointer position in screenshot pixels."""
        x, y = engine.cursor_position()
        return f"X={x},Y={y}"

    @mcp.tool()
    def mouse_move(coordinate: list[int]) -> str:
        """Move pointer to full-screen pixel coordinate [x, y]."""
        coord = _require_strict_int_list(coordinate, 2, "coordinate")
        engine.mouse_move(coord)
        return "Moved pointer."

    @mcp.tool()
    def left_click(coordinate: list[int] | None = None, text: str | None = None) -> str:
        """Left click at optional [x, y] with optional modifier text."""
        coord = (
            _require_strict_int_list(coordinate, 2, "coordinate")
            if coordinate is not None
            else None
        )
        engine.left_click(coordinate=coord, modifiers=text)
        return "Clicked."

    @mcp.tool()
    def right_click(coordinate: list[int] | None = None, text: str | None = None) -> str:
        """Right click at optional [x, y]."""
        coord = (
            _require_strict_int_list(coordinate, 2, "coordinate")
            if coordinate is not None
            else None
        )
        engine.right_click(coordinate=coord, modifiers=text)
        return "Clicked."

    @mcp.tool()
    def middle_click(coordinate: list[int] | None = None, text: str | None = None) -> str:
        """Middle click at optional [x, y]."""
        coord = (
            _require_strict_int_list(coordinate, 2, "coordinate")
            if coordinate is not None
            else None
        )
        engine.middle_click(coordinate=coord, modifiers=text)
        return "Clicked."

    @mcp.tool()
    def double_click(coordinate: list[int] | None = None, text: str | None = None) -> str:
        """Double left click at optional [x, y]."""
        coord = (
            _require_strict_int_list(coordinate, 2, "coordinate")
            if coordinate is not None
            else None
        )
        engine.double_click(coordinate=coord, modifiers=text)
        return "Clicked."

    @mcp.tool()
    def triple_click(coordinate: list[int] | None = None, text: str | None = None) -> str:
        """Triple left click at optional [x, y]."""
        coord = (
            _require_strict_int_list(coordinate, 2, "coordinate")
            if coordinate is not None
            else None
        )
        engine.triple_click(coordinate=coord, modifiers=text)
        return "Clicked."

    @mcp.tool()
    def left_click_drag(
        start_coordinate: list[int], coordinate: list[int], text: str | None = None
    ) -> str:
        """Left-click drag from start_coordinate to coordinate."""
        start = _require_strict_int_list(start_coordinate, 2, "start_coordinate")
        end = _require_strict_int_list(coordinate, 2, "coordinate")
        engine.left_click_drag(start, end, modifiers=text)
        return "Dragged."

    @mcp.tool()
    def left_mouse_down() -> str:
        """Press left mouse button at current position."""
        engine.left_mouse_down()
        return "Pressed left mouse button."

    @mcp.tool()
    def left_mouse_up() -> str:
        """Release left mouse button."""
        engine.left_mouse_up()
        return "Released left mouse button."

    @mcp.tool()
    def scroll(
        scroll_direction: str,
        scroll_amount: int,
        coordinate: list[int] | None = None,
        text: str | None = None,
    ) -> str:
        """Scroll wheel up/down/left/right by scroll_amount clicks."""
        amt = _require_strict_int(scroll_amount, "scroll_amount")
        coord = (
            _require_strict_int_list(coordinate, 2, "coordinate")
            if coordinate is not None
            else None
        )
        engine.scroll(scroll_direction, amt, coordinate=coord, modifiers=text)
        return "Scrolled."

    @mcp.tool(name="type")
    def type_tool(text: str) -> str:
        """Type US ASCII text via USB HID."""
        engine.type_text(text)
        return "Typed text."

    @mcp.tool()
    def key(text: str, repeat: int = 1) -> str:
        """Press a key or '+'-joined combination."""
        rep = _require_strict_int(repeat, "repeat")
        engine.key(text, repeat=rep)
        return "Pressed key."

    @mcp.tool()
    def hold_key(text: str, duration: int) -> str:
        """Hold a key or combination for duration seconds."""
        dur = _require_strict_int(duration, "duration")
        engine.hold_key(text, dur)
        return "Held key."

    @mcp.tool()
    def wait(duration: int) -> str:
        """Wait for duration seconds."""
        dur = _require_strict_int(duration, "duration")
        engine.wait(dur)
        return f"Waited {dur}s."

    @mcp.tool()
    def kvm_status() -> str:
        """Probe IP-KVM capabilities and session state."""
        return json.dumps(engine.status(), ensure_ascii=False)

    @mcp.tool()
    def kvm_ocr(langs: list[str] | None = None, region: list[int] | None = None) -> str:
        """Run native OCR on screen or full-screen region."""
        rect = _require_strict_int_list(region, 4, "region") if region is not None else None
        return json.dumps(engine.ocr(langs=langs, region=rect), ensure_ascii=False)

    @mcp.tool()
    def kvm_wait_stable(wait_change: bool = False, timeout_s: float = 30.0) -> str:
        """Wait for screen to finish changing and stabilize."""
        return json.dumps(
            engine.wait_stable(wait_change=wait_change, timeout_s=timeout_s),
            ensure_ascii=False,
        )

    @mcp.tool()
    def kvm_release_all() -> str:
        """Release all held keys/buttons and reset HID."""
        return json.dumps(engine.release_all(), ensure_ascii=False)

    @mcp.tool()
    def kvm_calibrate() -> str:
        """Run dual-cursor-safe visual pointer calibration."""
        return json.dumps(engine.calibrate(), ensure_ascii=False)

    return mcp


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(prog="ipkvm-mcp", description="IP-KVM Computer Use MCP Server")
    parser.add_argument("--config", "-c", help="Path to 0600 target TOML config file")
    parser.add_argument(
        "--grid", action="store_true", help="Overlay coordinate grid on screenshots"
    )
    args = parser.parse_args(argv)

    cfg = load_config(args.config)
    backend = KvmdBackend(cfg.target, read_only=cfg.safety.read_only)
    engine = ActionEngine(cfg, backend, confirm_callback=None)
    try:
        mcp = build_mcp_server(engine, grid_screenshots=args.grid)
    except ImportError as exc:
        engine.close()
        sys.stderr.write(f"{exc}\n")
        raise SystemExit(2) from exc

    try:
        mcp.run(transport="stdio")
    finally:
        with contextlib.suppress(Exception):
            engine.cleanup_held_inputs()
        engine.close()
