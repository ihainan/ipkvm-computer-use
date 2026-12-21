"""Anthropic Claude computer_toolset_20260801 executor (SDK 2.3.0 compliant)."""

from __future__ import annotations

import base64
import json
from collections.abc import Iterable
from typing import Any

from .actions import ActionEngine, ImageResult
from .errors import IpkvmError

COMPUTER_TOOLSET_NAME = "computer"
SKIPPED_MESSAGE = "Not executed: an earlier computer action in this turn failed."

COMPUTER_MEMBERS: frozenset[str] = frozenset(
    {
        "screenshot",
        "zoom",
        "cursor_position",
        "mouse_move",
        "left_click",
        "right_click",
        "middle_click",
        "double_click",
        "triple_click",
        "left_click_drag",
        "left_mouse_down",
        "left_mouse_up",
        "scroll",
        "type",
        "key",
        "hold_key",
        "wait",
    }
)

CUSTOM_KVM_TOOLS: frozenset[str] = frozenset(
    {
        "kvm_status",
        "kvm_ocr",
        "kvm_wait_stable",
        "kvm_release_all",
        "kvm_calibrate",
        "kvm_msd_status",
        "kvm_msd_mount",
        "kvm_msd_eject",
        "kvm_power_status",
        "kvm_power",
    }
)


def _reject_extra_keys(inp: dict[str, Any], allowed: set[str], name: str) -> None:
    extra = sorted(set(inp.keys()) - allowed)
    if extra:
        raise IpkvmError(
            f"Tool {name!r} received unsupported parameter(s): {extra}",
            code="invalid_parameters",
        )


def _require_key(inp: dict[str, Any], key: str, name: str) -> Any:
    if key not in inp or inp[key] is None:
        raise IpkvmError(
            f"Tool {name!r} missing required parameter {key!r}",
            code="missing_parameter",
        )
    return inp[key]


def _image_block(res: ImageResult) -> list[dict[str, Any]]:
    return [
        {
            "type": "image",
            "source": {
                "type": "base64",
                "media_type": res.media_type,
                "data": base64.b64encode(res.data).decode("ascii"),
            },
        }
    ]


