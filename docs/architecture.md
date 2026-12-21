# Architecture

## Components

```
+----------------------------- agent host -----------------------------+       +---- isolated LAN ----+       +---- target ----+
|                                                                      |       |                      |       |                |
|  CLI / Agent Skill (`ipkvm`)                                         |       |                      |       |                |
|  Claude Toolset Executor (`computer_toolset_20260801`)               |       |                      |       |                |
|  Optional MCP Server (`ipkvm-mcp`, stdio)                            |       |                      |       |                |
|                     |                                                |       |                      |       |                |
|                     v                                                |       |                      |       |                |
|               ActionEngine                                           |       |                      |       |                |
|         +-- TargetStateStore (flock + state.json + dirty tracking)   |       |                      |       |                |
|         +-- SafetyGuard (read-only, host policy, confirm hook)       |       |                      |       |                |
|         +-- CoordinateMapper (endpoint-aligned, strict bounds)       |       |                      |       |                |
|         +-- VisionEngine (budget resize, zoom, grid, tile-diff, cal) |       |                      |       |                |
|         +-- KeyMapper (X11 / OpenAI aliases -> kvmd WebCodes)        |       |                      |       |                |
|         +-- KvmdBackend (httpx + SNI-preserving SSH tunnel) ---------+--SSH--+--> kvmd IP-KVM ------+--USB--> HID + MSD      |
|                                                                      |       |    (HTTPS REST API)  |<-HDMI-- Display out    |
+----------------------------------------------------------------------+       +----------------------+       +----------------+
```

## Protocol & Device Compatibility

- v1 ships `KvmdBackend` for **Python `kvmd` HTTP/REST** devices (PiKVM and `kvmd`-based One-KVM).
- On first contact, `probe_capabilities()` queries read-only status endpoints (`/api/info`, `/api/streamer`, `/api/hid`, `/api/msd`, `/api/gpio`, `/api/atx`, `/api/streamer/ocr`). Write operations fail closed if the target does not match the `kvmd` contract or if HID is offline / not in absolute mode when absolute coordinates are requested.
- Rust One-KVM (`0.3.x`) uses incompatible REST/WS routes and is left for a dedicated future backend implementing `KvmBackend`.

## Visual Token Budget & Image Sizing

Every image returned by `screenshot` or `zoom` passes through the same deterministic sizing function `fit_image_budget(width, height, max_long_edge, max_visual_tokens, patch_size=28)`:

1. Compute initial candidate scale from `max_long_edge` and `sqrt((max_visual_tokens * patch_size^2) / (width * height))`, clamped to `<= 1.0`.
2. Round to integer dimensions `(ws, hs)` with `ws >= 1`, `hs >= 1`.
3. Iteratively verify `max(ws, hs) <= max_long_edge` and `ceil(ws / patch_size) * ceil(hs / patch_size) <= max_visual_tokens`; if exceeded (for example `2560x1460` or `2048x2048` due to ceiling quantization), step the scale down until strictly compliant.

## Coordinate Pipeline

Definitions:

- `(Wc, Hc)`: native capture frame dimensions.
- `(Ws, Hs)`: sent screenshot dimensions produced by `fit_image_budget`.
- `ActiveArea(left, top, width, height)`: valid capture sub-rectangle (`0 <= left < left + width <= Wc`, `0 <= top < top + height <= Hc`).

### Point Mapping (Endpoint-Aligned, Closed-Interval Pixels)

- Screenshot pixel indices live in `[0, Ws - 1]` x `[0, Hs - 1]`.
- Click, drag, and scroll actions **reject** coordinates outside screenshot bounds or outside `ActiveArea` (preventing silent misclicks when a target has letterbox borders). `mouse_move` rejects out-of-bounds screenshot coordinates by default.
- Exact forward mapping (handling `dimension == 1` as `0.0`):
  - `xc = x * (Wc - 1) / (Ws - 1)`
  - `u = (xc - left) / (width - 1)`
  - `hid_x = clamp(round(u * 65535) - 32768, -32768, 32767)`
- Exact inverse mapping:
  - `u = (hid_x + 32768) / 65535`
  - `xc = left + u * (width - 1)`
  - `x = clamp(round(xc * (Ws - 1) / (Wc - 1)), 0, Ws - 1)`

Both forward and inverse mappings keep floating-point precision internally and round only at the boundary.

### Rectangle Mapping (`zoom` and `ocr`)

Rectangles use **half-open intervals** `[x0, x1)` x `[y0, y1)` with `0 <= x0 < x1 <= Ws` and `0 <= y0 < y1 <= Hs`:

- Native crop bounds: `X0 = floor(x0 * Wc / Ws)`, `X1 = ceil(x1 * Wc / Ws)` (clamped to `[0, Wc]`, ensuring `X1 > X0`), and similarly for `Y0`, `Y1`.
- `zoom` crops from the **native** frame `(Wc, Hc)` (never from a downscaled or gridded image), optionally upsamples while respecting `fit_image_budget`, and **never** replaces the stored full-screen coordinate basis `(Ws, Hs)`.
- `ocr` always runs against the raw, ungridded native capture frame.

