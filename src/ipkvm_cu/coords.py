"""Exact coordinate mapping and visual-token-safe image sizing."""

from __future__ import annotations

import math
from dataclasses import dataclass

from .errors import CoordinateError

HID_MIN = -32768
HID_MAX = 32767
HID_SPAN = HID_MAX - HID_MIN  # 65535


def visual_tokens(width: int, height: int, patch_size: int = 28) -> int:
    if width <= 0 or height <= 0 or patch_size <= 0:
        raise CoordinateError(f"Invalid image dimensions: {width}x{height} (patch={patch_size})")
    return math.ceil(width / patch_size) * math.ceil(height / patch_size)


def fit_image_budget(
    width: int,
    height: int,
    *,
    max_long_edge: int = 2576,
    max_visual_tokens: int = 4784,
    patch_size: int = 28,
    allow_upscale: bool = False,
) -> tuple[int, int]:
    """Compute integer (W, H) guaranteed to satisfy both long-edge and visual-token budgets."""
    if width <= 0 or height <= 0:
        raise CoordinateError(f"Image dimensions must be positive, got {width}x{height}")

    long_edge = max(width, height)
    scale_edge = max_long_edge / long_edge
    scale_area = math.sqrt((max_visual_tokens * patch_size * patch_size) / (width * height))
    scale = min(scale_edge, scale_area)
    if not allow_upscale:
        scale = min(1.0, scale)

    # Initial candidate
    w = max(1, min(max_long_edge, round(width * scale)))
    h = max(1, min(max_long_edge, round(height * scale)))

    if visual_tokens(w, h, patch_size) <= max_visual_tokens and max(w, h) <= max_long_edge:
        return w, h

    # Binary search on scale factor to strictly satisfy discrete ceil(w/patch) * ceil(h/patch)
    lo = 0.0
    hi = scale
    best = (1, 1)
    for _ in range(32):
        mid = (lo + hi) / 2.0
        cw = max(1, min(max_long_edge, int(math.floor(width * mid))))
        ch = max(1, min(max_long_edge, int(math.floor(height * mid))))
        if max(cw, ch) <= max_long_edge and visual_tokens(cw, ch, patch_size) <= max_visual_tokens:
            best = (cw, ch)
            lo = mid
        else:
            hi = mid
    return best


@dataclass(frozen=True)
class ActiveArea:
    left: float
    top: float
    width: float
    height: float

    def validate(self, capture_w: int, capture_h: int) -> None:
        if capture_w <= 0 or capture_h <= 0:
            raise CoordinateError(f"Invalid capture dimensions: {capture_w}x{capture_h}")
        if self.width <= 1.0 or self.height <= 1.0:
            raise CoordinateError(f"ActiveArea width/height must be > 1, got {self}")
        if (
            self.left < -0.5
            or self.top < -0.5
            or self.left + self.width > capture_w + 0.5
            or self.top + self.height > capture_h + 0.5
        ):
            raise CoordinateError(
                f"ActiveArea {self} falls outside capture frame {capture_w}x{capture_h}"
            )

    @classmethod
    def full(cls, capture_w: int, capture_h: int) -> ActiveArea:
        return cls(left=0.0, top=0.0, width=float(capture_w), height=float(capture_h))


