"""Tests for ActionEngine safety/lifecycle, ClaudeToolsetExecutor (SDK 2.3.0), and CLI."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from ipkvm_cu.actions import ActionEngine
from ipkvm_cu.backends.kvmd import KvmdBackend
from ipkvm_cu.claude_executor import COMPUTER_TOOLSET_NAME, SKIPPED_MESSAGE, ClaudeToolsetExecutor
from ipkvm_cu.cli import run_cli
from ipkvm_cu.config import AppConfig, SafetyConfig, TargetConfig, TimingConfig
from ipkvm_cu.errors import DirtyInputError, ProtocolError, SafetyError, StaleFrameError
from tests.fakes import FakeKvmdTransport


def _make_engine(
    tmp_path: Path,
    fake: FakeKvmdTransport,
    *,
    read_only: bool = False,
    allow_power: bool = False,
    allow_msd: bool = False,
    confirm_callback=None,
) -> ActionEngine:
    cfg = AppConfig(
        target=TargetConfig(
            name="test-target",
            base_url="https://kvm.local",
            username="admin",
            password="secret",
            allow_insecure_tls=True,
        ),
        safety=SafetyConfig(
            read_only=read_only,
            allow_power=allow_power,
            allow_msd=allow_msd,
        ),
        timing=TimingConfig(settle_ms=0, double_click_delay_ms=10, drag_step_delay_ms=0),
        state_root=tmp_path,
    )
    backend = KvmdBackend(cfg.target, read_only=read_only, transport=fake)
    return ActionEngine(cfg, backend, confirm_callback=confirm_callback, sleep_fn=lambda _: None)


def test_claude_all_17_members_and_toolset_name_echo(tmp_path: Path) -> None:
    fake = FakeKvmdTransport(capture_size=(1920, 1080))
    engine = _make_engine(tmp_path, fake)
    ex = ClaudeToolsetExecutor(engine)
    try:
        calls = [
            {"id": "t1", "toolset_name": "computer", "name": "screenshot", "input": {}},
            {
                "id": "t2",
                "toolset_name": "computer",
                "name": "zoom",
                "input": {"region": [0, 0, 400, 300]},
            },
            {
                "id": "t3",
                "toolset_name": "computer",
                "name": "mouse_move",
                "input": {"coordinate": [500, 400]},
            },
            {"id": "t4", "toolset_name": "computer", "name": "cursor_position", "input": {}},
            {
                "id": "t5",
                "toolset_name": "computer",
                "name": "left_click",
                "input": {"coordinate": [500, 400]},
            },
            {
                "id": "t6",
                "toolset_name": "computer",
                "name": "right_click",
                "input": {"text": "shift"},
            },
            {"id": "t7", "toolset_name": "computer", "name": "middle_click", "input": {}},
            {"id": "t8", "toolset_name": "computer", "name": "double_click", "input": {}},
            {"id": "t9", "toolset_name": "computer", "name": "triple_click", "input": {}},
            {
                "id": "t10",
                "toolset_name": "computer",
                "name": "left_click_drag",
                "input": {"start_coordinate": [100, 100], "coordinate": [250, 200]},
            },
            {"id": "t11", "toolset_name": "computer", "name": "left_mouse_down", "input": {}},
            {"id": "t12", "toolset_name": "computer", "name": "left_mouse_up", "input": {}},
            {
                "id": "t13",
                "toolset_name": "computer",
                "name": "scroll",
                "input": {"scroll_direction": "down", "scroll_amount": 3, "coordinate": [500, 400]},
            },
            {
                "id": "t14",
                "toolset_name": "computer",
                "name": "type",
                "input": {"text": "TopSecret123!"},
            },
            {
                "id": "t15",
                "toolset_name": "computer",
                "name": "key",
                "input": {"text": "ctrl+c", "repeat": 2},
            },
            {
                "id": "t16",
                "toolset_name": "computer",
                "name": "hold_key",
                "input": {"text": "F2", "duration": 2},
            },
            {"id": "t17", "toolset_name": "computer", "name": "wait", "input": {"duration": 1}},
            {"id": "c1", "name": "kvm_status", "input": {}},
        ]
        results = ex.execute_turn(calls)
        assert len(results) == 18
        for r in results[:17]:
            assert r["toolset_name"] == COMPUTER_TOOLSET_NAME
            assert not r.get("is_error")
        assert results[3]["content"] == "X=500,Y=400"
        # Custom tool must NOT echo toolset_name: "computer"
        assert "toolset_name" not in results[17]
        assert not results[17].get("is_error")

        # Audit log must never contain raw typed secrets
        audit_text = engine.store.audit_path.read_text(encoding="utf-8")
        assert "TopSecret123!" not in audit_text
    finally:
        engine.close()


def test_claude_contract_strict_validation_and_batch_cleanup(tmp_path: Path) -> None:
    fake = FakeKvmdTransport(capture_size=(1920, 1080))
    engine = _make_engine(tmp_path, fake)
    ex = ClaudeToolsetExecutor(engine, disabled_members=("zoom",))
    try:
        # Take initial screenshot so coordinate basis exists
        engine.screenshot()

        # Batch: mouse_down succeeds -> move out-of-bounds fails -> mouse_up is skipped
        # Executor MUST release held left button automatically during cleanup!
        batch = [
            {"id": "a1", "toolset_name": "computer", "name": "left_mouse_down", "input": {}},
            {
                "id": "a2",
                "toolset_name": "computer",
                "name": "mouse_move",
                "input": {"coordinate": [9999, 10]},
            },
            {"id": "a3", "toolset_name": "computer", "name": "left_mouse_up", "input": {}},
        ]
        res = ex.execute_turn(batch)
        assert not res[0].get("is_error")
        assert res[1]["is_error"] is True and res[1]["toolset_name"] == "computer"
        assert res[2]["is_error"] is True and res[2]["content"] == SKIPPED_MESSAGE
        # Verify held button was released cleanly on failure
        assert "left" not in fake.held_buttons
        assert engine.store.load_state().held_buttons == []

        # SDK contract checks: left_mouse_down rejects coordinate, drag requires start_coordinate,
        # disabled zoom fails, missing toolset_name rejected
        bad_calls = [
            {
                "id": "b1",
                "toolset_name": "computer",
                "name": "left_mouse_down",
                "input": {"coordinate": [1, 1]},
            },
            {"id": "b2", "name": "left_click", "input": {}},
        ]
        res2 = ex.execute_turn(bad_calls)
        assert res2[0]["is_error"] is True
        assert res2[1]["is_error"] is True and "toolset_name" in res2[1]["content"]

        res_zoom = ex.execute_turn(
            [
                {
                    "id": "z1",
                    "toolset_name": "computer",
                    "name": "zoom",
                    "input": {"region": [0, 0, 100, 100]},
                }
            ]
        )
        assert res_zoom[0]["is_error"] is True
    finally:
        engine.close()


def test_dirty_input_blocks_until_release_all(tmp_path: Path) -> None:
    fake = FakeKvmdTransport()
    engine = _make_engine(tmp_path, fake)
    try:
        engine.screenshot()
        fake.fail_next_button_release = True
        with pytest.raises(ProtocolError):
            engine.left_click_drag([100, 100], [200, 200])

        assert engine.store.load_state().input_dirty is True
        with pytest.raises(DirtyInputError):
            engine.left_click([100, 100])

        engine.release_all()
        assert engine.store.load_state().input_dirty is False
        engine.left_click([100, 100])
    finally:
        engine.close()


def test_host_confirm_policy_and_stale_frame_and_audit_redaction(tmp_path: Path) -> None:
    fake = FakeKvmdTransport(ocr_text="SECRET-OCR-TOKEN")
    # Power disabled by policy
    e_no = _make_engine(tmp_path / "no", fake, allow_power=False, confirm_callback=lambda *_: True)
    try:
        with pytest.raises(SafetyError):
            e_no.power_action("short")
    finally:
        e_no.close()

    # Power allowed by policy but no confirm hook -> fail closed
    e_hookless = _make_engine(tmp_path / "hl", fake, allow_power=True, confirm_callback=None)
    try:
        with pytest.raises(SafetyError):
            e_hookless.power_action("short")
    finally:
        e_hookless.close()

    # Both policy and confirm hook approve
    e_ok = _make_engine(tmp_path / "ok", fake, allow_power=True, confirm_callback=lambda *_: True)
    try:
        shot = e_ok.screenshot()
        with pytest.raises(StaleFrameError):
            e_ok.left_click([100, 100], expect_frame="deadbeef0000")
        e_ok.left_click([100, 100], expect_frame=shot.frame_ref)
        assert e_ok.power_action("short")["status"] == "sent"
        assert e_ok.ocr()["text"] == "SECRET-OCR-TOKEN"
        assert "SECRET-OCR-TOKEN" not in e_ok.store.audit_path.read_text(encoding="utf-8")
    finally:
        e_ok.close()


def test_cli_check_and_shot_json(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    fake = FakeKvmdTransport(capture_size=(1280, 720))

    def factory(_cfg_path):
        return _make_engine(tmp_path, fake)

    rc = run_cli(["--json", "check"], engine_factory=factory)
    assert rc == 0
    out = json.loads(capsys.readouterr().out)
    assert out["hid"]["online"] is True

    shot_file = tmp_path / "out.png"
    rc2 = run_cli(["--json", "shot", "--grid", "-o", str(shot_file)], engine_factory=factory)
    assert rc2 == 0
    out2 = json.loads(capsys.readouterr().out)
    assert Path(out2["path"]).is_file()
    assert out2["size"] == [1280, 720]
