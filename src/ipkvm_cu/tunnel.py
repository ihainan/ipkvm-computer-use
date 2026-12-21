"""On-demand OpenSSH local port forwarding for isolated IP-KVM networks."""

from __future__ import annotations

import contextlib
import os
import re
import socket
import subprocess
import tempfile
import time
from typing import Any

from .errors import ConfigError, ProtocolError

_SAFE_ENV_KEYS = ("PATH", "HOME", "USER", "LOGNAME", "SSH_AUTH_SOCK", "LANG", "LC_ALL")
_HOST_RE = re.compile(r"^[A-Za-z0-9._-]+$")


def parse_ssh_jump(spec: str) -> tuple[str | None, str, int | None]:
    """Parse '[user@]host[:port]' safely without allowing OpenSSH option injection."""
    s = spec.strip()
    if not s or s.startswith("-"):
        raise ConfigError(f"Invalid ssh_jump specification: {spec!r}")
    user: str | None = None
    rest = s
    if "@" in rest:
        user, rest = rest.split("@", 1)
        if not user or user.startswith("-") or not _HOST_RE.match(user):
            raise ConfigError(f"Invalid SSH user in ssh_jump: {spec!r}")
    port: int | None = None
    if ":" in rest:
        host, port_s = rest.rsplit(":", 1)
        if not port_s.isdigit():
            raise ConfigError(f"Invalid SSH port in ssh_jump: {spec!r}")
        port = int(port_s)
        if not (1 <= port <= 65535):
            raise ConfigError(f"SSH port out of range in ssh_jump: {port}")
    else:
        host = rest
    if not host or host.startswith("-") or not _HOST_RE.match(host):
        raise ConfigError(f"Invalid SSH host in ssh_jump: {spec!r}")
    return user, host, port


def _pick_free_local_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def _sanitized_env() -> dict[str, str]:
    return {k: v for k, v in os.environ.items() if k in _SAFE_ENV_KEYS}


class SshTunnel:
    """Manages an isolated, process-owned OpenSSH -L forward without shell interpolation."""

    def __init__(
        self,
        ssh_jump: str,
        remote_host: str,
        remote_port: int,
        *,
        known_hosts: str | None = None,
        host_key_alias: str | None = None,
        connect_timeout_s: int = 10,
    ) -> None:
        self.user, self.jump_host, self.jump_port = parse_ssh_jump(ssh_jump)
        if not remote_host or remote_host.startswith("-"):
            raise ConfigError(f"Invalid remote host for SSH tunnel: {remote_host!r}")
        if not (1 <= remote_port <= 65535):
            raise ConfigError(f"Invalid remote port for SSH tunnel: {remote_port}")
        self.remote_host = remote_host
        self.remote_port = remote_port
        self.known_hosts = known_hosts
        self.host_key_alias = host_key_alias
        self.connect_timeout_s = max(1, int(connect_timeout_s))
        self._proc: subprocess.Popen[bytes] | None = None
        self.local_port: int | None = None

    def start(self, *, retries: int = 3) -> int:
        if self._proc is not None and self._proc.poll() is None and self.local_port is not None:
            return self.local_port

        last_err = ""
        for _ in range(max(1, retries)):
            port = _pick_free_local_port()
            cmd = [
                "ssh",
                "-N",
                "-T",
                "-o",
                "BatchMode=yes",
                "-o",
                "ExitOnForwardFailure=yes",
                "-o",
                "StrictHostKeyChecking=yes",
                "-o",
                f"ConnectTimeout={self.connect_timeout_s}",
                "-o",
                "ServerAliveInterval=15",
                "-o",
                "ServerAliveCountMax=3",
                "-o",
                "ControlMaster=no",
                "-o",
                "ControlPath=none",
            ]
            if self.known_hosts:
                cmd.extend(["-o", f"UserKnownHostsFile={self.known_hosts}"])
            if self.host_key_alias:
                cmd.extend(["-o", f"HostKeyAlias={self.host_key_alias}"])
            if self.jump_port is not None:
                cmd.extend(["-p", str(self.jump_port)])
            cmd.extend(["-L", f"127.0.0.1:{port}:{self.remote_host}:{self.remote_port}"])
            dest = f"{self.user}@{self.jump_host}" if self.user else self.jump_host
            cmd.extend(["--", dest])

            stderr_file = tempfile.TemporaryFile()
            try:
                proc = subprocess.Popen(
                    cmd,
                    stdin=subprocess.DEVNULL,
                    stdout=subprocess.DEVNULL,
                    stderr=stderr_file,
                    env=_sanitized_env(),
                    start_new_session=True,
                )
            except Exception:
                stderr_file.close()
                raise
            deadline = time.monotonic() + self.connect_timeout_s + 2.0
            ready = False
            while time.monotonic() < deadline:
                if proc.poll() is not None:
                    break
                try:
                    with socket.create_connection(("127.0.0.1", port), timeout=0.25):
                        ready = True
                        break
                except OSError:
                    time.sleep(0.05)

            if ready and proc.poll() is None:
                stderr_file.close()
                self._proc = proc
                self.local_port = port
                return port

            # Failed to establish; collect bounded stderr and clean up
            if proc.poll() is None:
                proc.terminate()
                try:
                    proc.wait(timeout=2.0)
                except subprocess.TimeoutExpired:
                    proc.kill()
                    proc.wait(timeout=2.0)
            stderr_text = ""
            try:
                stderr_file.seek(0)
                stderr_text = stderr_file.read(512).decode("utf-8", errors="replace").strip()
            except Exception:
                pass
            finally:
                with contextlib.suppress(OSError):
                    stderr_file.close()
            last_err = stderr_text or f"ssh exited with code {proc.returncode}"

        raise ProtocolError(
            f"Failed to establish SSH tunnel via {self.jump_host}: {last_err}",
            code="ssh_tunnel_failed",
        )

    def close(self) -> None:
        proc = self._proc
        self._proc = None
        self.local_port = None
        if proc is None:
            return
        if proc.poll() is None:
            proc.terminate()
            try:
                proc.wait(timeout=3.0)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait(timeout=2.0)
        if proc.stderr is not None:
            try:
                proc.stderr.close()
            except Exception:
                pass

    def __enter__(self) -> SshTunnel:
        self.start()
        return self

    def __exit__(self, *_: Any) -> None:
        self.close()
