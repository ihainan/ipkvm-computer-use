"""Keysym / OpenAI key name to kvmd WEB_TO_EVDEV mapping and text validation."""

from __future__ import annotations

from .errors import IpkvmError

# Verified directly from kvmd.keyboard.mappings.WEB_TO_EVDEV (115 keys)
KVMD_WEB_KEYS: frozenset[str] = frozenset(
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

_LOWER_WEB_KEYS: dict[str, str] = {k.lower(): k for k in KVMD_WEB_KEYS}

_KEY_ALIASES: dict[str, str] = {
    # Modifiers
    "ctrl": "ControlLeft",
    "control": "ControlLeft",
    "ctrl_l": "ControlLeft",
    "control_l": "ControlLeft",
    "lctrl": "ControlLeft",
    "ctrl_r": "ControlRight",
    "control_r": "ControlRight",
    "rctrl": "ControlRight",
    "shift": "ShiftLeft",
    "shift_l": "ShiftLeft",
    "lshift": "ShiftLeft",
    "shift_r": "ShiftRight",
    "rshift": "ShiftRight",
    "alt": "AltLeft",
    "alt_l": "AltLeft",
    "lalt": "AltLeft",
    "option": "AltLeft",
    "alt_r": "AltRight",
    "ralt": "AltRight",
    "altgr": "AltRight",
    "super": "MetaLeft",
    "super_l": "MetaLeft",
    "win": "MetaLeft",
    "windows": "MetaLeft",
    "cmd": "MetaLeft",
    "command": "MetaLeft",
    "meta": "MetaLeft",
    "meta_l": "MetaLeft",
    "super_r": "MetaRight",
    "meta_r": "MetaRight",
    "win_r": "MetaRight",
    # Editing
    "return": "Enter",
    "enter": "Enter",
    "tab": "Tab",
    "backspace": "Backspace",
    "bs": "Backspace",
    "delete": "Delete",
    "del": "Delete",
    "insert": "Insert",
    "ins": "Insert",
    "escape": "Escape",
    "esc": "Escape",
    "space": "Space",
    " ": "Space",
    # Navigation
    "up": "ArrowUp",
    "down": "ArrowDown",
    "left": "ArrowLeft",
    "right": "ArrowRight",
    "home": "Home",
    "end": "End",
    "page_up": "PageUp",
    "pageup": "PageUp",
    "prior": "PageUp",
    "pgup": "PageUp",
    "page_down": "PageDown",
    "pagedown": "PageDown",
    "next": "PageDown",
    "pgdn": "PageDown",
    # System
    "print": "PrintScreen",
    "printscreen": "PrintScreen",
    "prtsc": "PrintScreen",
    "sys_req": "PrintScreen",
    "scroll_lock": "ScrollLock",
    "scrolllock": "ScrollLock",
    "pause": "Pause",
    "break": "Pause",
    "caps_lock": "CapsLock",
    "capslock": "CapsLock",
    "num_lock": "NumLock",
    "numlock": "NumLock",
    "menu": "ContextMenu",
    # Keypad
    "kp_0": "Numpad0",
    "kp_1": "Numpad1",
    "kp_2": "Numpad2",
    "kp_3": "Numpad3",
    "kp_4": "Numpad4",
    "kp_5": "Numpad5",
    "kp_6": "Numpad6",
    "kp_7": "Numpad7",
    "kp_8": "Numpad8",
    "kp_9": "Numpad9",
    "kp_enter": "NumpadEnter",
    "kp_add": "NumpadAdd",
    "kp_subtract": "NumpadSubtract",
    "kp_multiply": "NumpadMultiply",
    "kp_divide": "NumpadDivide",
    "kp_decimal": "NumpadDecimal",
    # Media
    "xf86audiomute": "AudioVolumeMute",
    "xf86audioraisevolume": "AudioVolumeUp",
    "xf86audiolowervolume": "AudioVolumeDown",
    # Punctuation
    "-": "Minus",
    "minus": "Minus",
    "=": "Equal",
    "equal": "Equal",
    "[": "BracketLeft",
    "bracketleft": "BracketLeft",
    "]": "BracketRight",
    "bracketright": "BracketRight",
    "\\": "Backslash",
    "backslash": "Backslash",
    ";": "Semicolon",
    "semicolon": "Semicolon",
    "'": "Quote",
    "apostrophe": "Quote",
    "`": "Backquote",
    "grave": "Backquote",
    ",": "Comma",
    "comma": "Comma",
    ".": "Period",
    "period": "Period",
    "/": "Slash",
    "slash": "Slash",
}

_MODIFIER_WEB_KEYS: frozenset[str] = frozenset(
    {
        "ControlLeft",
        "ControlRight",
        "ShiftLeft",
        "ShiftRight",
        "AltLeft",
        "AltRight",
        "MetaLeft",
        "MetaRight",
    }
)


def resolve_single_key(token: str) -> str:
    """Resolve one key name (X11 keysym, OpenAI key, WebCode, or single ASCII letter/digit)."""
    if not token:
        raise IpkvmError("Empty key name", code="invalid_key")
    if token in KVMD_WEB_KEYS:
        return token
    low = token.lower()
    if low in _KEY_ALIASES:
        return _KEY_ALIASES[low]
    if low in _LOWER_WEB_KEYS:
        return _LOWER_WEB_KEYS[low]
    if len(token) == 1 and token.isascii():
        ch = token
        if "a" <= ch.lower() <= "z":
            code = f"Key{ch.upper()}"
            if code in KVMD_WEB_KEYS:
                return code
        if "0" <= ch <= "9":
            code = f"Digit{ch}"
            if code in KVMD_WEB_KEYS:
                return code
    raise IpkvmError(f"Unsupported or unknown key name: {token!r}", code="invalid_key")


def parse_key_combo(combo: str) -> list[str]:
    """Parse a '+'-separated key combo into ordered kvmd WebCode names."""
    if not isinstance(combo, str) or not combo.strip():
        raise IpkvmError("Key combo must be a non-empty string", code="invalid_key")
    # Support literal '+' key as 'plus' or standalone '+'
    stripped = combo.strip()
    if stripped == "+":
        return ["ShiftLeft", "Equal"]
    parts = [p.strip() for p in stripped.split("+")]
    if any(not p for p in parts):
        raise IpkvmError(f"Malformed key combination: {combo!r}", code="invalid_key")

    resolved: list[str] = []
    for part in parts:
        if part.lower() == "plus":
            for k in ("ShiftLeft", "Equal"):
                if k not in resolved:
                    resolved.append(k)
            continue
        code = resolve_single_key(part)
        if code not in resolved:
            resolved.append(code)
    return resolved


def parse_modifiers(mods: str | None) -> list[str]:
    """Parse optional modifier string for clicks/drags/scrolls; reject non-modifier keys."""
    if mods is None or not mods.strip():
        return []
    keys = parse_key_combo(mods)
    non_mods = [k for k in keys if k not in _MODIFIER_WEB_KEYS]
    if non_mods:
        raise IpkvmError(
            f"Modifier string contains non-modifier keys: {non_mods}",
            code="invalid_modifier",
        )
    return keys


def validate_type_text(text: str, *, max_chars: int = 4096) -> str:
    """Validate text for US keymap typing; reject unmappable chars rather than dropping them."""
    if not isinstance(text, str):
        raise IpkvmError("type text must be a string", code="invalid_text")
    if len(text) > max_chars:
        raise IpkvmError(
            f"Text length {len(text)} exceeds maximum allowed {max_chars} characters",
            code="text_too_long",
        )
    bad_chars: list[str] = []
    for ch in text:
        code = ord(ch)
        if ch in {"\n", "\r", "\t"} or (32 <= code <= 126):
            continue
        rep = f"U+{code:04X}"
        if rep not in bad_chars:
            bad_chars.append(rep)
    if bad_chars:
        sample = ", ".join(bad_chars[:8])
        raise IpkvmError(
            f"Text contains characters not mappable on US HID keymap: {sample}",
            code="unmappable_text",
        )
    return text.replace("\r\n", "\n").replace("\r", "\n")