class CoordinateMapper:
    """Endpoint-aligned bidirectional mapper between screenshot pixels and kvmd HID range."""

    def __init__(
        self,
        capture_size: tuple[int, int],
        screenshot_size: tuple[int, int],
        active_area: ActiveArea | None = None,
    ) -> None:
        self.capture_w, self.capture_h = capture_size
        self.screen_w, self.screen_h = screenshot_size
        if self.capture_w <= 0 or self.capture_h <= 0 or self.screen_w <= 0 or self.screen_h <= 0:
            raise CoordinateError(
                f"Invalid sizes: capture={capture_size}, screenshot={screenshot_size}"
            )
        self.active = active_area or ActiveArea.full(self.capture_w, self.capture_h)
        self.active.validate(self.capture_w, self.capture_h)

    def screenshot_to_capture(
        self, x: int | float, y: int | float, *, allow_clamp: bool = False
    ) -> tuple[float, float, bool]:
        """Map screenshot pixel (x, y) to continuous native capture coordinates (xc, yc)."""
        if isinstance(x, bool) or isinstance(y, bool):
            raise CoordinateError("Coordinates must be numbers, not booleans")
        clamped = False
        fx = float(x)
        fy = float(y)
        max_x = float(self.screen_w - 1)
        max_y = float(self.screen_h - 1)

        if fx < 0.0 or fx > max_x or fy < 0.0 or fy > max_y:
            if not allow_clamp:
                raise CoordinateError(
                    f"Coordinate ({x}, {y}) is outside screenshot bounds "
                    f"[0, {self.screen_w - 1}] x [0, {self.screen_h - 1}]"
                )
            fx = min(max(0.0, fx), max_x)
            fy = min(max(0.0, fy), max_y)
            clamped = True

        xc = 0.0 if self.screen_w == 1 else fx * (self.capture_w - 1) / (self.screen_w - 1)
        yc = 0.0 if self.screen_h == 1 else fy * (self.capture_h - 1) / (self.screen_h - 1)
        return xc, yc, clamped

    def screenshot_to_hid(
        self, x: int | float, y: int | float, *, allow_clamp: bool = False
    ) -> tuple[int, int, bool]:
        """Map screenshot pixel (x, y) to kvmd HID [-32768, 32767] with endpoint alignment."""
        xc, yc, clamped = self.screenshot_to_capture(x, y, allow_clamp=allow_clamp)

        right_edge = self.active.left + self.active.width - 1.0
        bottom_edge = self.active.top + self.active.height - 1.0
        quant_tol = 1e-6

        if (
            xc < self.active.left - quant_tol
            or xc > right_edge + quant_tol
            or yc < self.active.top - quant_tol
            or yc > bottom_edge + quant_tol
        ):
            if not allow_clamp:
                raise CoordinateError(
                    f"Coordinate ({x}, {y}) falls in letterbox/border outside active display area"
                )
            xc = min(max(self.active.left, xc), right_edge)
            yc = min(max(self.active.top, yc), bottom_edge)
            clamped = True

        u = (xc - self.active.left) / (self.active.width - 1.0)
        v = (yc - self.active.top) / (self.active.height - 1.0)
        u = min(max(0.0, u), 1.0)
        v = min(max(0.0, v), 1.0)

        hid_x = min(max(HID_MIN, round(u * HID_SPAN) + HID_MIN), HID_MAX)
        hid_y = min(max(HID_MIN, round(v * HID_SPAN) + HID_MIN), HID_MAX)
        return hid_x, hid_y, clamped

    def hid_to_screenshot(self, hid_x: int, hid_y: int) -> tuple[int, int]:
        """Inverse map kvmd HID [-32768, 32767] back to integer screenshot pixels."""
        u = min(max(0.0, (hid_x - HID_MIN) / HID_SPAN), 1.0)
        v = min(max(0.0, (hid_y - HID_MIN) / HID_SPAN), 1.0)
        xc = self.active.left + u * (self.active.width - 1.0)
        yc = self.active.top + v * (self.active.height - 1.0)
        sx = 0 if self.capture_w == 1 else round(xc * (self.screen_w - 1) / (self.capture_w - 1))
        sy = 0 if self.capture_h == 1 else round(yc * (self.screen_h - 1) / (self.capture_h - 1))
        return (
            min(max(0, sx), self.screen_w - 1),
            min(max(0, sy), self.screen_h - 1),
        )

    def region_to_capture_box(
        self, region: list[int] | tuple[int, int, int, int]
    ) -> tuple[int, int, int, int]:
        """Convert half-open screenshot rect [x0, y0, x1, y1) to capture box [X0, Y0, X1, Y1)."""
        if len(region) != 4:
            raise CoordinateError(f"Region must have 4 integers [x0, y0, x1, y1], got {region!r}")
        for val in region:
            if isinstance(val, bool) or not isinstance(val, int):
                raise CoordinateError(f"Region bounds must be integers, got {region!r}")
        x0, y0, x1, y1 = region
        if not (0 <= x0 < x1 <= self.screen_w and 0 <= y0 < y1 <= self.screen_h):
            raise CoordinateError(
                f"Region {region} must satisfy 0 <= x0 < x1 <= {self.screen_w} and "
                f"0 <= y0 < y1 <= {self.screen_h}"
            )
        cx0 = max(0, math.floor(x0 * self.capture_w / self.screen_w))
        cy0 = max(0, math.floor(y0 * self.capture_h / self.screen_h))
        cx1 = min(self.capture_w, math.ceil(x1 * self.capture_w / self.screen_w))
        cy1 = min(self.capture_h, math.ceil(y1 * self.capture_h / self.screen_h))
        if cx1 <= cx0:
            cx1 = min(self.capture_w, cx0 + 1)
        if cy1 <= cy0:
            cy1 = min(self.capture_h, cy0 + 1)
        return cx0, cy0, cx1, cy1
