"""Regression tests covering all P0 and P1 review findings."""

from __future__ import annotations

import asyncio
import base64
import io
from pathlib import Path

import httpx
import pytest
from PIL import Image, ImageDraw

from ipkvm_cu.actions import ActionEngine
from ipkvm_cu.backends.base import SnapshotFrame
from ipkvm_cu.backends.kvmd import KvmdBackend
from ipkvm_cu.claude_executor import SKIPPED_MESSAGE, ClaudeToolsetExecutor
from ipkvm_cu.config import AppConfig, SafetyConfig, TargetConfig, TimingConfig
from ipkvm_cu.errors import (
    DirtyInputError,
    HidOfflineError,
    ProtocolError,
    StaleFrameError,
    TimeoutUnknownError,
)
from ipkvm_cu.mcp_server import build_mcp_server
from ipkvm_cu.vision import max_tile_diff
from tests.fakes import FakeKvmdTransport


def _engine(
    tmp_path: Path,
    fake: FakeKvmdTransport,
    *,
    session_id: str | None = None,
    allow_power: bool = False,
    confirm_callback=None,
    caps_ttl_s: float = 0.0,
    sleep_fn=None,
    monotonic_fn=None,
) -> ActionEngine:
    cfg = AppConfig(
        target=TargetConfig(
            name="reg-target",
            base_url="https://kvm.local",
            username="admin",
            password="secret",
            allow_insecure_tls=True,
        ),
        safety=SafetyConfig(allow_power=allow_power),
        timing=TimingConfig(settle_ms=0, double_click_delay_ms=10, drag_step_delay_ms=0),
        state_root=tmp_path,
    )
    backend = KvmdBackend(cfg.target, transport=fake, caps_ttl_s=caps_ttl_s)
    kwargs = {
        "confirm_callback": confirm_callback,
        "sleep_fn": sleep_fn or (lambda _: None),
        "session_id": session_id,
    }
    if monotonic_fn is not None:
        kwargs["monotonic_fn"] = monotonic_fn
    return ActionEngine(cfg, backend, **kwargs)


def test_p0_01_press_timeout_after_apply_marks_dirty_and_cleans_up(tmp_path: Path) -> None:
    fake = FakeKvmdTransport()
    engine = _engine(tmp_path, fake, session_id="sess-a")
    ex = ClaudeToolsetExecutor(engine)
    try:
        engine.screenshot()
        fake.timeout_after_apply_once.add("/api/hid/events/send_mouse_button")
        res = ex.execute_turn(
            [
                {"id": "1", "toolset_name": "computer", "name": "left_mouse_down", "input": {}},
                {"id": "2", "toolset_name": "computer", "name": "left_mouse_up", "input": {}},
            ]
        )
        assert res[0]["is_error"] is True
        assert res[1]["is_error"] is True and res[1]["content"] == SKIPPED_MESSAGE
        # Because WAL recorded left button before press, cleanup released it on the device
        assert "left" not in fake.held_buttons
        # And input_dirty stays True until explicit release-all because press outcome was uncertain
        assert engine.store.load_state().input_dirty is True
        with pytest.raises(DirtyInputError):
            engine.mouse_move([100, 100])
        engine.release_all()
        engine.mouse_move([100, 100])
    finally:
        engine.close()


def test_p0_01_direct_mouse_up_failure_sets_dirty(tmp_path: Path) -> None:
    fake = FakeKvmdTransport()
    engine = _engine(tmp_path, fake)
    try:
        engine.screenshot()
        engine.left_mouse_down()
        fake.fail_next_button_release = True
        with pytest.raises(ProtocolError):
            engine.left_mouse_up()
        assert engine.store.load_state().input_dirty is True
        with pytest.raises(DirtyInputError):
            engine.mouse_move([50, 50])
    finally:
        engine.close()


def test_p1_03_partial_modifier_press_failure_rolls_back_first_key(tmp_path: Path) -> None:
    fake = FakeKvmdTransport()
    engine = _engine(tmp_path, fake)
    try:
        engine.screenshot()
        fake.fail_on_key_press = "ShiftLeft"
        with pytest.raises(ProtocolError):
            engine.left_click([100, 100], modifiers="ctrl+shift")
        assert "ControlLeft" not in fake.held_keys
        assert engine.store.load_state().input_dirty is True
    finally:
        engine.close()


