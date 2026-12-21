"""Unit tests for visual-token-safe resizing and endpoint-aligned coordinate mapping."""

from __future__ import annotations

import pytest

from ipkvm_cu.coords import (
    HID_MAX,
    HID_MIN,
    ActiveArea,
    CoordinateMapper,
    fit_image_budget,
    visual_tokens,
)
from ipkvm_cu.errors import CoordinateError


@pytest.mark.parametrize(
    ("w", "h"),
    [
        (1920, 1080),
        (3840, 2160),
        (2560, 1460),
        (4000, 3000),
        (2048, 2048),
        (5120, 1440),
        (640, 480),
        (1, 1),
    ],
)
def test_fit_image_budget_strictly_respects_opus_limits(w: int, h: int) -> None:
    rw, rh = fit_image_budget(w, h, max_long_edge=2576, max_visual_tokens=4784, patch_size=28)
    assert rw >= 1 and rh >= 1
    assert max(rw, rh) <= 2576
    assert visual_tokens(rw, rh, 28) <= 4784


def test_fit_image_budget_keeps_1080p_native() -> None:
    assert fit_image_budget(1920, 1080) == (1920, 1080)
    assert visual_tokens(1920, 1080) == 2691


def test_endpoint_aligned_roundtrip_1080p_and_scaled() -> None:
    for cap, scr in [((1920, 1080), (1920, 1080)), ((3840, 2160), (2576, 1449))]:
        mapper = CoordinateMapper(cap, scr)
        # Exact corners
        assert mapper.screenshot_to_hid(0, 0) == (HID_MIN, HID_MIN, False)
        assert mapper.screenshot_to_hid(scr[0] - 1, scr[1] - 1) == (HID_MAX, HID_MAX, False)
        assert mapper.hid_to_screenshot(HID_MIN, HID_MIN) == (0, 0)
        assert mapper.hid_to_screenshot(HID_MAX, HID_MAX) == (scr[0] - 1, scr[1] - 1)

        # Every sampled pixel roundtrips with zero out-of-bounds
        for x in (0, 1, scr[0] // 2, scr[0] - 2, scr[0] - 1):
            for y in (0, 1, scr[1] // 2, scr[1] - 2, scr[1] - 1):
                hx, hy, clamped = mapper.screenshot_to_hid(x, y)
                assert not clamped
                rx, ry = mapper.hid_to_screenshot(hx, hy)
                assert abs(rx - x) <= 1
                assert abs(ry - y) <= 1


def test_letterbox_rejects_border_click_by_default() -> None:
    active = ActiveArea(left=160, top=90, width=1600, height=900)
    mapper = CoordinateMapper((1920, 1080), (1920, 1080), active)

    with pytest.raises(CoordinateError):
        mapper.screenshot_to_hid(20, 500, allow_clamp=False)

    with pytest.raises(CoordinateError):
        mapper.screenshot_to_hid(1920, 500, allow_clamp=False)

    # Inside active area maps cleanly to HID endpoints
    assert mapper.screenshot_to_hid(160, 90) == (HID_MIN, HID_MIN, False)
    assert mapper.screenshot_to_hid(1759, 989) == (HID_MAX, HID_MAX, False)


def test_region_half_open_mapping() -> None:
    mapper = CoordinateMapper((3840, 2160), (1920, 1080))
    assert mapper.region_to_capture_box([0, 0, 1920, 1080]) == (0, 0, 3840, 2160)
    assert mapper.region_to_capture_box([1919, 1079, 1920, 1080]) == (3838, 2158, 3840, 2160)

    with pytest.raises(CoordinateError):
        mapper.region_to_capture_box([100, 100, 100, 200])
    with pytest.raises(CoordinateError):
        mapper.region_to_capture_box([0, 0, 1921, 1080])
