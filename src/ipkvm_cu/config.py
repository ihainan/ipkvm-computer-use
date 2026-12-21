"""Configuration loading and validation."""

from __future__ import annotations

import math
import os
import re
import tomllib
from dataclasses import dataclass, field
from pathlib import Path
from urllib.parse import urlparse

from .errors import ConfigError

_TARGET_NAME_RE = re.compile(r"^[A-Za-z0-9._-]{1,64}$")
_SSH_JUMP_RE = re.compile(r"^(?:[A-Za-z0-9._-]+@)?[A-Za-z0-9._-]+(?::[0-9]{1,5})?$")


def _parse_bool(value: object, default: bool = False) -> bool:
    if value is None:
        return default
    if isinstance(value, bool):
        return value
    s = str(value).strip().lower()
    if s in {"1", "true", "yes", "on"}:
        return True
    if s in {"0", "false", "no", "off"}:
        return False
    raise ConfigError(f"Invalid boolean value: {value!r}")


def _parse_int(value: object, default: int, *, minimum: int = 1) -> int:
    if value is None:
        return default
    if isinstance(value, bool) or isinstance(value, float):
        raise ConfigError(f"Expected integer, got {type(value).__name__}: {value!r}")
    if isinstance(value, str):
        s = value.strip()
        if not re.fullmatch(r"[+-]?[0-9]+", s):
            raise ConfigError(f"Invalid integer value: {value!r}")
        iv = int(s)
    elif isinstance(value, int):
        iv = value
    else:
        raise ConfigError(f"Invalid integer value: {value!r}")
    if iv < minimum:
        raise ConfigError(f"Integer value {iv} must be >= {minimum}")
    return iv


def _parse_float(value: object, default: float, *, minimum: float = 0.0) -> float:
    if value is None:
        return default
    if isinstance(value, bool):
        raise ConfigError(f"Expected float, got boolean: {value!r}")
    try:
        fv = float(value)
    except (TypeError, ValueError) as exc:
        raise ConfigError(f"Invalid float value: {value!r}") from exc
    if not math.isfinite(fv) or fv < minimum:
        raise ConfigError(f"Float value {fv} must be finite and >= {minimum}")
    return fv


@dataclass(frozen=True)
class TargetConfig:
    name: str
    base_url: str
    username: str
    password: str
    ca_cert: str | None = None
    allow_insecure_tls: bool = False
    allow_insecure_http: bool = False
    ssh_jump: str | None = None
    ssh_known_hosts: str | None = None
    ssh_host_key_alias: str | None = None
    timeout_s: float = 10.0
    ocr_timeout_s: float = 20.0
    gpio_power_channels: dict[str, str] = field(
        default_factory=lambda: {
            "short": "short_button",
            "long": "long_button",
            "reset": "reset_button",
        }
    )

    @property
    def parsed_host_port(self) -> tuple[str, str, int]:
        parsed = urlparse(self.base_url)
        scheme = parsed.scheme.lower()
        host = parsed.hostname or ""
        port = parsed.port or (443 if scheme == "https" else 80)
        return scheme, host, port


@dataclass(frozen=True)
class SafetyConfig:
    read_only: bool = False
    allow_power: bool = False
    allow_msd: bool = False
    allow_move_clamp: bool = False
    max_wait_s: int = 300
    max_hold_key_s: int = 300
    max_key_repeat: int = 100
    max_type_chars: int = 4096


@dataclass(frozen=True)
class VisionConfig:
    max_long_edge: int = 2576
    max_visual_tokens: int = 4784
    patch_size: int = 28
    screenshot_format: str = "png"
    jpeg_quality: int = 85
    tile_size: int = 32
    max_calibration_residual_px: float = 3.0


@dataclass(frozen=True)
class TimingConfig:
    settle_ms: int = 300
    double_click_delay_ms: int = 80
    drag_step_px: int = 50
    drag_step_delay_ms: int = 10
    type_delay_s: float = 0.02