def test_p1_04_cleanup_oserror_does_not_break_claude_turn_contract(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake = FakeKvmdTransport()
    engine = _engine(tmp_path, fake)
    ex = ClaudeToolsetExecutor(engine)
    try:
        engine.screenshot()
        monkeypatch.setattr(
            engine, "cleanup_held_inputs", lambda: (_ for _ in ()).throw(OSError("disk full"))
        )
        res = ex.execute_turn(
            [
                {
                    "id": "c1",
                    "toolset_name": "computer",
                    "name": "mouse_move",
                    "input": {"coordinate": [9999, 0]},
                },
                {"id": "c2", "toolset_name": "computer", "name": "left_click", "input": {}},
            ]
        )
        assert len(res) == 2
        assert res[0]["tool_use_id"] == "c1" and res[0]["is_error"] is True
        assert "cleanup error" in res[0]["content"]
        assert res[1]["tool_use_id"] == "c2" and res[1]["content"] == SKIPPED_MESSAGE
    finally:
        engine.close()


def test_p1_05_cross_session_cleanup_does_not_release_other_session_button(tmp_path: Path) -> None:
    fake = FakeKvmdTransport()
    eng_a = _engine(tmp_path, fake, session_id="sess-A")
    eng_b = _engine(tmp_path, fake, session_id="sess-B")
    ex_b = ClaudeToolsetExecutor(eng_b)
    try:
        eng_a.screenshot()
        eng_a.left_mouse_down()
        assert "left" in fake.held_buttons

        # Session B fails a tool call and triggers cleanup -> must NOT release session A's button
        res_b = ex_b.execute_turn(
            [
                {
                    "id": "b1",
                    "toolset_name": "computer",
                    "name": "mouse_move",
                    "input": {"coordinate": [9999, 0]},
                }
            ]
        )
        assert res_b[0]["is_error"] is True
        assert "left" in fake.held_buttons
        assert eng_a.store.load_state().held_button_names("sess-A") == ["left"]

        eng_a.left_mouse_up()
        assert "left" not in fake.held_buttons
    finally:
        eng_a.close()
        eng_b.close()


def test_p1_06_zoom_invalidates_basis_on_resolution_change(tmp_path: Path) -> None:
    fake = FakeKvmdTransport(capture_size=(640, 360))
    engine = _engine(tmp_path, fake)
    try:
        shot = engine.screenshot()
        fake.capture_size = (1280, 720)
        with pytest.raises(StaleFrameError):
            engine.zoom([0, 0, 100, 100])
        # Old frame_ref must now be rejected
        with pytest.raises(StaleFrameError):
            engine.left_click([50, 50], expect_frame=shot.frame_ref)
    finally:
        engine.close()


@pytest.mark.parametrize(
    ("w", "h"),
    [(1920, 1080), (1280, 720), (1366, 768), (1024, 768), (800, 600), (1440, 900)],
)
def test_p1_07_and_p1_08_fullscreen_calibration_allows_all_corners_and_updates_cursor(
    tmp_path: Path, w: int, h: int
) -> None:
    fake = FakeKvmdTransport(capture_size=(w, h), draw_cursor=True)
    engine = _engine(tmp_path / f"{w}x{h}", fake)
    try:
        old_shot = engine.screenshot()
        engine.mouse_move([9, 9])
        cal = engine.calibrate()
        assert cal["residual_px"] <= 3.0
        # Old frame_ref invalidated after calibration
        with pytest.raises(StaleFrameError):
            engine.left_click([10, 10], expect_frame=old_shot.frame_ref)
        # Cursor position reflects post-calibration validation probe, not stale (9, 9)
        cx, cy = engine.cursor_position()
        assert (cx, cy) != (9, 9)
        # Take fresh shot and click all four corners without false border rejection
        fresh = engine.screenshot()
        for corner in ([0, 0], [w - 1, 0], [0, h - 1], [w - 1, h - 1]):
            engine.left_click(corner, expect_frame=fresh.frame_ref)
    finally:
        engine.close()


def test_p1_09_wait_stable_rejects_duplicate_cached_frames_and_respects_deadline(
    tmp_path: Path,
) -> None:
    fake = FakeKvmdTransport(capture_size=(320, 180))
    clock = [0.0]

    def fake_sleep(dt: float) -> None:
        clock[0] += dt

    engine = _engine(tmp_path, fake, sleep_fn=fake_sleep, monotonic_fn=lambda: clock[0])
    try:
        fixed = SnapshotFrame(data=fake._render_frame(), captured_ts=1000.0)
        engine.backend.snapshot = lambda: fixed  # type: ignore[method-assign]
        res = engine.wait_stable(wait_change=False, timeout_s=1.0, poll_interval_s=0.4)
        assert res["stable"] is False
        assert res["changed"] is False
        assert res["elapsed_s"] <= 1.01
    finally:
        engine.close()


def test_p1_10_and_p1_11_hid_caps_ttl_and_atx_probe_timeout_no_gpio_fallback(
    tmp_path: Path,
) -> None:
    fake = FakeKvmdTransport(power_mode="gpio")
    engine = _engine(
        tmp_path, fake, allow_power=True, confirm_callback=lambda *_: True, caps_ttl_s=0.0
    )
    try:
        # Dynamic switch from absolute to relative mouse is detected
        engine.screenshot()
        engine.mouse_move([100, 100])
        fake.mouse_absolute = False
        with pytest.raises(HidOfflineError):
            engine.mouse_move([120, 120])

        # Keyboard-only offline blocks key without breaking mouse_online check
        fake.mouse_absolute = True
        fake.keyboard_online = False
        with pytest.raises(HidOfflineError):
            engine.key("Return")

        # ATX probe timeout must NOT fall back to pulsing GPIO
        fake.fail_on_path["/api/atx"] = httpx.ReadTimeout("atx probe timeout")
        with pytest.raises(ProtocolError) as exc_info:
            engine.power_action("short")
        assert exc_info.value.code == "power_probe_unknown"
        assert not any(e["op"] == "gpio_pulse" for e in fake.events)

        # Wheel chunk mid-timeout raises TimeoutUnknownError with progress count
        del fake.fail_on_path["/api/atx"]
        fake.timeout_after_apply_once.add("/api/hid/events/send_mouse_wheel")
        with pytest.raises(TimeoutUnknownError):
            engine.scroll("down", 200)
    finally:
        engine.close()


def test_p2_04_overlapping_rgb_tile_diff_catches_straddling_and_isoluminant_changes() -> None:
    # 10x10 patch straddling tile boundary (27..36)
    img_a = Image.new("RGB", (128, 128), (120, 120, 120))
    img_b = img_a.copy()
    ImageDraw.Draw(img_b).rectangle([27, 27, 36, 36], fill=(255, 255, 255))
    assert max_tile_diff(img_a, img_b, tile_size=32) > 0.04

    # Isoluminant red vs green patch (same luminance ~76, large RGB diff)
    img_c = Image.new("RGB", (64, 64), (100, 100, 100))
    img_d = img_c.copy()
    ImageDraw.Draw(img_d).rectangle([10, 10, 40, 40], fill=(180, 70, 70))
    assert max_tile_diff(img_c, img_d, tile_size=32) > 0.15


def test_p1_01_and_p1_02_mcp_server_returns_real_image_content(tmp_path: Path) -> None:
    fake = FakeKvmdTransport(capture_size=(640, 360))
    engine = _engine(tmp_path, fake)
    try:
        mcp = build_mcp_server(engine)
        res = asyncio.run(mcp.call_tool("screenshot", {}))
        # FastMCP 1.x returns list[ContentBlock] or (list[ContentBlock], structured)
        blocks = res[0] if isinstance(res, tuple) else res
        assert len(blocks) >= 1
        img_block = blocks[0]
        assert img_block.type == "image"
        assert img_block.mimeType == "image/png"
        decoded = Image.open(io.BytesIO(base64.b64decode(img_block.data)))
        assert decoded.size == (640, 360)

        res_z = asyncio.run(mcp.call_tool("zoom", {"region": [0, 0, 100, 50]}))
        z_blocks = res_z[0] if isinstance(res_z, tuple) else res_z
        assert z_blocks[0].type == "image"
    finally:
        engine.close()


def test_p0_01_release_all_failure_and_pending_wal_still_block(tmp_path: Path) -> None:
    fake = FakeKvmdTransport()
    engine = _engine(tmp_path, fake)
    try:
        engine.screenshot()
        engine.left_mouse_down()
        fake.fail_on_path["/api/hid/reset"] = 500
        with pytest.raises(ProtocolError):
            engine.release_all()
        assert engine.store.load_state().input_dirty is True
        with pytest.raises(DirtyInputError):
            engine.mouse_move([100, 100])
    finally:
        engine.close()

    # Pending WAL record blocks even if input_dirty flag itself was not saved
    fake2 = FakeKvmdTransport()
    e2 = _engine(tmp_path / "wal", fake2)
    try:
        e2.screenshot()
        st = e2.store.load_state()
        st.add_held_button("sess-x", "left", pending=True)
        e2.store.save_state(st)
        with pytest.raises(DirtyInputError):
            e2.mouse_move([10, 10])
    finally:
        e2.close()


def test_p1_05_shared_button_refcount_and_cli_session_cleanup(tmp_path: Path) -> None:
    fake = FakeKvmdTransport()
    eng_a = _engine(tmp_path, fake, session_id="sess-A")
    eng_b = _engine(tmp_path, fake, session_id="sess-B")
    ex_b = ClaudeToolsetExecutor(eng_b)
    try:
        eng_a.screenshot()
        eng_a.left_mouse_down()
        eng_b.left_mouse_down()
        # Session B fails -> cleanup removes B's hold without releasing A's physical button
        res_b = ex_b.execute_turn(
            [
                {
                    "id": "b1",
                    "toolset_name": "computer",
                    "name": "mouse_move",
                    "input": {"coordinate": [9999, 0]},
                }
            ]
        )
        assert res_b[0]["is_error"] is True
        assert "left" in fake.held_buttons
        eng_a.left_mouse_up()
        assert "left" not in fake.held_buttons
    finally:
        eng_a.close()
        eng_b.close()


def test_p1_06_07_08_09_10_11_final_closure(tmp_path: Path) -> None:
    # P1-06: after resolution invalidation, clicks without expect_frame require a fresh shot
    fake = FakeKvmdTransport(capture_size=(640, 360))
    eng = _engine(tmp_path / "p106", fake)
    try:
        eng.screenshot()
        fake.capture_size = (1280, 720)
        with pytest.raises(StaleFrameError):
            eng.zoom([0, 0, 100, 100])
        with pytest.raises(StaleFrameError):
            eng.left_click([50, 50])
    finally:
        eng.close()

    # P1-07: frame_ref changes when calibration version changes even on identical bytes
    fake7 = FakeKvmdTransport(capture_size=(640, 360), draw_cursor=True)
    e7 = _engine(tmp_path / "p107", fake7)
    try:
        s_before = e7.screenshot()
        e7.calibrate()
        s_after = e7.screenshot()
        assert s_before.frame_ref != s_after.frame_ref
    finally:
        e7.close()

    # P1-08: real letterbox [64, 575] allows its legal edges while rejecting real 1px border
    from ipkvm_cu.coords import ActiveArea
    from ipkvm_cu.errors import CoordinateError

    fake8 = FakeKvmdTransport(
        capture_size=(640, 360),
        active_area=ActiveArea(left=64.0, top=36.0, width=512.0, height=288.0),
        draw_cursor=True,
    )
    e8 = _engine(tmp_path / "p108", fake8)
    try:
        e8.calibrate()
        shot8 = e8.screenshot()
        e8.left_click([64, 36], expect_frame=shot8.frame_ref)
        e8.left_click([575, 323], expect_frame=shot8.frame_ref)
        with pytest.raises(CoordinateError):
            e8.left_click([63, 36], expect_frame=shot8.frame_ref)
        with pytest.raises(CoordinateError):
            e8.left_click([576, 323], expect_frame=shot8.frame_ref)
    finally:
        e8.close()

    # P1-09: HTTP transport returning static image without server_ts cannot fake stability
    fake9 = FakeKvmdTransport(capture_size=(320, 180))
    fake9.emit_server_ts = False
    clock = [0.0]
    e9 = _engine(
        tmp_path / "p109",
        fake9,
        sleep_fn=lambda dt: clock.__setitem__(0, clock[0] + dt),
        monotonic_fn=lambda: clock[0],
    )
    try:
        res9 = e9.wait_stable(wait_change=False, timeout_s=1.0, poll_interval_s=0.4)
        assert res9["stable"] is False
    finally:
        e9.close()

    # P1-10: non-JSON 504 on wheel chunk raises TimeoutUnknownError with progress
    fake10 = FakeKvmdTransport()
    e10 = _engine(tmp_path / "p110", fake10)
    try:
        fake10.http_504_after_apply_once.add("/api/hid/events/send_mouse_wheel")
        with pytest.raises(TimeoutUnknownError):
            e10.scroll("down", 200)
    finally:
        e10.close()

    # P1-11: ATX returning {} without bool `enabled` refuses GPIO fallback
    fake11 = FakeKvmdTransport(power_mode="gpio")
    fake11.atx_raw_result = {}
    e11 = _engine(tmp_path / "p111", fake11, allow_power=True, confirm_callback=lambda *_: True)
    try:
        with pytest.raises(ProtocolError) as exc_info:
            e11.power_action("short")
        assert exc_info.value.code == "power_probe_unknown"
        assert not any(e["op"] == "gpio_pulse" for e in fake11.events)
    finally:
        e11.close()
