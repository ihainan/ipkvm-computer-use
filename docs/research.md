# Computer Use & IP-KVM Research Notes

Verification date: `2026-12-21`.
Each factual statement distinguishes its evidence tier: `[Official Spec]`, `[SDK Verified]`, `[Source Verified]`, `[Device Verified]`, or `[Community Implementation]`.

## 1. Anthropic Claude Computer Use

### Tool Version Evolution `[Official Spec]` / `[SDK Verified]`

Sources:
- Official documentation: `https://platform.claude.com/docs/en/agents-and-tools/tool-use/computer-use-tool`
- Local Anthropic Python SDK `2.3.0` (`types/computer_member_name.py`, 17 `types/computer_*_input.py`, `types/computer_toolset_20260801_param.py`, `types/tool_result_block_param.py`, `lib/tools/_toolsets/_runnable.py`, `_render.py`, `_computer_registry.py`)

| Version | Status | Key Contract Details |
| --- | --- | --- |
| `computer_20241022` | Deprecated beta | Single `computer` tool with 10 `action` values; required `display_width_px`/`display_height_px`. |
| `computer_20250124` | Legacy beta | Added `left_mouse_down`, `left_mouse_up`, `scroll`, `hold_key`, `wait`, `triple_click`, drag `start_coordinate`, click modifiers `text`. |
| `computer_20251124` | Legacy beta | Added `zoom` (`region: [x0, y0, x1, y1]`) behind `enable_zoom`. |
| `computer_toolset_20260801` | GA (no beta header) | Declares `{"type": "computer_toolset_20260801", "configs"?: ..., "cache_control"?: ...}` (no `name` or display dimensions); exposes 17 standalone member tools with `toolset_name: "computer"`; `zoom` enabled by default (`configs.zoom.enabled`); native multi-action batching per turn. |

Exact SDK `2.3.0` input contract highlights `[SDK Verified]`:
- `left_click_drag`: `start_coordinate` and `coordinate` are both **required**; `text` is optional.
- `left_mouse_down` and `left_mouse_up`: take **no parameters** (`{}`).
- `scroll`: uses `scroll_direction` (`up`/`down`/`left`/`right`) and `scroll_amount` (`int`), plus optional `coordinate` and `text`.
- `hold_key`: `text: str` and `duration: int`; `wait`: `duration: int`; `key`: `text: str` and optional `repeat: int` (default `1`).
- Every `tool_result` for a computer member must echo `toolset_name: "computer"` and match `tool_use_id`; error results must set `is_error: true` with non-empty text; non-computer custom tools (`kvm_*`) must **not** echo `toolset_name: "computer"`.
- `_render.py` reference format: `screenshot`/`zoom` return an image block; `cursor_position` returns `X=<x>,Y=<y>`; other actions return short text confirmation.
- `_computer_registry.py` explicitly requires host-side confirmation hooks for sensitive inputs (such as keyboard input when untrusted screen content is present).

### Visual Token Budget & Zoom Anchoring `[Official Spec]` / `[SDK Verified]`

- Computer Use tool screenshots are **not** auto-resized server-side; oversized images are rejected.
- Default profile for Claude Opus 4.7+ (`computer_toolset_20260801`): `max_long_edge = 2576`, `max_visual_tokens = 4784` where `tokens = ceil(W / 28) * ceil(H / 28)`. Older models require conservative profiles (e.g. `1568 px` long edge and `1.15 MP`).
- A continuous area formula alone is insufficient because ceiling-per-axis quantization can still exceed `max_visual_tokens` (e.g., `2560x1460` yields `4876 > 4784`, `2048x2048` yields `4900 > 4784`). Final integer dimensions must be verified and shrunk until both `max(W, H) <= max_long_edge` and `ceil(W / 28) * ceil(H / 28) <= max_visual_tokens` hold.
- `zoom` crops from the native capture frame using full-screen coordinates, upsamples within the same budget, and keeps all subsequent coordinates anchored in the **full screenshot coordinate space**.

## 2. OpenAI Computer Use (CUA) `[Official Spec]` / `[Source Verified]`

Sources: `https://developers.openai.com/api/docs/guides/tools-computer-use`, `https://github.com/openai/openai-cua-sample-app`

- GA `computer` tool in `/v1/responses` supports batched `actions[]` (`click`, `double_click`, `move`, multi-point `drag.path`, `scroll_x`/`scroll_y`, `type`, `keypress`, `wait`, `screenshot`).
- Introduces structured `pending_safety_checks` (`malicious_instructions`, `irrelevant_domain`, `sensitive_domain`) requiring human acknowledgement (`acknowledged_safety_checks`).
- Returns screenshots with `detail: "original"` to preserve coordinate alignment.

## 3. Community IP-KVM MCP Projects `[Community Implementation]`

| Project | Strengths | Gaps Addressed Here |
| --- | --- | --- |
| `KultivatorConsulting/pikvm_mcp_server` | Automatic CV pointer calibration | MCP-only daemon; no `zoom`/grid; no tile stability wait |
| `ki-sum/mcp-kvm` | Minimal adapter (`-32768..32767`) | No calibration, no `zoom`, no OCR, no MSD |
| `DustinTrap/kvm-pilot` | `frame_ref` anti-stale hash, read-only mode, confirm gates | Large 34-tool MCP footprint; no `zoom`/grid |
| `mantis5x5/kvm-automation` | File-backed screenshots, `confirm=true` ATX guard | No `zoom`, no calibration, no OCR |
| `rovingclimber/mcp-pikvm` | Region crop, local OCR, tiered tokens | Docker/MCP-only; no calibration or frame-stability check |

## 4. Compatibility Boundary: Python `kvmd` vs Rust One-KVM `[Device Verified]` / `[Source Verified]`

- **Supported in v1 (`kvmd` HTTP/REST backend)**: PiKVM and Python `kvmd`-based One-KVM firmware (verified directly on live device running `kvmd` + `ustreamer 6.40`).
  - Auth headers: `X-KVMD-User` / `X-KVMD-Passwd` (`kvmd/apps/kvmd/api/auth.py`).
  - Pointer range: `MouseRange.MIN = -32768`, `MouseRange.MAX = 32767`; wheel `MouseDelta` in `[-127, 127]` (`kvmd/mouse.py`).
  - Mouse buttons: `left`, `right`, `middle`, `up` (`BTN_BACK`), `down` (`BTN_FORWARD`).
  - Keyboard: 115 `WEB_TO_EVDEV` keys via `/api/hid/events/send_key`, `/api/hid/events/send_shortcut`, `/api/hid/print`, `/api/hid/reset` (`kvmd/apps/kvmd/api/hid.py`).
  - Capture & OCR: `/api/streamer`, `/api/streamer/snapshot` (`ocr=true`, `ocr_langs`, `ocr_left/top/right/bottom`), `/api/streamer/ocr` (`kvmd/apps/kvmd/api/streamer.py`).
  - Power & MSD: `/api/atx` (may be disabled on One-KVM boards using `/api/gpio/pulse?channel=<name>&wait=true`), `/api/msd`, `/api/msd/set_params`, `/api/msd/set_connected` (`ugpio.py`, `msd.py`).
- **Out of scope for v1 (future adapter)**: Rust `mofeng-git/One-KVM` `0.3.0` (`e5bab5f7ecd7aceab60345dcf40f742c345d087a`) uses different Axum routes (`/api/snapshot`, `/api/hid/status`, `/api/ws/hid`, `/api/atx/status`, `/api/msd/images/{id}/mount`) and is intentionally separated behind `KvmBackend` rather than conflated with `kvmd`.
