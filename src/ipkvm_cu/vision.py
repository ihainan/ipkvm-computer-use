"""Vision processing: budget resizing, zoom, coordinate grids, tile diff, and calibration."""

from __future__ import annotations

import hashlib
import io
import time
from collections import deque
from dataclasses import dataclass

from PIL import Image, ImageChops, ImageDraw, ImageFont

from .backends.base import KvmBackend
from .coords import HID_MAX, HID_MIN, ActiveArea, CoordinateMapper, fit_image_budget
from .errors import CalibrationError, CoordinateError


def decode_image(raw: bytes) -> Image.Image:
    with Image.open(io.BytesIO(raw)) as im:
        return im.convert("RGB")


def encode_image(img: Image.Image, *, fmt: str = "png", jpeg_quality: int = 85) -> bytes:
    buf = io.BytesIO()
    if fmt == "jpeg":
        img.convert("RGB").save(buf, format="JPEG", quality=jpeg_quality)
    else:
        img.save(buf, format="PNG", optimize=True)
    return buf.getvalue()


def frame_hash(raw: bytes) -> str:
    return hashlib.sha256(raw).hexdigest()[:12]


def resize_for_budget(
    img: Image.Image,
    *,
    max_long_edge: int = 2576,
    max_visual_tokens: int = 4784,
    patch_size: int = 28,
    allow_upscale: bool = False,
) -> Image.Image:
    w, h = img.size
    tw, th = fit_image_budget(
        w,
        h,
        max_long_edge=max_long_edge,
        max_visual_tokens=max_visual_tokens,
        patch_size=patch_size,
        allow_upscale=allow_upscale,
    )
    if (tw, th) == (w, h):
        return img.copy()
    return img.resize((tw, th), Image.Resampling.LANCZOS)


