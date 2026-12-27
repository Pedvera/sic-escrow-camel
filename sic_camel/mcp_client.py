"""Minimal, dependency-free stdio MCP client for the published ``sic-escrow-mcp`` server.

The SIC MCP server speaks JSON-RPC 2.0 over stdin/stdout (newline-delimited JSON).
This client spawns ``npx -y sic-escrow-mcp@0.1.0`` (or ``$SIC_MCP_COMMAND``), performs the
initialize handshake, and exposes ``list_tools`` / ``call_tool``. Private keys are only
passed to the MCP server through its environment and are redacted from every error path.
"""

from __future__ import annotations

import json
import os
import queue
import re
import shlex
import subprocess
import threading
import time
from typing import Any

DEFAULT_PACKAGE = "sic-escrow-mcp@0.1.0"
PRIVATE_KEY_RE = re.compile(r"0x[0-9a-fA-F]{64}")
REDACTED = "[redacted]"


class SicMcpError(RuntimeError):
    """Transport or protocol error talking to the SIC MCP server."""


class SicToolError(SicMcpError):
    """The SIC MCP server returned an error result (revert, validation, policy)."""


def redact_secrets(text: Any, secrets: list[str] | tuple[str, ...] = ()) -> str:
    """Remove private keys / 64-hex secrets and known secret values from text."""
    if not isinstance(text, str):
        text = str(text)
    out = text
    for secret in secrets:
        if secret and len(secret) >= 8:
            out = out.replace(secret, REDACTED)
    return PRIVATE_KEY_RE.sub("0x" + REDACTED, out)


def default_mcp_command(package: str | None = None) -> list[str]:
    """Command that starts the SIC MCP server over stdio."""
    override = os.environ.get("SIC_MCP_COMMAND", "").strip()
    if override:
        return shlex.split(override, posix=(os.name != "nt"))
    pkg = package or os.environ.get("SIC_MCP_PACKAGE", DEFAULT_PACKAGE)
    pkg = pkg.strip() or DEFAULT_PACKAGE
    if os.name == "nt":
        # npx on Windows is a .cmd shim; cmd /c resolves and runs it without shell=True.
        return ["cmd", "/c", "npx", "-y", pkg]
    return ["npx", "-y", pkg]