@dataclass(frozen=True)
class AppConfig:
    target: TargetConfig
    safety: SafetyConfig = field(default_factory=SafetyConfig)
    vision: VisionConfig = field(default_factory=VisionConfig)
    timing: TimingConfig = field(default_factory=TimingConfig)
    state_root: Path = field(default_factory=lambda: Path.home() / ".local" / "state" / "ipkvm-cu")

    @property
    def target_state_dir(self) -> Path:
        return self.state_root / self.target.name


def validate_config(cfg: AppConfig) -> AppConfig:
    if not _TARGET_NAME_RE.match(cfg.target.name):
        raise ConfigError(
            "target.name must match ^[A-Za-z0-9._-]{1,64}$ to safely isolate state files"
        )
    parsed = urlparse(cfg.target.base_url)
    scheme = parsed.scheme.lower()
    if scheme not in {"https", "http"} or not parsed.hostname:
        raise ConfigError(f"Invalid target.base_url: {cfg.target.base_url!r}")
    if scheme == "http" and not cfg.target.allow_insecure_http:
        raise ConfigError(
            "Plain HTTP is disabled by default; use https:// or explicitly set "
            "target.allow_insecure_http = true"
        )
    if cfg.target.ca_cert and not Path(cfg.target.ca_cert).expanduser().is_file():
        raise ConfigError(f"target.ca_cert does not exist: {cfg.target.ca_cert}")
    if not cfg.target.username or not cfg.target.password:
        raise ConfigError("target.username and target.password are required")
    if cfg.target.ssh_jump:
        if cfg.target.ssh_jump.startswith("-") or not _SSH_JUMP_RE.match(cfg.target.ssh_jump):
            raise ConfigError(
                "Invalid target.ssh_jump; expected [user@]host[:port] with no shell flags"
            )
    if cfg.vision.screenshot_format not in {"png", "jpeg"}:
        raise ConfigError("vision.screenshot_format must be 'png' or 'jpeg'")
    if cfg.vision.max_long_edge < 64 or cfg.vision.max_visual_tokens < 16:
        raise ConfigError("vision image budget limits are too small")
    return cfg