def draw_grid(
    img: Image.Image,
    *,
    full_origin: tuple[int, int] = (0, 0),
    full_span: tuple[int, int] | None = None,
    step: int | None = None,
) -> Image.Image:
    """Overlay a readable coordinate grid whose labels always show full-screen pixel coordinates."""
    w, h = img.size
    ox, oy = full_origin
    span_w, span_h = full_span if full_span is not None else (w, h)
    if span_w <= 0 or span_h <= 0:
        raise CoordinateError(f"Invalid full_span: {(span_w, span_h)}")

    if step is None:
        max_span = max(span_w, span_h)
        if max_span <= 240:
            step = 25
        elif max_span <= 600:
            step = 50
        elif max_span <= 1400:
            step = 100
        else:
            step = 200

    base = img.convert("RGBA")
    overlay = Image.new("RGBA", (w, h), (0, 0, 0, 0))
    draw = ImageDraw.Draw(overlay)
    font = ImageFont.load_default()

    line_color = (0, 220, 255, 110)
    bg_color = (0, 0, 0, 175)
    txt_color = (255, 255, 255, 235)

    first_x = ((ox + step - 1) // step) * step
    for fx in range(first_x, ox + span_w, step):
        px = round((fx - ox) * w / span_w)
        if 0 <= px < w:
            draw.line([(px, 0), (px, h - 1)], fill=line_color, width=1)
            label = str(fx)
            bbox = draw.textbbox((0, 0), label, font=font)
            tw, th = bbox[2] - bbox[0], bbox[3] - bbox[1]
            lx = min(max(0, px + 2), max(0, w - tw - 4))
            draw.rectangle([lx, 2, lx + tw + 4, 2 + th + 4], fill=bg_color)
            draw.text((lx + 2, 4), label, fill=txt_color, font=font)

    first_y = ((oy + step - 1) // step) * step
    for fy in range(first_y, oy + span_h, step):
        py = round((fy - oy) * h / span_h)
        if 0 <= py < h:
            draw.line([(0, py), (w - 1, py)], fill=line_color, width=1)
            label = str(fy)
            bbox = draw.textbbox((0, 0), label, font=font)
            tw, th = bbox[2] - bbox[0], bbox[3] - bbox[1]
            ly = min(max(0, py + 2), max(0, h - th - 4))
            draw.rectangle([2, ly, 2 + tw + 4, ly + th + 4], fill=bg_color)
            draw.text((4, ly + 2), label, fill=txt_color, font=font)

    return Image.alpha_composite(base, overlay).convert("RGB")


def crop_zoom(
    native_img: Image.Image,
    mapper: CoordinateMapper,
    region: list[int] | tuple[int, int, int, int],
    *,
    max_long_edge: int = 2576,
    max_visual_tokens: int = 4784,
    patch_size: int = 28,
    max_upscale_factor: float = 4.0,
    grid: bool = False,
) -> tuple[Image.Image, tuple[int, int, int, int]]:
    """Crop full-screen region from native frame, upscale within budget, keep full-screen labels."""
    box = mapper.region_to_capture_box(region)
    cropped = native_img.crop(box)
    cw, ch = cropped.size
    target_long = min(max_long_edge, max(1, round(max(cw, ch) * max_upscale_factor)))
    out = resize_for_budget(
        cropped,
        max_long_edge=target_long,
        max_visual_tokens=max_visual_tokens,
        patch_size=patch_size,
        allow_upscale=True,
    )
    if grid:
        x0, y0, x1, y1 = region
        out = draw_grid(out, full_origin=(x0, y0), full_span=(x1 - x0, y1 - y0))
    return out, box


def max_tile_diff(img_a: Image.Image, img_b: Image.Image, *, tile_size: int = 32) -> float:
    """Compute max normalized per-tile RGB diff across overlapping tiles in [0, 1].

    Uses per-pixel max channel difference (catching isoluminant color changes) and 50% tile
    overlap (catching small localized patches that straddle tile boundaries).
    """
    if img_a.size != img_b.size:
        return 1.0
    diff_rgb = ImageChops.difference(img_a.convert("RGB"), img_b.convert("RGB"))
    r, g, b = diff_rgb.split()
    max_ch = ImageChops.lighter(ImageChops.lighter(r, g), b)
    w, h = max_ch.size
    raw = max_ch.tobytes()

    step = max(1, tile_size // 2)
    max_val = 0.0
    for ty in range(0, h, step):
        y_end = min(h, ty + tile_size)
        for tx in range(0, w, step):
            x_end = min(w, tx + tile_size)
            tile_sum = 0
            count = (y_end - ty) * (x_end - tx)
            for row in range(ty, y_end):
                off = row * w
                tile_sum += sum(raw[off + tx : off + x_end])
            mean_norm = tile_sum / (count * 255.0)
            if mean_norm > max_val:
                max_val = mean_norm
    return max_val


def _find_largest_component_hotspot(
    ref0_l: Image.Image,
    ref1_l: Image.Image,
    probe_l: Image.Image,
    *,
    pixel_threshold: int = 22,
    min_pixels: int = 4,
    max_pixels: int = 4000,
) -> tuple[float, float, int]:
    """Isolate newly appeared cursor by intersecting diffs against both parked reference frames."""
    w, h = probe_l.size
    d0 = ImageChops.difference(probe_l, ref0_l).tobytes()
    d1 = ImageChops.difference(probe_l, ref1_l).tobytes()

    limit_total = max_pixels * 4
    mask = bytearray(w * h)
    changed_indices: list[int] = []
    for idx in range(w * h):
        if d0[idx] >= pixel_threshold and d1[idx] >= pixel_threshold:
            mask[idx] = 1
            changed_indices.append(idx)
            if len(changed_indices) > limit_total:
                raise CalibrationError(
                    f"Too much screen motion (>{limit_total} pixels) during calibration; "
                    "pause animated windows and retry"
                )

    if len(changed_indices) < min_pixels:
        raise CalibrationError(
            "Cursor not detected in probe frame (cursor may be hidden or mouse mode is relative)"
        )

    visited = bytearray(w * h)
    best_comp: list[tuple[int, int]] = []

    for start in changed_indices:
        if visited[start]:
            continue
        q: deque[int] = deque([start])
        visited[start] = 1
        comp: list[tuple[int, int]] = []
        while q:
            cur = q.popleft()
            cy, cx = divmod(cur, w)
            comp.append((cx, cy))
            for nx, ny in ((cx - 1, cy), (cx + 1, cy), (cx, cy - 1), (cx, cy + 1)):
                if 0 <= nx < w and 0 <= ny < h:
                    nidx = ny * w + nx
                    if mask[nidx] and not visited[nidx]:
                        visited[nidx] = 1
                        q.append(nidx)
        if len(comp) > len(best_comp):
            best_comp = comp

    if len(best_comp) < min_pixels or len(best_comp) > max_pixels:
        raise CalibrationError(
            f"Unexpected cursor component size ({len(best_comp)} px); cannot locate hotspot"
        )

    min_x = min(px for px, _ in best_comp)
    min_y = min(py for _, py in best_comp)
    return float(min_x), float(min_y), len(best_comp)


def _fit_line(xs: list[float], ys: list[float]) -> tuple[float, float]:
    n = len(xs)
    mx = sum(xs) / n
    my = sum(ys) / n
    denom = sum((x - mx) ** 2 for x in xs)
    if denom <= 1e-12:
        raise CalibrationError("Degenerate probe coordinates during linear fit")
    slope = sum((x - mx) * (y - my) for x, y in zip(xs, ys, strict=True)) / denom
    intercept = my - slope * mx
    return slope, intercept


def _snap_edge_quantization(
    left: float,
    top: float,
    width: float,
    height: float,
    cap_w: int,
    cap_h: int,
    tol_px: float,
) -> ActiveArea:
    """Round fitted display edges to integer capture pixels and clamp minor extrapolation."""
    right = left + width
    bottom = top + height

    r_left = float(round(left))
    r_top = float(round(top))
    r_right = float(round(right))
    r_bottom = float(round(bottom))

    # If constant hotspot offset shifts the box slightly past right/bottom edge, shift back
    # instead of shrinking active width/height.
    if cap_w < r_right <= cap_w + tol_px:
        shift_x = r_right - float(cap_w)
        r_right = float(cap_w)
        r_left = max(0.0, r_left - shift_x)
    if cap_h < r_bottom <= cap_h + tol_px:
        shift_y = r_bottom - float(cap_h)
        r_bottom = float(cap_h)
        r_top = max(0.0, r_top - shift_y)

    # Clamp small outward extrapolation caused by probe quantization (e.g. -0.4 -> 0)
    if -tol_px <= r_left < 0.0:
        r_left = 0.0
    if -tol_px <= r_top < 0.0:
        r_top = 0.0

    return ActiveArea(left=r_left, top=r_top, width=r_right - r_left, height=r_bottom - r_top)


@dataclass(frozen=True)
class CalibrationResult:
    active_area: ActiveArea
    residual_px: float
    validation_error_px: float
    capture_size: tuple[int, int]
    probe_count: int
    final_hid: tuple[int, int]


def calibrate_pointer(
    backend: KvmBackend,
    *,
    settle_s: float = 0.25,
    max_residual_px: float = 3.0,
) -> CalibrationResult:
    """Dual-parked-reference visual calibration with independent hold-out validation."""
    backend.move_abs(HID_MIN, HID_MIN)
    time.sleep(settle_s)
    r0 = decode_image(backend.snapshot().data).convert("L")
    cap_w, cap_h = r0.size

    backend.move_abs(HID_MAX, HID_MAX)
    time.sleep(settle_s)
    r1 = decode_image(backend.snapshot().data).convert("L")
    if r1.size != (cap_w, cap_h):
        raise CalibrationError("Capture resolution changed during calibration")

    def hid_from_norm(u: float, v: float) -> tuple[int, int]:
        return (
            round(u * (HID_MAX - HID_MIN)) + HID_MIN,
            round(v * (HID_MAX - HID_MIN)) + HID_MIN,
        )

    # De-phased probe grid avoids systematic rounding resonance on even resolutions
    train_norms = [
        (0.11, 0.13),
        (0.37, 0.17),
        (0.67, 0.11),
        (0.89, 0.19),
        (0.13, 0.53),
        (0.51, 0.47),
        (0.87, 0.57),
        (0.17, 0.87),
        (0.43, 0.91),
        (0.71, 0.83),
        (0.91, 0.89),
    ]
    val_norm = (0.33, 0.67)

    us: list[float] = []
    vs: list[float] = []
    obs_x: list[float] = []
    obs_y: list[float] = []

    for u, v in train_norms:
        hx, hy = hid_from_norm(u, v)
        backend.move_abs(hx, hy)
        time.sleep(settle_s)
        frame = decode_image(backend.snapshot().data).convert("L")
        if frame.size != (cap_w, cap_h):
            raise CalibrationError("Capture resolution changed during calibration probes")
        px, py, _ = _find_largest_component_hotspot(r0, r1, frame)
        us.append(u)
        vs.append(v)
        obs_x.append(px)
        obs_y.append(py)

    slope_x, left = _fit_line(us, obs_x)
    slope_y, top = _fit_line(vs, obs_y)

    if slope_x <= cap_w * 0.25 or slope_y <= cap_h * 0.25:
        raise CalibrationError(
            f"Fitted active span too small or inverted: dx={slope_x:.1f}, dy={slope_y:.1f}"
        )

    raw_width = slope_x + 1.0
    raw_height = slope_y + 1.0
    active = _snap_edge_quantization(
        left,
        top,
        raw_width,
        raw_height,
        cap_w,
        cap_h,
        tol_px=max_residual_px,
    )
    active.validate(cap_w, cap_h)

    eff_slope_x = active.width - 1.0
    eff_slope_y = active.height - 1.0
    train_errs = [
        ((active.left + u * eff_slope_x - ox) ** 2 + (active.top + v * eff_slope_y - oy) ** 2)
        ** 0.5
        for u, v, ox, oy in zip(us, vs, obs_x, obs_y, strict=True)
    ]
    max_train_err = max(train_errs)
    if max_train_err > max_residual_px:
        raise CalibrationError(
            f"Calibration residual {max_train_err:.2f} px exceeds limit {max_residual_px:.2f} px"
        )

    # Independent validation point not used in regression
    vhx, vhy = hid_from_norm(*val_norm)
    backend.move_abs(vhx, vhy)
    time.sleep(settle_s)
    vframe = decode_image(backend.snapshot().data).convert("L")
    if vframe.size != (cap_w, cap_h):
        raise CalibrationError("Capture resolution changed during calibration validation probe")
    vpx, vpy, _ = _find_largest_component_hotspot(r0, r1, vframe)
    pred_vx = active.left + val_norm[0] * eff_slope_x
    pred_vy = active.top + val_norm[1] * eff_slope_y
    val_err = ((pred_vx - vpx) ** 2 + (pred_vy - vpy) ** 2) ** 0.5
    if val_err > max_residual_px:
        raise CalibrationError(
            f"Calibration validation error {val_err:.2f} px exceeds limit {max_residual_px:.2f} px"
        )

    return CalibrationResult(
        active_area=active,
        residual_px=round(max_train_err, 3),
        validation_error_px=round(val_err, 3),
        capture_size=(cap_w, cap_h),
        probe_count=len(train_norms) + 1,
        final_hid=(vhx, vhy),
    )
