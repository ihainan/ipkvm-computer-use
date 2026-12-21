"""Tests for key mapping, modifier validation, and text validation."""

from __future__ import annotations

import pytest

from ipkvm_cu.errors import IpkvmError
from ipkvm_cu.keys import (
    KVMD_WEB_KEYS,
    parse_key_combo,
    parse_modifiers,
    resolve_single_key,
    validate_type_text,
)


def test_all_115_web_keys_roundtrip() -> None:
    assert len(KVMD_WEB_KEYS) == 115
    for key in KVMD_WEB_KEYS:
        assert resolve_single_key(key) == key


@pytest.mark.parametrize(
    ("combo", "expected"),
    [
        ("Return", ["Enter"]),
        ("BackSpace", ["Backspace"]),
        ("ctrl+alt+Delete", ["ControlLeft", "AltLeft", "Delete"]),
        ("super+ctrl+shift+b", ["MetaLeft", "ControlLeft", "ShiftLeft", "KeyB"]),
        ("Page_Down", ["PageDown"]),
        ("F2", ["F2"]),
        ("alt+Tab", ["AltLeft", "Tab"]),
    ],
)
def test_key_combo_parsing(combo: str, expected: list[str]) -> None:
    assert parse_key_combo(combo) == expected


def test_invalid_key_and_modifier_rejected() -> None:
    with pytest.raises(IpkvmError):
        parse_key_combo("NotARealKey")
    with pytest.raises(IpkvmError):
        parse_modifiers("ctrl+a")
    assert parse_modifiers("ctrl+shift") == ["ControlLeft", "ShiftLeft"]


def test_validate_type_text_rejects_unmappable_chars() -> None:
    assert validate_type_text("hello world\r\n123!") == "hello world\n123!"
    with pytest.raises(IpkvmError):
        validate_type_text("hello 世界")
    with pytest.raises(IpkvmError):
        validate_type_text("a" * 50, max_chars=10)
