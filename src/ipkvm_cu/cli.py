"""Command-line interface (`ipkvm`) for humans and coding-agent skills."""

from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path
from typing import Any

from .actions import ActionEngine, save_image_private
from .backends.kvmd import KvmdBackend
from .config import load_config
from .errors import IpkvmError


def _interactive_tty_confirm(action: str, details: dict[str, Any]) -> bool:
    if not sys.stdin.isatty():
        return False
    sys.stderr.write(f"[ipkvm] Confirm dangerous hardware action {action} ({details}) [y/N]: ")
    sys.stderr.flush()
    ans = sys.stdin.readline().strip().lower()
    return ans in {"y", "yes"}


def _build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="ipkvm",
        description="Hardware-level Computer Use CLI for kvmd IP-KVM devices",
    )
    p.add_argument("--config", "-c", help="Path to 0600 target TOML config file")
    p.add_argument("--json", action="store_true", dest="as_json", help="Emit JSON output")
    p.add_argument("--expect-frame", help="Require current frame_ref to match before input actions")

    sub = p.add_subparsers(dest="cmd", required=True)

    sub.add_parser("check", help="Probe target streamer, HID, OCR, MSD, and power capabilities")

    s_shot = sub.add_parser("shot", help="Capture a screenshot within visual token limits")
    s_shot.add_argument("-o", "--output", help="Output image path (default: target state dir)")
    s_shot.add_argument(
        "--grid", action="store_true", help="Overlay full-screen pixel coordinate grid"
    )

    s_zoom = sub.add_parser("zoom", help="Crop & zoom a full-screen pixel region [x0 y0 x1 y1)")
    s_zoom.add_argument("x0", type=int)
    s_zoom.add_argument("y0", type=int)
    s_zoom.add_argument("x1", type=int)
    s_zoom.add_argument("y1", type=int)
    s_zoom.add_argument("-o", "--output", help="Output image path")
    s_zoom.add_argument("--grid", action="store_true", help="Overlay full-screen pixel labels")

    sub.add_parser(
        "cursor-position", help="Return last commanded cursor position in screenshot pixels"
    )

    s_move = sub.add_parser("move", help="Move pointer to screenshot pixel (x, y)")
    s_move.add_argument("x", type=int)
    s_move.add_argument("y", type=int)

    for cmd_name, help_text in [
        ("click", "Left click (optionally at x y)"),
        ("right-click", "Right click (optionally at x y)"),
        ("middle-click", "Middle click (optionally at x y)"),
        ("double-click", "Double left click (optionally at x y)"),
        ("triple-click", "Triple left click (optionally at x y)"),
    ]:
        sc = sub.add_parser(cmd_name, help=help_text)
        sc.add_argument("coords", nargs="*", type=int, help="Optional x y pixel coordinates")
        sc.add_argument("--mods", help="Optional modifier keys (e.g. ctrl+shift)")

    sub.add_parser("mouse-down", help="Press and hold left mouse button at current position")
    sub.add_parser("mouse-up", help="Release left mouse button")

    s_drag = sub.add_parser("drag", help="Left-click drag from (x0, y0) to (x1, y1)")
    s_drag.add_argument("x0", type=int)
    s_drag.add_argument("y0", type=int)
    s_drag.add_argument("x1", type=int)
    s_drag.add_argument("y1", type=int)
    s_drag.add_argument("--mods", help="Optional modifier keys")

    s_scroll = sub.add_parser("scroll", help="Scroll mouse wheel")
    s_scroll.add_argument("direction", choices=["up", "down", "left", "right"])
    s_scroll.add_argument("amount", type=int, help="Positive integer wheel clicks")
    s_scroll.add_argument("coords", nargs="*", type=int, help="Optional x y pixel coordinates")
    s_scroll.add_argument("--mods", help="Optional modifier keys")

    s_type = sub.add_parser("type", help="Type US ASCII text via HID")
    s_type.add_argument("text", nargs="?", help="Text to type (or use --stdin for secrets)")
    s_type.add_argument("--stdin", action="store_true", help="Read text to type from stdin")
    s_type.add_argument("--delay", type=float, default=None, help="Per-key delay in seconds")

    s_key = sub.add_parser("key", help="Press a key or '+'-joined shortcut")
    s_key.add_argument("combo", help="Key or combo (e.g. Return, ctrl+alt+Delete, F2)")
    s_key.add_argument("--repeat", type=int, default=1, help="Repeat count (1..100)")

    s_hold = sub.add_parser("hold-key", help="Hold a key/combo for N seconds")
    s_hold.add_argument("combo")
    s_hold.add_argument("duration", type=int)

    s_wait = sub.add_parser("wait", help="Sleep for N seconds")
    s_wait.add_argument("duration", type=int)

    s_ocr = sub.add_parser("ocr", help="Run native kvmd OCR on screen or region")
    s_ocr.add_argument("--langs", help="Comma-separated OCR languages (e.g. eng,chi_sim)")
    s_ocr.add_argument("--region", nargs=4, type=int, metavar=("X0", "Y0", "X1", "Y1"))

    s_ws = sub.add_parser("wait-stable", help="Wait for tile-based screen stability")
    s_ws.add_argument("--wait-change", action="store_true")
    s_ws.add_argument("--timeout", type=float, default=30.0)

    sub.add_parser("release-all", help="Release held keys/buttons and reset HID")
    sub.add_parser("calibrate", help="Run dual-cursor-safe visual pointer calibration")

    s_msd = sub.add_parser("msd", help="Inspect or control virtual media (MSD)")
    msd_sub = s_msd.add_subparsers(dest="msd_cmd", required=True)
    msd_sub.add_parser("status")
    s_msd_m = msd_sub.add_parser("mount")
    s_msd_m.add_argument("image")
    s_msd_m.add_argument("--rw", action="store_true")
    msd_sub.add_parser("eject")

    s_pwr = sub.add_parser("power", help="Inspect or trigger ATX/GPIO power actions")
    s_pwr.add_argument("action", choices=["status", "short", "long", "reset"])

    return p


