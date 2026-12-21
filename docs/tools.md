# Tool & CLI Reference

`ipkvm-computer-use` implements all 17 member tools of Anthropic's `computer_toolset_20260801` (verified against Anthropic Python SDK `2.3.0`) plus hardware out-of-band tools for `kvmd` IP-KVM targets.

## Standard Computer Use Tools (`computer_toolset_20260801`)

| Member Name | Claude Input Schema (`SDK 2.3.0`) | CLI Command | Notes |
| --- | --- | --- | --- |
| `screenshot` | `{}` | `ipkvm shot [-o PATH] [--grid]` | Respects `settle_ms`; enforces `fit_image_budget`; updates stored full-screen basis and `frame_ref`. |
| `zoom` | `region: [x0, y0, x1, y1]` | `ipkvm zoom X0 Y0 X1 Y1 [-o PATH] [--grid]` | Half-open `[x0, x1) x [y0, y1)` in full-screen screenshot pixels; crops native frame without altering full-screen basis. |
| `cursor_position` | `{}` | `ipkvm cursor-position` | Returns last commanded position mapped to screenshot pixels (`X=<x>,Y=<y>`) or an error if position is unknown. |
| `mouse_move` | `coordinate: [x, y]` | `ipkvm move X Y` | Absolute HID move (`-32768..32767`). |
| `left_click` | `coordinate?: [x, y]`, `text?: str` | `ipkvm click [X Y] [--mods MODS]` | Rejects out-of-bounds or letterbox coordinates; holds optional modifiers in `try/finally`. |
| `right_click` | `coordinate?: [x, y]`, `text?: str` | `ipkvm right-click [X Y] [--mods MODS]` | Right button. |
| `middle_click` | `coordinate?: [x, y]`, `text?: str` | `ipkvm middle-click [X Y] [--mods MODS]` | Middle button. |
| `double_click` | `coordinate?: [x, y]`, `text?: str` | `ipkvm double-click [X Y] [--mods MODS]` | Two left clicks `80 ms` apart. |
| `triple_click` | `coordinate?: [x, y]`, `text?: str` | `ipkvm triple-click [X Y] [--mods MODS]` | Three left clicks `80 ms` apart. |
| `left_click_drag` | `start_coordinate: [x, y]`, `coordinate: [x, y]`, `text?: str` | `ipkvm drag X0 Y0 X1 Y1 [--mods MODS]` | Both endpoints required and validated before starting; interpolated steps (`<= 50 px / 10 ms`). |
| `left_mouse_down` | `{}` | `ipkvm mouse-down` | Presses left button at current position; tracked in target state. |
| `left_mouse_up` | `{}` | `ipkvm mouse-up` | Releases left button; clears held state. |
| `scroll` | `scroll_direction: up\|down\|left\|right`, `scroll_amount: int`, `coordinate?: [x, y]`, `text?: str` | `ipkvm scroll DIR AMOUNT [X Y] [--mods MODS]` | Positive integer clicks chunked to `[-127, 127]` per wheel event. |
| `type` | `text: str` | `ipkvm type TEXT [--delay 0.02]` | Validates printable ASCII / US keymap characters up front; rejects unmappable text rather than dropping characters; redacted in logs. |
| `key` | `text: str`, `repeat?: int` | `ipkvm key COMBO [--repeat 1]` | `repeat` defaults to `1` (project cap `1..100`); maps X11/OpenAI key names to `kvmd` WebCodes. |
| `hold_key` | `text: str`, `duration: int` | `ipkvm hold-key COMBO DURATION` | Positive integer seconds (project cap `1..300`); releases keys in reverse order in `finally`. |
| `wait` | `duration: int` | `ipkvm wait DURATION` | Positive integer seconds (project cap `1..300`). |

## Hardware Out-of-Band Tools

| Tool Name | CLI Command | Policy Gate | Behaviour |
| --- | --- | --- | --- |
| `kvm_status` | `ipkvm check` | Read-only | Probes streamer, HID online/mode/LEDs, MSD, OCR langs, and ATX/GPIO power capability. |
| `kvm_ocr` | `ipkvm ocr [--langs eng,chi_sim] [--region X0 Y0 X1 Y1]` | Read-only | Verifies OCR capability and `text/plain` response; converts region to native pixels; never logs OCR text. |
| `kvm_wait_stable` | `ipkvm wait-stable [--timeout 30] [--wait-change]` | Read-only | Tile-based max diff detection with distinct frame verification. |
| `kvm_release_all` | `ipkvm release-all` | Write | Releases tracked held keys/buttons and calls `POST /api/hid/reset`; clears `input_dirty` flag. |
| `kvm_calibrate` | `ipkvm calibrate` | Write | Runs dual-cursor-safe 5-point + validation calibration; refuses to overwrite profile on failure. |
| `kvm_msd` | `ipkvm msd status \| mount IMAGE \| eject` | `allow_msd` + host confirm | State-checked read-only virtual media mount/eject; never deletes images. |
| `kvm_power` | `ipkvm power status \| short \| long \| reset` | `allow_power` + host confirm | Resolves ATX vs configured GPIO channel before execution; never auto-retries on timeout. |

## Claude API Toolset Integration

`ClaudeToolsetExecutor` handles turns containing `computer_toolset_20260801` blocks (and optional custom `kvm_*` tools):

- Verifies `tool_use.get("toolset_name") == "computer"` before dispatching computer member tools; custom `kvm_*` tools omit `toolset_name` in their `tool_result`.
- Executes computer actions sequentially; on first failure, releases any held inputs independently, returns `is_error: true` with non-empty text, and answers remaining computer calls in the same turn with:

```json
{
  "type": "tool_result",
  "tool_use_id": "toolu_skipped",
  "toolset_name": "computer",
  "is_error": true,
  "content": "Not executed: an earlier computer action in this turn failed."
}
```