def load_config(config_path: str | Path | None = None) -> AppConfig:
    raw: dict = {}
    if config_path is not None:
        path = Path(config_path).expanduser()
        if not path.is_file():
            raise ConfigError(f"Configuration file not found: {path}")
        try:
            raw = tomllib.loads(path.read_text(encoding="utf-8"))
        except Exception as exc:
            raise ConfigError(f"Failed to parse TOML config {path}: {exc}") from exc

    t_raw = raw.get("target", {})
    s_raw = raw.get("safety", {})
    v_raw = raw.get("vision", {})
    tm_raw = raw.get("timing", {})

    def env_or(env_key: str, section: dict, key: str, default: object = None) -> object:
        val = os.environ.get(env_key)
        if val is not None and val != "":
            return val
        return section.get(key, default)

    gpio_channels = dict(
        t_raw.get(
            "gpio_power_channels",
            {
                "short": "short_button",
                "long": "long_button",
                "reset": "reset_button",
            },
        )
    )

    ca_cert_val = env_or("IPKVM_CA_CERT", t_raw, "ca_cert", None)
    ssh_jump_val = env_or("IPKVM_SSH_JUMP", t_raw, "ssh_jump", None)
    ssh_kh_val = env_or("IPKVM_SSH_KNOWN_HOSTS", t_raw, "ssh_known_hosts", None)
    ssh_alias_val = env_or("IPKVM_SSH_HOST_KEY_ALIAS", t_raw, "ssh_host_key_alias", None)

    target = TargetConfig(
        name=str(env_or("IPKVM_TARGET_NAME", t_raw, "name", "default")),
        base_url=str(env_or("IPKVM_BASE_URL", t_raw, "base_url", "")).rstrip("/"),
        username=str(env_or("IPKVM_USERNAME", t_raw, "username", "")),
        password=str(env_or("IPKVM_PASSWORD", t_raw, "password", "")),
        ca_cert=str(Path(str(ca_cert_val)).expanduser()) if ca_cert_val else None,
        allow_insecure_tls=_parse_bool(
            env_or("IPKVM_ALLOW_INSECURE_TLS", t_raw, "allow_insecure_tls", False), False
        ),
        allow_insecure_http=_parse_bool(
            env_or("IPKVM_ALLOW_INSECURE_HTTP", t_raw, "allow_insecure_http", False), False
        ),
        ssh_jump=str(ssh_jump_val).strip() if ssh_jump_val else None,
        ssh_known_hosts=str(Path(str(ssh_kh_val)).expanduser()) if ssh_kh_val else None,
        ssh_host_key_alias=str(ssh_alias_val).strip() if ssh_alias_val else None,
        timeout_s=_parse_float(
            env_or("IPKVM_TIMEOUT_S", t_raw, "timeout_s", 10.0), 10.0, minimum=0.1
        ),
        ocr_timeout_s=_parse_float(
            env_or("IPKVM_OCR_TIMEOUT_S", t_raw, "ocr_timeout_s", 20.0), 20.0, minimum=0.1
        ),
        gpio_power_channels=gpio_channels,
    )

    safety = SafetyConfig(
        read_only=_parse_bool(env_or("IPKVM_READ_ONLY", s_raw, "read_only", False), False),
        allow_power=_parse_bool(env_or("IPKVM_ALLOW_POWER", s_raw, "allow_power", False), False),
        allow_msd=_parse_bool(env_or("IPKVM_ALLOW_MSD", s_raw, "allow_msd", False), False),
        allow_move_clamp=_parse_bool(
            env_or("IPKVM_ALLOW_MOVE_CLAMP", s_raw, "allow_move_clamp", False), False
        ),
        max_wait_s=_parse_int(s_raw.get("max_wait_s"), 300, minimum=1),
        max_hold_key_s=_parse_int(s_raw.get("max_hold_key_s"), 300, minimum=1),
        max_key_repeat=_parse_int(s_raw.get("max_key_repeat"), 100, minimum=1),
        max_type_chars=_parse_int(s_raw.get("max_type_chars"), 4096, minimum=1),
    )

    vision = VisionConfig(
        max_long_edge=_parse_int(
            env_or("IPKVM_MAX_LONG_EDGE", v_raw, "max_long_edge", 2576), 2576, minimum=64
        ),
        max_visual_tokens=_parse_int(
            env_or("IPKVM_MAX_VISUAL_TOKENS", v_raw, "max_visual_tokens", 4784), 4784, minimum=16
        ),
        patch_size=_parse_int(v_raw.get("patch_size"), 28, minimum=1),
        screenshot_format=str(
            env_or("IPKVM_SCREENSHOT_FORMAT", v_raw, "screenshot_format", "png")
        ).lower(),
        jpeg_quality=_parse_int(v_raw.get("jpeg_quality"), 85, minimum=10),
        tile_size=_parse_int(v_raw.get("tile_size"), 32, minimum=4),
        max_calibration_residual_px=_parse_float(
            v_raw.get("max_calibration_residual_px"), 3.0, minimum=0.1
        ),
    )

    timing = TimingConfig(
        settle_ms=_parse_int(env_or("IPKVM_SETTLE_MS", tm_raw, "settle_ms", 300), 300, minimum=0),
        double_click_delay_ms=_parse_int(tm_raw.get("double_click_delay_ms"), 80, minimum=10),
        drag_step_px=_parse_int(tm_raw.get("drag_step_px"), 50, minimum=1),
        drag_step_delay_ms=_parse_int(tm_raw.get("drag_step_delay_ms"), 10, minimum=0),
        type_delay_s=_parse_float(tm_raw.get("type_delay_s"), 0.02, minimum=0.0),
    )

    state_root_raw = env_or("IPKVM_STATE_DIR", raw.get("paths", {}), "state_dir", None)
    state_root = (
        Path(str(state_root_raw)).expanduser()
        if state_root_raw
        else Path.home() / ".local" / "state" / "ipkvm-cu"
    )

    return validate_config(
        AppConfig(
            target=target,
            safety=safety,
            vision=vision,
            timing=timing,
            state_root=state_root,
        )
    )
