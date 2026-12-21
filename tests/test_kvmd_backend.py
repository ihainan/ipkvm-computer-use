"""Tests for KvmdBackend protocol strictness, chunking, safety, OCR, MSD, power, and SSH parsing."""

from __future__ import annotations

import httpx
import pytest

from ipkvm_cu.backends.kvmd import KvmdBackend
from ipkvm_cu.config import TargetConfig
from ipkvm_cu.errors import (
    AuthError,
    ConfigError,
    HidOfflineError,
    ProtocolError,
    SafetyError,
    TimeoutUnknownError,
)
from ipkvm_cu.tunnel import parse_ssh_jump
from tests.fakes import FakeKvmdTransport


def _target(**overrides) -> TargetConfig:
    base = dict(
        name="lab",
        base_url="https://192.168.188.13",
        username="admin",
        password="secret",
        allow_insecure_tls=True,
    )
    base.update(overrides)
    return TargetConfig(**base)


def test_auth_failure_and_redirect_rejection() -> None:
    fake = FakeKvmdTransport(username="admin", password="secret")
    bad = KvmdBackend(_target(password="wrong"), transport=fake)
    try:
        with pytest.raises(AuthError):
            bad.probe_capabilities()
    finally:
        bad.close()

    fake.redirect_path = "/api/streamer"
    good = KvmdBackend(_target(), transport=fake)
    try:
        with pytest.raises(ProtocolError):
            good.probe_capabilities()
    finally:
        good.close()


def test_wheel_chunking_splits_large_deltas() -> None:
    fake = FakeKvmdTransport()
    b = KvmdBackend(_target(), transport=fake)
    try:
        b.mouse_wheel(0, 300)
        wheels = [e["delta_y"] for e in fake.events if e["op"] == "wheel"]
        assert wheels == [127, 127, 46]
    finally:
        b.close()


def test_read_only_blocks_backend_writes() -> None:
    fake = FakeKvmdTransport()
    b = KvmdBackend(_target(), read_only=True, transport=fake)
    try:
        assert b.probe_capabilities().protocol_ok
        with pytest.raises(SafetyError):
            b.move_abs(0, 0)
        with pytest.raises(SafetyError):
            b.power_action("short")
    finally:
        b.close()


def test_hid_offline_and_relative_mouse_rejected() -> None:
    fake = FakeKvmdTransport(hid_online=False)
    b = KvmdBackend(_target(), transport=fake)
    try:
        with pytest.raises(HidOfflineError):
            b.move_abs(0, 0)
    finally:
        b.close()

    fake_rel = FakeKvmdTransport(hid_online=True, mouse_absolute=False)
    b2 = KvmdBackend(_target(), transport=fake_rel)
    try:
        with pytest.raises(HidOfflineError):
            b2.move_abs(0, 0)
    finally:
        b2.close()

    # Post-reboot lazy-online endpoints: kvmd reports hid.online=True while
    # keyboard.online / mouse.online stay False until the first HID report is written.
    fake_lazy = FakeKvmdTransport(
        hid_online=True, keyboard_online=False, mouse_online=False, mouse_absolute=True
    )
    fake_lazy.lazy_hid_wake = True
    b3 = KvmdBackend(_target(), transport=fake_lazy)
    try:
        b3.send_key("F9", state=True)
        b3.move_abs(0, 0)
        assert any(e["op"] == "key" and e["key"] == "F9" for e in fake_lazy.events)
        assert any(e["op"] == "move" for e in fake_lazy.events)
        assert fake_lazy.keyboard_online is True
        assert fake_lazy.mouse_online is True
    finally:
        b3.close()

    # Persistently dead keyboard endpoint fails BEFORE print_text sends any text
    fake_dead_kb = FakeKvmdTransport(hid_online=True, keyboard_online=False, mouse_online=True)
    b4 = KvmdBackend(_target(), transport=fake_dead_kb)
    try:
        with pytest.raises(HidOfflineError):
            b4.print_text("should-not-partially-send")
        assert not any(e["op"] == "print" for e in fake_dead_kb.events)
    finally:
        b4.close()


def test_ocr_checks_language_and_content_type() -> None:
    fake = FakeKvmdTransport(ocr_enabled=True, ocr_langs=["eng"])
    b = KvmdBackend(_target(), transport=fake)
    try:
        assert "Ubuntu" in b.ocr(langs=["eng"])
        with pytest.raises(ProtocolError):
            b.ocr(langs=["chi_sim"])
    finally:
        b.close()


def test_msd_and_power_state_machines_and_timeout_unknown() -> None:
    fake = FakeKvmdTransport(power_mode="gpio", msd_images={"u.iso": {"size": 100}})
    b = KvmdBackend(_target(), transport=fake)
    try:
        st = b.msd_mount("u.iso")
        assert st["drive"]["connected"] is True
        # Already connected refuses overwrite mount
        with pytest.raises(ProtocolError):
            b.msd_mount("u.iso")
        st2 = b.msd_eject()
        assert st2["drive"]["connected"] is False

        # GPIO power works
        res = b.power_action("short")
        assert res["backend"] == "gpio"
        assert res["channel"] == "short_button"

        # Non-idempotent timeout raises TimeoutUnknownError without retry
        fake.fail_on_path["/api/gpio/pulse"] = httpx.ReadTimeout("timed out")
        with pytest.raises(TimeoutUnknownError):
            b.power_action("reset")
    finally:
        b.close()


def test_ssh_jump_validation_blocks_option_injection() -> None:
    assert parse_ssh_jump("alice@198.51.100.10:22") == ("alice", "198.51.100.10", 22)
    assert parse_ssh_jump("jump.example.com") == (None, "jump.example.com", None)
    for bad in ("-oProxyCommand=id", "user@-bad", "host;rm -rf /", "host:99999"):
        with pytest.raises(ConfigError):
            parse_ssh_jump(bad)