def _parse_optional_coords(coords: list[int]) -> tuple[int, int] | None:
    if not coords:
        return None
    if len(coords) != 2:
        raise IpkvmError(f"Expected 0 or 2 coordinate integers, got {coords}", code="invalid_args")
    return coords[0], coords[1]


def _emit(payload: dict[str, Any], *, as_json: bool) -> None:
    if as_json:
        print(json.dumps(payload, ensure_ascii=False, indent=2))
        return
    for k, v in payload.items():
        if isinstance(v, (dict, list)):
            print(f"{k}: {json.dumps(v, ensure_ascii=False)}")
        else:
            print(f"{k}: {v}")


def run_cli(
    argv: list[str] | None = None,
    *,
    engine_factory: Any = None,
) -> int:
    parser = _build_parser()
    args = parser.parse_args(argv)

    try:
        if engine_factory is not None:
            engine = engine_factory(args.config)
        else:
            cfg = load_config(args.config)
            backend = KvmdBackend(cfg.target, read_only=cfg.safety.read_only)
            cli_session = os.environ.get("IPKVM_SESSION_ID", "cli")
            engine = ActionEngine(
                cfg,
                backend,
                confirm_callback=_interactive_tty_confirm,
                session_id=cli_session,
            )
    except IpkvmError as exc:
        sys.stderr.write(f"error[{exc.code}]: {exc}\n")
        return 2

    try:
        cmd = args.cmd
        if cmd == "check":
            _emit(engine.status(), as_json=args.as_json)
        elif cmd == "shot":
            res = engine.screenshot(grid=args.grid)
            ext = "jpg" if res.media_type == "image/jpeg" else "png"
            out_path = (
                Path(args.output) if args.output else engine.store.state_dir / f"screen.{ext}"
            )
            saved = save_image_private(out_path, res.data)
            _emit(
                {
                    "path": str(saved),
                    "size": [res.width, res.height],
                    "capture_size": [res.capture_width, res.capture_height],
                    "frame_ref": res.frame_ref,
                    "media_type": res.media_type,
                },
                as_json=args.as_json,
            )
        elif cmd == "zoom":
            res = engine.zoom([args.x0, args.y0, args.x1, args.y1], grid=args.grid)
            ext = "jpg" if res.media_type == "image/jpeg" else "png"
            out_path = Path(args.output) if args.output else engine.store.state_dir / f"zoom.{ext}"
            saved = save_image_private(out_path, res.data)
            _emit(
                {
                    "path": str(saved),
                    "size": [res.width, res.height],
                    "region": [args.x0, args.y0, args.x1, args.y1],
                    "frame_ref": res.frame_ref,
                },
                as_json=args.as_json,
            )
        elif cmd == "cursor-position":
            x, y = engine.cursor_position()
            _emit({"position": f"X={x},Y={y}", "x": x, "y": y}, as_json=args.as_json)
        elif cmd == "move":
            _emit(
                engine.mouse_move([args.x, args.y], expect_frame=args.expect_frame),
                as_json=args.as_json,
            )
        elif cmd in {"click", "right-click", "middle-click", "double-click", "triple-click"}:
            coord = _parse_optional_coords(args.coords)
            fn_map = {
                "click": engine.left_click,
                "right-click": engine.right_click,
                "middle-click": engine.middle_click,
                "double-click": engine.double_click,
                "triple-click": engine.triple_click,
            }
            _emit(
                fn_map[cmd](coord, modifiers=args.mods, expect_frame=args.expect_frame),
                as_json=args.as_json,
            )
        elif cmd == "mouse-down":
            _emit(engine.left_mouse_down(expect_frame=args.expect_frame), as_json=args.as_json)
        elif cmd == "mouse-up":
            _emit(engine.left_mouse_up(), as_json=args.as_json)
        elif cmd == "drag":
            _emit(
                engine.left_click_drag(
                    [args.x0, args.y0],
                    [args.x1, args.y1],
                    modifiers=args.mods,
                    expect_frame=args.expect_frame,
                ),
                as_json=args.as_json,
            )
        elif cmd == "scroll":
            coord = _parse_optional_coords(args.coords)
            _emit(
                engine.scroll(
                    args.direction,
                    args.amount,
                    coordinate=coord,
                    modifiers=args.mods,
                    expect_frame=args.expect_frame,
                ),
                as_json=args.as_json,
            )
        elif cmd == "type":
            text = sys.stdin.read() if args.stdin else args.text
            if text is None:
                raise IpkvmError("Provide text argument or --stdin", code="invalid_args")
            _emit(
                engine.type_text(text, delay_s=args.delay, expect_frame=args.expect_frame),
                as_json=args.as_json,
            )
        elif cmd == "key":
            _emit(
                engine.key(args.combo, repeat=args.repeat, expect_frame=args.expect_frame),
                as_json=args.as_json,
            )
        elif cmd == "hold-key":
            _emit(
                engine.hold_key(args.combo, args.duration, expect_frame=args.expect_frame),
                as_json=args.as_json,
            )
        elif cmd == "wait":
            _emit(engine.wait(args.duration), as_json=args.as_json)
        elif cmd == "ocr":
            langs = [s.strip() for s in args.langs.split(",") if s.strip()] if args.langs else None
            _emit(engine.ocr(langs=langs, region=args.region), as_json=args.as_json)
        elif cmd == "wait-stable":
            _emit(
                engine.wait_stable(wait_change=args.wait_change, timeout_s=args.timeout),
                as_json=args.as_json,
            )
        elif cmd == "release-all":
            _emit(engine.release_all(), as_json=args.as_json)
        elif cmd == "calibrate":
            _emit(engine.calibrate(), as_json=args.as_json)
        elif cmd == "msd":
            if args.msd_cmd == "status":
                _emit(engine.msd_status(), as_json=args.as_json)
            elif args.msd_cmd == "mount":
                _emit(engine.msd_mount(args.image, rw=args.rw), as_json=args.as_json)
            elif args.msd_cmd == "eject":
                _emit(engine.msd_eject(), as_json=args.as_json)
        elif cmd == "power":
            if args.action == "status":
                _emit(engine.power_status(), as_json=args.as_json)
            else:
                _emit(engine.power_action(args.action), as_json=args.as_json)
        return 0
    except IpkvmError as exc:
        sys.stderr.write(f"error[{exc.code}]: {exc}\n")
        return 1
    finally:
        engine.close()


def main() -> None:
    raise SystemExit(run_cli())
