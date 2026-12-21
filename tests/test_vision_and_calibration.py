"""Tests for tile-based diff, zoom/grid rendering, and dual-cursor-safe calibration."""

from __future__ import annotations

import pytest
from PIL import Image, ImageDraw

from ipkvm_cu.backends.kvmd import KvmdBackend
from ipkvm_cu.config import TargetConfig
from ipkvm_cu.coords import ActiveArea, CoordinateMapper, visual_tokens
from ipkvm_cu.errors import CalibrationError
from ipkvm_cu.vision import calibrate_pointer, crop_zoom, decode_image, max_tile_diff
from tests.fakes import FakeKvmdTransport


def _make_backend(fake: FakeKvmdTransport) -> KvmdBackend:
    cfg = TargetConfig(
        name="test",
        base_url="https://kvm.local",
        username="admin",
        password="secret",
        allow_insecure_tls=True,
    )
    return KvmdBackend(cfg, transport=fake)


def test_tile_diff_detects_small_10x10_patch_on_1080p() -> None:
    img_a = Image.new("RGB", (1920, 1080), (0, 0, 0))
    img_b = img_a.copy()
    ImageDraw.Draw(img_b).rectangle([500, 500, 509, 509], fill=(255, 255, 255))
    diff = max_tile_diff(img_a, img_b, tile_size=32)
    # 100 bright pixels in a 32x32=1024 tile -> ~0.0976 (orders of magnitude above global ~0.000048)
    assert diff > 0.05


def test_zoom_crops_native_and_respects_budget() -> None:
    native = Image.new("RGB", (3840, 2160), (20, 30, 40))
    mapper = CoordinateMapper((3840, 2160), (1920, 1080))
    zoomed, box = crop_zoom(
        native,
        mapper,
        [100, 100, 300, 200],
        max_long_edge=2576,
        max_visual_tokens=4784,
        grid=True,
    )
    assert box == (200, 200, 600, 400)
    assert max(zoomed.size) <= 2576
    assert visual_tokens(*zoomed.size) <= 4784


def test_calibration_recovers_letterboxed_active_area() -> None:
    true_area = ActiveArea(left=120.0, top=60.0, width=1040.0, height=600.0)
    fake = FakeKvmdTransport(capture_size=(1280, 720), active_area=true_area, draw_cursor=True)
    backend = _make_backend(fake)
    try:
        res = calibrate_pointer(backend, settle_s=0.0, max_residual_px=3.0)
        assert abs(res.active_area.left - 120.0) <= 2.0
        assert abs(res.active_area.top - 60.0) <= 2.0
        assert abs(res.active_area.width - 1040.0) <= 2.0
        assert abs(res.active_area.height - 600.0) <= 2.0
        assert res.residual_px <= 2.0
        assert res.validation_error_px <= 2.0
    finally:
        backend.close()


def test_calibration_fails_when_cursor_hidden_or_animated() -> None:
    fake_hidden = FakeKvmdTransport(capture_size=(640, 360), draw_cursor=False)
    b1 = _make_backend(fake_hidden)
    try:
        with pytest.raises(CalibrationError):
            calibrate_pointer(b1, settle_s=0.0)
    finally:
        b1.close()

    fake_anim = FakeKvmdTransport(capture_size=(640, 360), draw_cursor=True)
    fake_anim.animated_noise = True
    b2 = _make_backend(fake_anim)
    try:
        with pytest.raises(CalibrationError):
            calibrate_pointer(b2, settle_s=0.0)
    finally:
        b2.close()


def test_decode_snapshot_roundtrip() -> None:
    fake = FakeKvmdTransport(capture_size=(640, 360))
    b = _make_backend(fake)
    try:
        snap = b.snapshot()
        assert decode_image(snap.data).size == (640, 360)
    finally:
        b.close()