class StdioMcpClient:
    """Small synchronous MCP client for a single stdio server process."""

    def __init__(
        self,
        *,
        env: dict[str, str] | None = None,
        command: list[str] | None = None,
        timeout: float = 90.0,
        package: str | None = None,
    ) -> None:
        self.env = {str(k): str(v) for k, v in (env if env is not None else os.environ).items() if v is not None}
        self.command = list(command) if command else default_mcp_command(package)
        self.timeout = float(timeout)
        self._proc: subprocess.Popen[str] | None = None
        self._queue: "queue.Queue[dict[str, Any] | None]" = queue.Queue()
        self._stderr: list[str] = []
        self._next_id = 0
        self._lock = threading.Lock()
        self._initialized = False
        self._closed = False
        self.server_info: dict[str, Any] = {}
        self._secrets = [v for k, v in self.env.items() if k == "SIC_PRIVATE_KEY" and v]

    # ------------------------------------------------------------------ lifecycle
    def start(self) -> "StdioMcpClient":
        if self._proc is not None:
            return self
        try:
            self._proc = subprocess.Popen(
                self.command,
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                encoding="utf-8",
                errors="replace",
                bufsize=1,
                env=self.env,
            )
        except FileNotFoundError as exc:
            raise SicMcpError(f"Could not start SIC MCP command {self.command!r}: {exc}") from exc
        threading.Thread(target=self._read_stdout, daemon=True).start()
        threading.Thread(target=self._read_stderr, daemon=True).start()
        return self

    def _read_stdout(self) -> None:
        assert self._proc is not None and self._proc.stdout is not None
        try:
            for raw in self._proc.stdout:
                line = raw.strip()
                if not line:
                    continue
                try:
                    msg = json.loads(line)
                except json.JSONDecodeError:
                    # Some launchers print banners to stdout; ignore non-JSON lines.
                    continue
                if isinstance(msg, dict):
                    self._queue.put(msg)
        finally:
            self._queue.put(None)

    def _read_stderr(self) -> None:
        assert self._proc is not None and self._proc.stderr is not None
        try:
            for raw in self._proc.stderr:
                line = raw.rstrip()
                if line:
                    self._stderr.append(redact_secrets(line, self._secrets))
                    del self._stderr[:-20]
        except Exception:
            pass

    def _stderr_tail(self) -> str:
        return " | ".join(self._stderr[-4:]) if self._stderr else ""

    def _failure(self, message: str) -> SicMcpError:
        tail = self._stderr_tail()
        full = f"{message}: {tail}" if tail else message
        return SicMcpError(redact_secrets(full, self._secrets))

    # ------------------------------------------------------------------ JSON-RPC
    def _write(self, message: dict[str, Any]) -> None:
        if self._proc is None or self._proc.stdin is None:
            raise SicMcpError("MCP client is not started")
        try:
            self._proc.stdin.write(json.dumps(message) + "\n")
            self._proc.stdin.flush()
        except (BrokenPipeError, OSError) as exc:
            raise self._failure(f"MCP server stdin closed ({exc})") from exc

    def notify(self, method: str, params: dict[str, Any] | None = None) -> None:
        msg: dict[str, Any] = {"jsonrpc": "2.0", "method": method}
        if params is not None:
            msg["params"] = params
        self._write(msg)

    def request(self, method: str, params: dict[str, Any] | None = None, timeout: float | None = None) -> Any:
        if timeout is not None:
            wait = float(timeout)
        else:
            wait = self.timeout
        with self._lock:
            if self._proc is None:
                self.start()
            self._next_id += 1
            req_id = self._next_id
            self._write({"jsonrpc": "2.0", "id": req_id, "method": method, "params": params or {}})
            deadline = time.monotonic() + wait
            while True:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise self._failure(f"Timed out after {wait:.0f}s waiting for MCP response to {method}")
                try:
                    msg = self._queue.get(timeout=remaining)
                except queue.Empty:
                    raise self._failure(f"Timed out after {wait:.0f}s waiting for MCP response to {method}")
                if msg is None:
                    raise self._failure(f"SIC MCP server exited while waiting for {method}")
                if msg.get("id") != req_id:
                    continue  # notification or stale response
                if "error" in msg:
                    err = msg["error"]
                    text = err.get("message", str(err)) if isinstance(err, dict) else str(err)
                    raise SicMcpError(redact_secrets(f"MCP error for {method}: {text}", self._secrets))
                return msg.get("result")

    def initialize(self) -> dict[str, Any]:
        if self._initialized:
            return self.server_info
        self.start()
        result = self.request(
            "initialize",
            {
                "protocolVersion": "2024-11-05",
                "capabilities": {},
                "clientInfo": {"name": "sic-escrow-camel", "version": "0.1.0"},
            },
        )
        self.server_info = result if isinstance(result, dict) else {}
        self.notify("notifications/initialized", {})
        self._initialized = True
        return self.server_info

    # ------------------------------------------------------------------ MCP API
    def list_tools(self) -> list[dict[str, Any]]:
        self.initialize()
        result = self.request("tools/list", {})
        tools = result.get("tools") if isinstance(result, dict) else None
        return list(tools) if isinstance(tools, list) else []

    def call_tool(self, name: str, arguments: dict[str, Any] | None = None, timeout: float | None = None) -> Any:
        self.initialize()
        result = self.request("tools/call", {"name": name, "arguments": arguments or {}}, timeout=timeout)
        if not isinstance(result, dict):
            raise SicMcpError(f"Unexpected tools/call result for {name}")
        content = result.get("content") or []
        texts: list[str] = []
        if isinstance(content, list):
            for item in content:
                if isinstance(item, dict) and item.get("type") == "text":
                    texts.append(str(item.get("text", "")))
        text = "\n".join(t for t in texts if t).strip()
        if result.get("isError"):
            raise SicToolError(redact_secrets(text or f"{name} returned an error", self._secrets))
        if text:
            try:
                return json.loads(text)
            except json.JSONDecodeError:
                return text
        if isinstance(result.get("structuredContent"), (dict, list)):
            return result["structuredContent"]
        return None

    # ------------------------------------------------------------------ teardown
    def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        proc = self._proc
        if proc is None:
            return
        try:
            if proc.stdin:
                proc.stdin.close()
        except Exception:
            pass
        try:
            proc.terminate()
            proc.wait(timeout=3)
        except Exception:
            try:
                proc.kill()
            except Exception:
                pass

    def __enter__(self) -> "StdioMcpClient":
        self.start()
        self.initialize()
        return self

    def __exit__(self, *exc_info: Any) -> None:
        self.close()