class ClaudeToolsetExecutor:
    """Executes Claude API computer_toolset_20260801 and custom kvm_* tool_use blocks."""

    def __init__(
        self,
        engine: ActionEngine,
        *,
        disabled_members: Iterable[str] = (),
        grid_screenshots: bool = False,
    ) -> None:
        self.engine = engine
        self.disabled_members = frozenset(disabled_members)
        self.grid_screenshots = grid_screenshots

    def toolset_param(self) -> dict[str, Any]:
        """Return the tool declaration block for Claude Messages API."""
        decl: dict[str, Any] = {"type": "computer_toolset_20260801"}
        if self.disabled_members:
            decl["configs"] = {m: {"enabled": False} for m in sorted(self.disabled_members)}
        return decl

    def _error_result(self, tool_use_id: str, message: str, *, is_computer: bool) -> dict[str, Any]:
        text = (message or "").strip() or "Action failed."
        block: dict[str, Any] = {
            "type": "tool_result",
            "tool_use_id": tool_use_id,
            "is_error": True,
            "content": text,
        }
        if is_computer:
            block["toolset_name"] = COMPUTER_TOOLSET_NAME
        return block

    def _ok_result(
        self, tool_use_id: str, content: str | list[dict[str, Any]], *, is_computer: bool
    ) -> dict[str, Any]:
        block: dict[str, Any] = {
            "type": "tool_result",
            "tool_use_id": tool_use_id,
            "content": content,
        }
        if is_computer:
            block["toolset_name"] = COMPUTER_TOOLSET_NAME
        return block

    def _safe_cleanup(self) -> str:
        """Clean up session-owned held inputs without ever raising out of execute_turn."""
        try:
            res = self.engine.cleanup_held_inputs()
            if res.get("input_dirty"):
                return " (cleanup left input_dirty=true; run kvm_release_all before further input)"
            return ""
        except Exception as exc:
            return (
                f" (cleanup error: {exc.__class__.__name__}; "
                "run kvm_release_all before further input)"
            )

    def _run_computer_member(self, name: str, inp: dict[str, Any]) -> str | list[dict[str, Any]]:
        if name in self.disabled_members:
            raise IpkvmError(f"Computer tool member {name!r} is disabled", code="member_disabled")

        if name == "screenshot":
            _reject_extra_keys(inp, set(), name)
            return _image_block(self.engine.screenshot(grid=self.grid_screenshots))

        if name == "zoom":
            _reject_extra_keys(inp, {"region"}, name)
            region = _require_key(inp, "region", name)
            return _image_block(self.engine.zoom(region, grid=self.grid_screenshots))

        if name == "cursor_position":
            _reject_extra_keys(inp, set(), name)
            x, y = self.engine.cursor_position()
            return f"X={x},Y={y}"

        if name == "mouse_move":
            _reject_extra_keys(inp, {"coordinate"}, name)
            coord = _require_key(inp, "coordinate", name)
            self.engine.mouse_move(coord)
            return "Moved pointer."

        if name in {"left_click", "right_click", "middle_click", "double_click", "triple_click"}:
            _reject_extra_keys(inp, {"coordinate", "text"}, name)
            fn = getattr(self.engine, name)
            fn(coordinate=inp.get("coordinate"), modifiers=inp.get("text"))
            return "Clicked."

        if name == "left_click_drag":
            _reject_extra_keys(inp, {"start_coordinate", "coordinate", "text"}, name)
            start = _require_key(inp, "start_coordinate", name)
            end = _require_key(inp, "coordinate", name)
            self.engine.left_click_drag(start, end, modifiers=inp.get("text"))
            return "Dragged."

        if name == "left_mouse_down":
            _reject_extra_keys(inp, set(), name)
            self.engine.left_mouse_down()
            return "Pressed left mouse button."

        if name == "left_mouse_up":
            _reject_extra_keys(inp, set(), name)
            self.engine.left_mouse_up()
            return "Released left mouse button."

        if name == "scroll":
            _reject_extra_keys(
                inp, {"scroll_direction", "scroll_amount", "coordinate", "text"}, name
            )
            direction = _require_key(inp, "scroll_direction", name)
            amount = _require_key(inp, "scroll_amount", name)
            self.engine.scroll(
                direction,
                amount,
                coordinate=inp.get("coordinate"),
                modifiers=inp.get("text"),
            )
            return "Scrolled."

        if name == "type":
            _reject_extra_keys(inp, {"text"}, name)
            text = _require_key(inp, "text", name)
            self.engine.type_text(text)
            return "Typed text."

        if name == "key":
            _reject_extra_keys(inp, {"text", "repeat"}, name)
            text = _require_key(inp, "text", name)
            raw_repeat = inp.get("repeat")
            repeat = 1 if raw_repeat is None else raw_repeat
            self.engine.key(text, repeat=repeat)
            return "Pressed key."

        if name == "hold_key":
            _reject_extra_keys(inp, {"text", "duration"}, name)
            text = _require_key(inp, "text", name)
            duration = _require_key(inp, "duration", name)
            self.engine.hold_key(text, duration)
            return "Held key."

        if name == "wait":
            _reject_extra_keys(inp, {"duration"}, name)
            duration = _require_key(inp, "duration", name)
            self.engine.wait(duration)
            return f"Waited {duration}s."

        raise IpkvmError(f"Unknown computer tool member: {name!r}", code="unknown_tool")

    def _run_custom_tool(self, name: str, inp: dict[str, Any]) -> str:
        if name == "kvm_status":
            _reject_extra_keys(inp, set(), name)
            return json.dumps(self.engine.status(), ensure_ascii=False)
        if name == "kvm_ocr":
            _reject_extra_keys(inp, {"langs", "region"}, name)
            return json.dumps(
                self.engine.ocr(langs=inp.get("langs"), region=inp.get("region")),
                ensure_ascii=False,
            )
        if name == "kvm_wait_stable":
            _reject_extra_keys(inp, {"wait_change", "timeout_s"}, name)
            return json.dumps(
                self.engine.wait_stable(
                    wait_change=bool(inp.get("wait_change", False)),
                    timeout_s=float(inp.get("timeout_s", 30.0)),
                ),
                ensure_ascii=False,
            )
        if name == "kvm_release_all":
            _reject_extra_keys(inp, set(), name)
            return json.dumps(self.engine.release_all(), ensure_ascii=False)
        if name == "kvm_calibrate":
            _reject_extra_keys(inp, set(), name)
            return json.dumps(self.engine.calibrate(), ensure_ascii=False)
        if name == "kvm_msd_status":
            _reject_extra_keys(inp, set(), name)
            return json.dumps(self.engine.msd_status(), ensure_ascii=False)
        if name == "kvm_msd_mount":
            _reject_extra_keys(inp, {"image", "cdrom", "rw"}, name)
            image = _require_key(inp, "image", name)
            return json.dumps(
                self.engine.msd_mount(
                    str(image),
                    cdrom=bool(inp.get("cdrom", True)),
                    rw=bool(inp.get("rw", False)),
                ),
                ensure_ascii=False,
            )
        if name == "kvm_msd_eject":
            _reject_extra_keys(inp, set(), name)
            return json.dumps(self.engine.msd_eject(), ensure_ascii=False)
        if name == "kvm_power_status":
            _reject_extra_keys(inp, set(), name)
            return json.dumps(self.engine.power_status(), ensure_ascii=False)
        if name == "kvm_power":
            _reject_extra_keys(inp, {"action"}, name)
            action = _require_key(inp, "action", name)
            return json.dumps(self.engine.power_action(str(action)), ensure_ascii=False)
        raise IpkvmError(f"Unknown custom tool: {name!r}", code="unknown_tool")

    def execute_turn(self, tool_uses: list[dict[str, Any]]) -> list[dict[str, Any]]:
        """Execute all tool_use blocks in a turn, stopping computer members on first failure."""
        results: list[dict[str, Any]] = []
        computer_failed = False

        for block in tool_uses:
            if not isinstance(block, dict):
                results.append(
                    self._error_result("", "Malformed tool_use block.", is_computer=False)
                )
                continue
            tool_use_id = str(block.get("id", ""))
            name = str(block.get("name", ""))
            toolset_name = block.get("toolset_name")
            inp = block.get("input")

            is_computer = toolset_name == COMPUTER_TOOLSET_NAME

            if is_computer:
                if computer_failed:
                    results.append(
                        self._error_result(tool_use_id, SKIPPED_MESSAGE, is_computer=True)
                    )
                    continue
                if name not in COMPUTER_MEMBERS:
                    computer_failed = True
                    note = self._safe_cleanup()
                    results.append(
                        self._error_result(
                            tool_use_id,
                            f"Unknown computer toolset member: {name!r}{note}",
                            is_computer=True,
                        )
                    )
                    continue
                if not isinstance(inp, dict):
                    computer_failed = True
                    note = self._safe_cleanup()
                    results.append(
                        self._error_result(
                            tool_use_id,
                            f"Tool input must be a JSON object.{note}",
                            is_computer=True,
                        )
                    )
                    continue
                try:
                    content = self._run_computer_member(name, inp)
                    results.append(self._ok_result(tool_use_id, content, is_computer=True))
                except Exception as exc:
                    computer_failed = True
                    note = self._safe_cleanup()
                    results.append(
                        self._error_result(tool_use_id, f"{exc}{note}", is_computer=True)
                    )
                continue

            if toolset_name is not None:
                results.append(
                    self._error_result(
                        tool_use_id,
                        f"Unsupported toolset_name {toolset_name!r} for tool {name!r}.",
                        is_computer=False,
                    )
                )
                continue

            if name in COMPUTER_MEMBERS:
                results.append(
                    self._error_result(
                        tool_use_id,
                        f"Tool {name!r} requires toolset_name='computer'.",
                        is_computer=False,
                    )
                )
                continue

            if name in CUSTOM_KVM_TOOLS:
                if not isinstance(inp, dict):
                    results.append(
                        self._error_result(
                            tool_use_id, "Tool input must be a JSON object.", is_computer=False
                        )
                    )
                    continue
                try:
                    content = self._run_custom_tool(name, inp)
                    results.append(self._ok_result(tool_use_id, content, is_computer=False))
                except Exception as exc:
                    results.append(self._error_result(tool_use_id, str(exc), is_computer=False))
                continue

            results.append(
                self._error_result(tool_use_id, f"Unsupported tool: {name!r}", is_computer=False)
            )

        return results