## Cross-Process Session State & Locking

Because CLI invocations run in separate short-lived processes, `TargetStateStore` stores per-target state under a `0700` directory (`~/.local/state/ipkvm-cu/<target_id>/`):

- `target.lock`: `fcntl.flock` exclusive lock serializing all actions against the same target across processes.
- `state.json` (`0600`, atomic rename): persists `(Wc, Hc)`, `(Ws, Hs)`, `frame_ref` (SHA-256 prefix of the latest full screenshot), `last_action_ts`, `cursor_hid` (estimated last commanded HID position, `null` when unknown), `held_keys`, `held_buttons`, `input_dirty` flag, and `calibration_version`.
- Optional `--expect-frame <frame_ref>` rejects input if the screen basis or calibration changed since the screenshot the agent inspected.

## Tile-Based Stability Detection

Full-screen mean absolute difference misses small localized UI changes (a `10x10` change on `1080p` changes global mean by only `~4.8e-5`). `VisionEngine` therefore divides frames into fixed tiles (default `32x32` px) and evaluates **maximum tile mean absolute difference** (`max_tile_diff` in `[0.0, 1.0]`):

- `wait-change`: polls frames until `max_tile_diff > change_threshold` (ignoring identical cached frame hashes).
- `wait-stable`: optionally waits for change first, then requires `stable_frames` consecutive distinct capture timestamps over at least `min_stable_ms` with `max_tile_diff <= stable_threshold`.

## Dual-Cursor-Safe Pointer Calibration

Diffing a single probe frame against a reference frame that still contains the old cursor blends both cursors into a midpoint centroid, yielding zero linear residual with 50% scale error. Calibration therefore eliminates the old cursor cleanly:

1. Capture reference frame `R0` with pointer parked at corner `(hid_min, hid_min)` and a second park frame `R1` at `(hid_max, hid_max)`.
2. For each probe point `P_i` (interior 15%/85% corners + center, plus an independent validation point), move to `P_i`, wait for a fresh frame `F_i`, and isolate pixels that differ from **both** `R0` and `R1` (removing both parked cursors and static background).
3. Find the largest connected foreground component in the intersection mask, use its top-left bounding corner (cursor hotspot for standard arrow pointers) as the observed pixel coordinate, and reject frames with zero/excessive motion (hidden cursor or animated background).
4. Fit `xc = a * hid_x + b` and `yc = c * hid_y + d` via least squares, validate positive slope, expected coverage bounds, training residual `<= max_residual_px`, and independent validation point error `<= max_residual_px`.
5. Only on full validation pass is the calibration profile saved (keyed by target, capture resolution, and HID mode). Failures never overwrite an existing valid profile.

## SSH Tunnel & TLS Verification

When `target.ssh_jump` is configured:

- Target URL remains `https://<real-kvm-host>[:port]`.
- `SshTunnel` validates jump-host syntax (no shell interpolation, argv list only), launches `ssh` with minimal sanitized environment (credentials are **not** inherited), `BatchMode=yes`, `ExitOnForwardFailure=yes`, `StrictHostKeyChecking=yes`, and `ConnectTimeout=10`, forwarding an ephemeral `127.0.0.1:<local_port>` to `<real-kvm-host>:<port>`.
- `httpx` connects to `127.0.0.1:<local_port>` with `trust_env=False` (preventing host HTTP proxies from hijacking loopback), `follow_redirects=False` (preventing cross-origin credential leaks), explicit `Host` header, and `extensions={"sni_hostname": real_kvm_host}` so TLS certificate verification and SNI still validate the real KVM identity.
- Only the tunnel process spawned by the current handle is terminated on close.

## Safety Model

| Control | Mechanism |
| --- | --- |
| Read-only enforcement | Enforced centrally inside `ActionEngine` and `KvmdBackend` for CLI, MCP, and Claude executor. |
| Trusted host authorization | Dangerous hardware actions (`power`, `msd` write) are disabled by default (`allow_power=false`, `allow_msd=false`); enabling requires host config/env policy **plus** an interactive confirmation hook (or explicit per-invocation host approval callback in programmatic APIs) — an untrusted model parameter alone cannot bypass host policy. |
| Stuck-input lifecycle | Held keys/buttons are tracked in `TargetStateStore`; single-action modifiers release in `finally`; Claude batch errors trigger independent cleanup of any held state before returning; failed release marks `input_dirty=true` and blocks further normal input until `release-all` succeeds. |
| Non-idempotent hardware ops | Power backend (`atx` vs `gpio`) is resolved strictly before execution from probed capabilities and explicit config; request timeouts return `unknown` status and **never** auto-retry or fail over across power backends. |
| Allowlist audit logging | Local JSONL audit log records only allowlisted metadata (timestamp, target, tool, status, error code, sanitized coordinate/key counts); `type` strings, single-char key payloads, OCR text, headers, and raw credentials are never written. |
