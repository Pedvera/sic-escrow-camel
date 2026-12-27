"""Camel-AI toolkit that exposes SIC's 15 escrow actions as ``FunctionTool`` objects.

Safety model (all enforced in Python, on top of sic-escrow-mcp's own gates):

* Read-only by default: the five read tools are always registered. The ten write tools are
  only registered and callable when ``allow_writes=True`` *and* ``SIC_ALLOW_WRITES=true``
  is present in the environment (pass it explicitly via ``env=`` or the process env).
* Writes also require a signer key (``private_key=`` or ``SIC_PRIVATE_KEY``). Read-only
  toolkits never pass ``SIC_PRIVATE_KEY`` to the MCP server process, even if the parent
  environment contains one.
* Spend cap: ``max_task_usdc`` defaults to 5 USDC (SIC's default MCP cap) and can never
  exceed SIC's 100 USDC hard on-chain cap. ``sic_post_task`` refuses larger tasks before
  touching the MCP server.
* Base mainnet (chain id 8453) is refused unless ``mainnet=True`` (or ``SIC_MAINNET=true``
  in the environment when ``mainnet`` is left as ``None``).
* Secret redaction: private keys never appear in tool output, exceptions or MCP stderr.
"""

from __future__ import annotations

import os
from decimal import Decimal, InvalidOperation
from typing import Any

from camel.toolkits import FunctionTool

from .mcp_client import (
    DEFAULT_PACKAGE,
    StdioMcpClient,
    SicMcpError,
    SicToolError,
    default_mcp_command,
    redact_secrets,
)

__all__ = ["SicToolkit", "SicPolicyError", "SicMcpError", "SicToolError"]

READ_TOOLS: tuple[str, ...] = (
    "sic_config",
    "sic_quote",
    "sic_list_tasks",
    "sic_read_task",
    "sic_preview_resolve",
)
WRITE_TOOLS: tuple[str, ...] = (
    "sic_post_task",
    "sic_assign_worker",
    "sic_claim",
    "sic_submit",
    "sic_accept",
    "sic_finalize",
    "sic_cancel",
    "sic_refund",
    "sic_dispute",
    "sic_resolve",
)
MAINNET_CHAIN_ID = 8453
HARD_TASK_CAP_USDC = Decimal("100")
DEFAULT_TASK_CAP_USDC = Decimal("5")


class SicPolicyError(RuntimeError):
    """A local safety policy refused an action before it reached SIC."""


def _env(name: str, default: str = "") -> str:
    return os.environ.get(name, default)


def _bool_flag(value: str | None) -> bool:
    return (value or "").strip().lower() == "true"


def _format_decimal(value: Decimal) -> str:
    text = format(value.normalize(), "f")
    if "." in text:
        text = text.rstrip("0").rstrip(".")
    return text or "0"


