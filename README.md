# ipkvm-computer-use

[![CI](https://github.com/ihainan/ipkvm-computer-use/actions/workflows/ci.yml/badge.svg)](https://github.com/ihainan/ipkvm-computer-use/actions/workflows/ci.yml)
[![Python 3.11+](https://img.shields.io/badge/python-3.11%2B-3776ab?logo=python&logoColor=white)](https://www.python.org/)
[![License: MIT](https://img.shields.io/badge/license-MIT-0d9488)](LICENSE)
[![Claude Toolset](https://img.shields.io/badge/Claude-computer__toolset__20260801-2563eb)](docs/tools.md)

Hardware-level Computer Use for AI agents over `kvmd`-compatible IP-KVM devices (PiKVM and Python `kvmd`-based One-KVM). Zero software is installed on the controlled machine, enabling full automation across BIOS/UEFI, OS installers, login screens, and air-gapped desktops.

## Architecture

![ipkvm-computer-use Architecture](docs/assets/architecture.svg)

A single `ActionEngine` powers three interchangeable front ends over the same coordinate math, cross-process lock/WAL state store, and safety guard:

| Interface | Entry Point | Best For | Key Capabilities |
| --- | --- | --- | --- |
| **CLI + Agent Skill** | `ipkvm` (`skills/ipkvm-computer-use/SKILL.md`) | Claude Code, Codex, Antigravity | Zero daemon, persistent cross-process locks, optional SSH jump forwarding |
| **Claude Toolset Executor** | `ipkvm_cu.claude_executor` | Anthropic API agents | Executes all 17 `computer_toolset_20260801` members, fail-fast batch cleanup |
| **MCP Server** *(optional)* | `ipkvm-mcp` (`mcp>=1.0,<2.0`) | MCP-native desktop clients | Stdio transport returning native `ImageContent` screenshots |

## Visual Coordinate Pipeline

Every coordinate reported on a screenshot or zoomed crop maps deterministically to the target's USB HID absolute range `[-32768, 32767]` using endpoint-aligned `W - 1` / `H - 1` math, active-area letterbox calibration, and tile-diff stability checks.

![Visual Precision Pipeline](docs/assets/vision-pipeline.png)

Key properties verified against live `kvmd` hardware:

- **Token-budget sizing**: enforces `max_long_edge <= 2576` and `ceil(W/28) * ceil(H/28) <= 4784` visual tokens via exact discrete binary search.
- **Coordinate-preserving zoom**: `ipkvm zoom x0 y0 x1 y1 --grid` upscales small UI controls while keeping grid tick labels in full-screen pixel coordinates.
- **Dual-cursor-safe calibration**: de-phased 11-point probes detect letterbox/pillarbox margins even when the target OS shows a cursor or sits in BIOS/UEFI.
- **Fail-safe input & power gates**: cross-process `flock` + WAL recovery releases stuck buttons/keys after crashes; power and virtual-media actions require explicit host-side policy opt-in (`allow_power`, `allow_msd`).

## Getting Started

Requires Python 3.11+ and `uv`.

Install the CLI globally and add the Agent Skill (for Claude Code, Codex, Antigravity, etc.):

```bash
uv tool install git+https://github.com/ihainan/ipkvm-computer-use
npx skills add ihainan/ipkvm-computer-use --skill ipkvm-computer-use
```

To include the optional MCP stdio server (`ipkvm-mcp`), install with the `mcp` extra:

```bash
uv tool install "ipkvm-computer-use[mcp] @ git+https://github.com/ihainan/ipkvm-computer-use"
```

For local development and tests:

```bash
uv sync --extra dev
uv run ruff check src tests
uv run pytest
```

Store credentials in a `0600` TOML file outside any Git repository:

```toml
# ~/.config/ipkvm-cu/target.toml (chmod 600)
[target]
name = "lab-desktop"
base_url = "https://192.168.188.13"
username = "admin"
password = "change-me"
# Prefer a custom CA bundle; set allow_insecure_tls = true only for self-signed lab setups
ca_cert = "/path/to/kvmd-ca.pem"
# Optional: reach an isolated private KVM subnet through an SSH jump host
ssh_jump = "user@jump-host"

[safety]
read_only = false
allow_power = false
allow_msd = false
```

Run a read-only health check, capture a gridded screenshot, and inspect a tight region:

```bash
ipkvm -c ~/.config/ipkvm-cu/target.toml check
ipkvm -c ~/.config/ipkvm-cu/target.toml shot --grid -o ~/.local/state/ipkvm-cu/screen.png
ipkvm -c ~/.config/ipkvm-cu/target.toml zoom 1160 810 1560 970 --grid -o ~/.local/state/ipkvm-cu/zoom.png
```

## Configuration

| TOML Key | Env Override | Default | Description |
| --- | --- | --- | --- |
| `target.name` | `IPKVM_TARGET_NAME` | `"default"` | Logical target ID used for state, lock, calibration, and audit files |
| `target.base_url` | `IPKVM_BASE_URL` | required | `https://` base URL of the `kvmd` server |
| `target.username` | `IPKVM_USERNAME` | required | `kvmd` username (`X-KVMD-User`) |
| `target.password` | `IPKVM_PASSWORD` | required | `kvmd` password (`X-KVMD-Passwd`) |
| `target.ca_cert` | `IPKVM_CA_CERT` | unset | Path to PEM CA certificate bundle for TLS verification |
| `target.allow_insecure_tls` | `IPKVM_ALLOW_INSECURE_TLS` | `false` | Explicitly allow unverified TLS certificates (lab use only) |
| `target.ssh_jump` | `IPKVM_SSH_JUMP` | unset | Optional SSH jump target (`[user@]host[:port]`) |
| `safety.read_only` | `IPKVM_READ_ONLY` | `false` | Enforce read-only mode across CLI, MCP, and Claude executor |
| `safety.allow_power` | `IPKVM_ALLOW_POWER` | `false` | Host-side policy gate required before power actions can execute |
| `safety.allow_msd` | `IPKVM_ALLOW_MSD` | `false` | Host-side policy gate required before MSD mount/eject can execute |
| `vision.max_long_edge` | `IPKVM_MAX_LONG_EDGE` | `2576` | Maximum screenshot long edge in pixels |
| `vision.max_visual_tokens` | `IPKVM_MAX_VISUAL_TOKENS` | `4784` | Maximum `ceil(W/28) * ceil(H/28)` visual token budget |
| `timing.settle_ms` | `IPKVM_SETTLE_MS` | `300` | Delay after input before a screenshot counts as fresh |

## Documentation

- [docs/architecture.md](docs/architecture.md): system architecture, exact coordinate math, dual-cursor-safe calibration, tile-based stability detection, SSH TLS tunneling, and safety model
- [docs/tools.md](docs/tools.md): `computer_toolset_20260801` contract, hardware tools, and CLI usage
- [docs/research.md](docs/research.md): primary-source research comparing Anthropic SDK 2.3.0, OpenAI CUA, community PiKVM MCP servers, and `kvmd` vs Rust One-KVM APIs
- [skills/ipkvm-computer-use/SKILL.md](skills/ipkvm-computer-use/SKILL.md): Agent Skill definition
