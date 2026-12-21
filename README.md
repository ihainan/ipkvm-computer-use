# ipkvm-computer-use

Hardware-level Computer Use for AI agents over `kvmd`-compatible IP-KVM devices (PiKVM and Python `kvmd`-based One-KVM). Nothing is installed on the controlled target machine.

## Overview

`ipkvm-computer-use` exposes a `kvmd` IP-KVM device as a deterministic Computer Use backend aligned with Anthropic's `computer_toolset_20260801` specification, paired with out-of-band hardware tools (BIOS/UEFI control, virtual media mounting, power control, OCR, and visual pointer calibration).

The shared `ActionEngine` drives three front ends:

- **CLI + Agent Skill (`ipkvm`)**: zero-daemon entry point for coding agents (Claude Code, Codex, Antigravity) with cross-process target state/locking and optional SSH jump-host forwarding for isolated KVM subnets.
- **Claude Toolset Executor (`ipkvm_cu.claude_executor`)**: executes `computer_toolset_20260801` `tool_use` blocks in order, validates `toolset_name == "computer"`, enforces visual token budgets, releases stuck inputs on batch failure, and returns compliant `tool_result` blocks.
- **MCP Server (`ipkvm-mcp`, optional)**: stdio Model Context Protocol server sharing the same engine and safety guard.

## Getting Started

Requires Python 3.11+ and `uv`.

```bash
uv sync --extra dev
uv run ruff check src tests
uv run pytest
```

Store credentials in a `0600` TOML file (never place secrets in shell history or committed files):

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

Run a read-only health check and capture a gridded screenshot into a private directory:

```bash
uv run ipkvm --config ~/.config/ipkvm-cu/target.toml check
uv run ipkvm --config ~/.config/ipkvm-cu/target.toml shot --grid -o ~/.local/state/ipkvm-cu/screen.png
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