class SicToolkit:
    """Camel-AI toolkit wrapping the published ``sic-escrow-mcp`` MCP server.

    Parameters
    ----------
    role:
        Free-form label used in docs/logs (``"poster"``, ``"worker"``, ``"reader"``...).
    allow_writes:
        Opt in to exposing the ten write tools. Still requires ``SIC_ALLOW_WRITES=true``.
    private_key:
        Signer key. Only forwarded to the MCP server when writes are enabled. Never logged.
    rpc_url / escrow / usdc:
        Chain configuration. Default to ``SIC_RPC_URL``, ``SIC_ESCROW_ADDRESS``,
        ``SIC_USDC_ADDRESS`` from the environment. If none is set and no ``client`` is
        injected, construction fails closed instead of guessing a network.
    mainnet:
        ``True`` opts into Base mainnet (chain 8453), ``False`` forces it off, ``None``
        inherits ``SIC_MAINNET=true`` from the environment.
    max_task_usdc:
        Per-task spend cap enforced before ``sic_post_task`` reaches the MCP server.
        Defaults to 5 USDC and may not exceed SIC's 100 USDC hard cap.
    env:
        Extra environment variables merged for this toolkit (for example
        ``{"SIC_ALLOW_WRITES": "true"}``). ``SIC_MAINNET`` is always set explicitly for
        the child MCP process, so demo/local runs cannot accidentally hit mainnet.
    package / command:
        Override how the SIC MCP server is launched (default
        ``npx -y sic-escrow-mcp@0.1.0``; ``SIC_MCP_COMMAND`` is also honoured).
    client:
        Inject an already-constructed client (used by unit tests; any object with
        ``call_tool(name, arguments) -> Any`` works).
    """

    def __init__(
        self,
        *,
        role: str = "agent",
        allow_writes: bool = False,
        private_key: str | None = None,
        rpc_url: str | None = None,
        escrow: str | None = None,
        usdc: str | None = None,
        mainnet: bool | None = None,
        max_task_usdc: str | float | int | Decimal = DEFAULT_TASK_CAP_USDC,
        env: dict[str, str] | None = None,
        package: str | None = None,
        command: list[str] | None = None,
        timeout: float = 90.0,
        client: Any | None = None,
    ) -> None:
        self.role = role
        overrides = {str(k): str(v) for k, v in (env or {}).items() if v is not None}
        effective = {**_env_map(), **overrides}

        try:
            cap = Decimal(str(max_task_usdc))
        except (InvalidOperation, ValueError) as exc:
            raise SicPolicyError(f"Invalid max_task_usdc: {max_task_usdc!r}") from exc
        if cap <= 0:
            raise SicPolicyError("max_task_usdc must be positive")
        if cap > HARD_TASK_CAP_USDC:
            raise SicPolicyError(
                f"max_task_usdc {cap} exceeds SIC's hard on-chain per-task ceiling of {HARD_TASK_CAP_USDC} USDC"
            )
        self.max_task_usdc = cap

        if mainnet is None:
            self.mainnet_opt_in = _bool_flag(effective.get("SIC_MAINNET"))
        else:
            self.mainnet_opt_in = bool(mainnet)

        writes_env = _bool_flag(effective.get("SIC_ALLOW_WRITES")) or _bool_flag(
            effective.get("SIC_MCP_ALLOW_WRITES")
        )
        # Both the Python argument and an environment opt-in are required; either env name works.
        self.writes_enabled = bool(allow_writes) and writes_env

        key = (private_key if private_key is not None else effective.get("SIC_PRIVATE_KEY", "")).strip()
        if self.writes_enabled and not key:
            raise SicPolicyError(
                "Writes are enabled but no signer key was provided. Pass private_key=... or set SIC_PRIVATE_KEY "
                "(prefer a dedicated wallet holding only a small USDC balance)."
            )
        self._secrets: list[str] = [key] if key else []
        if effective.get("SIC_PRIVATE_KEY"):
            self._secrets.append(str(effective["SIC_PRIVATE_KEY"]))

        self.rpc_url = (rpc_url or effective.get("SIC_RPC_URL") or "").strip()
        self.escrow = (escrow or effective.get("SIC_ESCROW_ADDRESS") or "").strip()
        self.usdc = (usdc or effective.get("SIC_USDC_ADDRESS") or "").strip()
        self._overrides = overrides
        self._command = list(command) if command else None
        self._package = package or effective.get("SIC_MCP_PACKAGE", DEFAULT_PACKAGE)
        self._timeout = timeout
        self._owns_client = client is None
        self._ready = False
        self.initial_config: dict[str, Any] = {}

        if client is not None:
            self._client = client
        else:
            if not self.rpc_url or not self.escrow or not self.usdc:
                raise SicPolicyError(
                    "SIC configuration is incomplete: provide rpc_url, escrow and usdc "
                    "(or set SIC_RPC_URL, SIC_ESCROW_ADDRESS, SIC_USDC_ADDRESS)."
                )
            child_env = self._build_child_env(effective, key if self.writes_enabled else "")
            if self._command is None:
                cmd = default_mcp_command(self._package)
            else:
                cmd = self._command
            self._client = StdioMcpClient(env=child_env, command=cmd, timeout=timeout)

    # ------------------------------------------------------------------ config
    def _build_child_env(self, effective: dict[str, str], key: str) -> dict[str, str]:
        child = dict(effective)
        child["SIC_RPC_URL"] = self.rpc_url
        child["SIC_ESCROW_ADDRESS"] = self.escrow
        child["SIC_USDC_ADDRESS"] = self.usdc
        child["SIC_MAINNET"] = "true" if self.mainnet_opt_in else "false"
        child["SIC_MCP_ALLOW_WRITES"] = "true" if self.writes_enabled else "false"
        child["SIC_MCP_MAX_TASK_USDC"] = _format_decimal(self.max_task_usdc)
        if key:
            child["SIC_PRIVATE_KEY"] = key
        else:
            child.pop("SIC_PRIVATE_KEY", None)
        return child

    def child_env(self) -> dict[str, str]:
        """Exposed for tests: the environment used for the MCP child process (secrets included).

        Do not log this dictionary; it may contain SIC_PRIVATE_KEY when writes are enabled.
        """
        key = ""
        if self.writes_enabled:
            key = self._secrets[0] if self._secrets else ""
        return self._build_child_env({**_env_map(), **self._overrides}, key)

    def _ensure_ready(self) -> None:
        if self._ready:
            return
        config = self._client.call_tool("sic_config", {})
        if isinstance(config, dict):
            self.initial_config = config
            chain_raw = config.get("chainId", config.get("chain_id", 0))
            try:
                chain_id = int(chain_raw)
            except (TypeError, ValueError):
                chain_id = 0
            if chain_id == MAINNET_CHAIN_ID and not self.mainnet_opt_in:
                raise SicPolicyError(
                    "Base mainnet (chain id 8453) refused: opt in with mainnet=True or SIC_MAINNET=true."
                )
            if chain_id == MAINNET_CHAIN_ID and not self.writes_enabled and config.get("signer"):
                # A signer exposed on a read-only toolkit would mean the MCP child received a key.
                raise SicPolicyError("Read-only toolkit unexpectedly received a signer; refusing to continue.")
        self._ready = True

    def _call(self, tool: str, arguments: dict[str, Any]) -> Any:
        if tool in WRITE_TOOLS and not self.writes_enabled:
            raise SicPolicyError(
                f"{tool} is a write tool but writes are disabled. Construct the toolkit with "
                "allow_writes=True and SIC_ALLOW_WRITES=true plus a signer key."
            )
        self._ensure_ready()
        try:
            return self._client.call_tool(tool, arguments)
        except SicToolError as exc:
            raise SicToolError(redact_secrets(str(exc), self._secrets)) from None
        except SicMcpError as exc:
            raise SicMcpError(redact_secrets(str(exc), self._secrets)) from None

    def _require_writes(self, tool: str) -> None:
        if not self.writes_enabled:
            raise SicPolicyError(
                f"{tool} is disabled: this toolkit is read-only. Enable writes explicitly with "
                "allow_writes=True and env SIC_ALLOW_WRITES=true (and a dedicated signer key)."
            )

    @staticmethod
    def _task_id(task_id: str | int) -> str:
        value = str(task_id).strip()
        if not value.isdigit() or int(value) <= 0:
            raise SicPolicyError(f"taskId must be a positive integer string, got {task_id!r}")
        return value

    def _parse_amount_usdc(self, amount_usdc: str | None, amount_base_units: str | None) -> Decimal:
        if amount_usdc not in (None, "") and amount_base_units not in (None, ""):
            raise SicPolicyError("Pass only one of amountUsdc or amount.")
        if amount_usdc in (None, "") and amount_base_units in (None, ""):
            raise SicPolicyError("An amount is required: amountUsdc (e.g. '5') or amount (base units).")
        try:
            if amount_usdc not in (None, ""):
                value = Decimal(str(amount_usdc))
            else:
                raw = str(amount_base_units).strip()
                if not raw.isdigit():
                    raise InvalidOperation
                value = Decimal(int(raw)) / Decimal(1_000_000)
        except (InvalidOperation, ValueError):
            raise SicPolicyError(f"Invalid USDC amount: amountUsdc={amount_usdc!r}, amount={amount_base_units!r}")
        return value

    # ------------------------------------------------------------------ read tools
    def sic_config(self) -> dict[str, Any]:
        """Read SIC escrow configuration: chain id, USDC token, fee bps, caps, pause flag, writesEnabled."""
        return self._call("sic_config", {})

    def sic_quote(self, amountUsdc: str = "", amount: str = "") -> dict[str, Any]:
        """Quote the SIC protocol fee and worker net for a new task.

        Args:
            amountUsdc: Decimal USDC amount as a string, for example "5" or "0.5".
            amount: Alternative task size in integer base units (1 USDC = 1000000). Pass only one amount field.
        """
        value = self._parse_amount_usdc(amountUsdc or None, amount or None)
        args: dict[str, Any] = {}
        if amountUsdc not in ("", None):
            args["amountUsdc"] = str(amountUsdc)
        else:
            args["amount"] = str(amount)
        if value <= 0:
            raise SicPolicyError("Quoted amount must be positive.")
        return self._call("sic_quote", args)

    def sic_list_tasks(self) -> list[dict[str, Any]]:
        """List every SIC task id from 1 to nextTaskId-1 with status, amount and parties."""
        return self._call("sic_list_tasks", {})

    def sic_read_task(self, taskId: str) -> dict[str, Any]:
        """Read one SIC task by id (positive integer string). Returns status, amounts and hashes.

        Args:
            taskId: SIC task id as a positive integer string (the first task is "1").
        """
        return self._call("sic_read_task", {"taskId": self._task_id(taskId)})

    def sic_preview_resolve(self, taskId: str, workerBps: int = 0) -> dict[str, Any]:
        """Preview a dispute split for a task: worker gross/net, protocol fee, poster refund.

        Args:
            taskId: SIC task id as a positive integer string.
            workerBps: Worker gross share in basis points (0 = full refund, 10000 = full worker payment).
        """
        bps = int(workerBps)
        if bps < 0 or bps > 10_000:
            raise SicPolicyError("workerBps must be between 0 and 10000.")
        return self._call("sic_preview_resolve", {"taskId": self._task_id(taskId), "workerBps": bps})

    # ------------------------------------------------------------------ write tools
    def sic_post_task(
        self,
        spec: str,
        amountUsdc: str = "",
        amount: str = "",
        inSeconds: str = "",
        deadline: str = "",
        worker: str = "",
    ) -> dict[str, Any]:
        """Lock USDC in a new SIC task. Write action (requires explicit opt-in).

        The amount must not exceed the toolkit's max_task_usdc cap.

        Args:
            spec: Task description text (its keccak256 is stored on-chain).
            amountUsdc: Task size as decimal USDC string, e.g. "5". Pass only one amount field.
            amount: Task size in integer base units (1 USDC = 1000000). Pass only one amount field.
            inSeconds: Deadline as seconds from now, e.g. "3600". Pass only one deadline field.
            deadline: Absolute deadline as unix seconds. Pass only one deadline field.
            worker: Optional worker address (0x...) to atomically post-and-assign the task.
        """
        self._require_writes("sic_post_task")
        if not spec or not str(spec).strip():
            raise SicPolicyError("spec must be a non-empty task description.")
        value = self._parse_amount_usdc(amountUsdc or None, amount or None)
        if value <= 0:
            raise SicPolicyError("Task amount must be positive.")
        if value > self.max_task_usdc:
            raise SicPolicyError(
                f"Task amount {_format_decimal(value)} USDC exceeds the toolkit cap of "
                f"{_format_decimal(self.max_task_usdc)} USDC. Raise max_task_usdc explicitly (max 100) if intended."
            )
        if (inSeconds in ("", None)) and (deadline in ("", None)):
            raise SicPolicyError("A deadline is required: pass inSeconds (relative) or deadline (unix seconds).")
        if (inSeconds not in ("", None)) and (deadline not in ("", None)):
            raise SicPolicyError("Pass only one of inSeconds or deadline.")
        args: dict[str, Any] = {"spec": str(spec)}
        if amountUsdc not in ("", None):
            args["amountUsdc"] = str(amountUsdc)
        else:
            args["amount"] = str(amount)
        if inSeconds not in ("", None):
            args["inSeconds"] = str(inSeconds)
        else:
            args["deadline"] = str(deadline)
        if worker not in ("", None):
            args["worker"] = str(worker).strip()
        return self._call("sic_post_task", args)

    def sic_assign_worker(self, taskId: str, worker: str) -> dict[str, Any]:
        """Assign a specific worker address to an open SIC task. Poster only; write action.

        Args:
            taskId: SIC task id as a positive integer string.
            worker: Worker wallet address (0x...20 hex chars).
        """
        self._require_writes("sic_assign_worker")
        if not worker:
            raise SicPolicyError("worker address is required.")
        return self._call("sic_assign_worker", {"taskId": self._task_id(taskId), "worker": str(worker).strip()})

    def sic_claim(self, taskId: str) -> dict[str, Any]:
        """Claim an open SIC task as the connected worker signer. Does not move USDC. Write action.

        Args:
            taskId: SIC task id as a positive integer string.
        """
        self._require_writes("sic_claim")
        return self._call("sic_claim", {"taskId": self._task_id(taskId)})

    def sic_submit(self, taskId: str, result: str) -> dict[str, Any]:
        """Submit the result text for a claimed SIC task (stored as keccak256 on-chain). Write action.

        Args:
            taskId: SIC task id as a positive integer string.
            result: Result text to hash and store on-chain.
        """
        self._require_writes("sic_submit")
        if result in ("", None):
            raise SicPolicyError("result text is required.")
        return self._call("sic_submit", {"taskId": self._task_id(taskId), "result": str(result)})

    def sic_accept(self, taskId: str) -> dict[str, Any]:
        """Poster accepts a submitted task: pays the worker net and the treasury fee. Write action.

        Args:
            taskId: SIC task id as a positive integer string.
        """
        self._require_writes("sic_accept")
        return self._call("sic_accept", {"taskId": self._task_id(taskId)})

    def sic_finalize(self, taskId: str) -> dict[str, Any]:
        """Permissionless settlement after the review window if nobody disputed. Write action.

        Args:
            taskId: SIC task id as a positive integer string.
        """
        self._require_writes("sic_finalize")
        return self._call("sic_finalize", {"taskId": self._task_id(taskId)})

    def sic_cancel(self, taskId: str) -> dict[str, Any]:
        """Poster cancels an unclaimed SIC task and gets the full refund. Write action.

        Args:
            taskId: SIC task id as a positive integer string.
        """
        self._require_writes("sic_cancel")
        return self._call("sic_cancel", {"taskId": self._task_id(taskId)})

    def sic_refund(self, taskId: str) -> dict[str, Any]:
        """Refund a task after its deadline when no result was submitted. Write action.

        Args:
            taskId: SIC task id as a positive integer string.
        """
        self._require_writes("sic_refund")
        return self._call("sic_refund", {"taskId": self._task_id(taskId)})

    def sic_dispute(self, taskId: str, reason: str) -> dict[str, Any]:
        """Open a dispute during the review window with a reason text/hash. Write action.

        Args:
            taskId: SIC task id as a positive integer string.
            reason: Dispute reason text or 0x-prefixed bytes32 hash.
        """
        self._require_writes("sic_dispute")
        if reason in ("", None):
            raise SicPolicyError("reason text is required.")
        return self._call("sic_dispute", {"taskId": self._task_id(taskId), "reason": str(reason)})

    def sic_resolve(self, taskId: str, workerShareBps: int) -> dict[str, Any]:
        """Arbiter resolves a disputed task with the worker's gross share in bps (0-10000). Write action.

        Args:
            taskId: SIC task id as a positive integer string.
            workerShareBps: Worker gross share in basis points, integer from 0 to 10000.
        """
        self._require_writes("sic_resolve")
        bps = int(workerShareBps)
        if bps < 0 or bps > 10_000:
            raise SicPolicyError("workerShareBps must be between 0 and 10000.")
        return self._call("sic_resolve", {"taskId": self._task_id(taskId), "workerShareBps": bps})

    # ------------------------------------------------------------------ Camel-AI
    def exposed_tool_names(self) -> list[str]:
        """Names of the tools this toolkit registers (read tools plus write tools if opted in)."""
        return list(READ_TOOLS) + (list(WRITE_TOOLS) if self.writes_enabled else [])

    def get_tools(self) -> list[FunctionTool]:
        """Return Camel-AI ``FunctionTool`` objects for use in ``ChatAgent(tools=...)``."""
        return [FunctionTool(getattr(self, name)) for name in self.exposed_tool_names()]

    def close(self) -> None:
        """Stop the MCP server process (if this toolkit owns it)."""
        if self._owns_client:
            closer = getattr(self._client, "close", None)
            if callable(closer):
                closer()

    def __enter__(self) -> "SicToolkit":
        return self

    def __exit__(self, *exc_info: Any) -> None:
        self.close()


def _env_map() -> dict[str, str]:
    return {str(k): str(v) for k, v in os.environ.items() if v is not None}
