#!/usr/bin/env python3
"""One-command SIC x Camel-AI local-Anvil demo.

Starts a local Anvil, deploys SIC's MockUSDC + SICEscrow with SIC's DeployLocal script,
then runs a poster agent (Anvil account #3) and a worker agent (Anvil account #4) through
Camel-AI FunctionTool objects backed by the published `sic-escrow-mcp` stdio server:

  poster quote -> poster post_task -> worker list/read/claim -> worker submit
  -> worker accept must be refused by the contract -> poster verify hash -> poster accept
  -> assert exact USDC balance deltas (worker net 4.975, fee 0.025 on a 5 USDC task).

Requirements: Python 3.10+, Node.js 20+ / npm (for the published MCP package), Foundry
(forge + anvil; cast for the keccak check). Run from the repo root:

    python scripts/demo.py

Environment overrides:
  SIC_ROOT=/path/to/sic-escrow   reuse an existing SIC checkout (default: clones pin below)
  SIC_MCP_PACKAGE=sic-escrow-mcp@0.1.0
  SIC_MCP_COMMAND="node /path/to/mcp.js"  bypass npx
  SIC_DEMO_PORT=18545
"""

from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import socket
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request
from decimal import Decimal
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

try:
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
except Exception:
    pass

from sic_camel import (  # noqa: E402
    READ_TOOLS,
    WRITE_TOOLS,
    SicPolicyError,
    SicToolkit,
    SicToolError,
)

UPSTREAM_URL = "https://github.com/siccfo/sic-escrow.git"
UPSTREAM_PIN = "834b12def092c0008672f57defca35391e0a1e04"

ANVIL = {
    "deployer": "0xac0974bec39a17e36ba4a6b4d238ff944bacb478cbed5efcae784d7bf4f2ff80",
    "treasury": {"address": "0x70997970C51812dc3A010C7d01b50e0d17dc79C8"},
    "poster": {
        "address": "0x90F79bf6EB2c4f870365E785982E1f101E93b906",
        "privateKey": "0x7c852118294e51e653712a81e05800f419141751be58f605c371e15141b007a6",
    },
    "worker": {
        "address": "0x15d34AAf54267DB7D7c367839AAf71A00a2C6A65",
        "privateKey": "0x47e179ec197488593b187f80a00eb0da91f1b9d0b13f8733639f19c30a34926a",
    },
}

SPEC = "SIC x Camel-AI demo: reply with the exact sum 2 + 2 as the task result."
RESULT = "4"
TASK_USDC = Decimal("5")
EXPECTED_FEE = Decimal("0.025")
EXPECTED_WORKER_NET = Decimal("4.975")


class DemoFailure(RuntimeError):
    pass


def section(title: str) -> None:
    print("\n" + "=" * 78)
    print(title)
    print("=" * 78)


def check(condition: bool, label: str) -> None:
    if not condition:
        raise DemoFailure(f"CHECK FAILED: {label}")
    print(f"  PASS  {label}")


def usdc_units(units: int) -> Decimal:
    return (Decimal(int(units)) / Decimal(1_000_000)).quantize(Decimal("0.000001"))


def add_foundry_to_path() -> None:
    home_bin = Path.home() / ".foundry" / "bin"
    if home_bin.is_dir() and str(home_bin) not in os.environ.get("PATH", ""):
        os.environ["PATH"] = str(home_bin) + os.pathsep + os.environ.get("PATH", "")


def tool_path(name: str) -> str:
    found = shutil.which(name)
    if not found:
        raise DemoFailure(
            f"Missing required executable '{name}'. Install Foundry (forge/anvil/cast) and Node.js 20+ "
            "(and, on Windows, run this demo inside WSL)."
        )
    return found


def run_cmd(cmd: list[str], cwd: Path | None = None, env: dict[str, str] | None = None, timeout: int = 900) -> str:
    merged = {**os.environ, **(env or {})}
    proc = subprocess.run(
        cmd, cwd=str(cwd) if cwd else None, env=merged, capture_output=True, text=True,
        encoding="utf-8", errors="replace", timeout=timeout,
    )
    if proc.returncode != 0:
        out = ((proc.stdout or "") + "\n" + (proc.stderr or "")).strip()
        raise DemoFailure(f"Command failed ({proc.returncode}): {' '.join(cmd)}\n{out[-1800:]}")
    return proc.stdout or ""


def ensure_upstream(verbose: bool = True) -> Path:
    """Return a SIC checkout at the pinned commit with Foundry dependencies installed."""
    env_root = os.environ.get("SIC_ROOT", "").strip()
    upstream = Path(env_root).expanduser() if env_root else ROOT / ".sic-upstream" / "sic-escrow"
    if not upstream.exists():
        upstream.parent.mkdir(parents=True, exist_ok=True)
        if verbose:
            print(f"[upstream] Cloning SIC into {upstream} ...", flush=True)
        run_cmd(["git", "clone", "--quiet", UPSTREAM_URL, str(upstream)])
    have_pin = False
    try:
        head = run_cmd(["git", "rev-parse", "HEAD"], cwd=upstream).strip()
        have_pin = head == UPSTREAM_PIN
        if not have_pin:
            run_cmd(["git", "fetch", "--quiet", "--depth", "1", "origin", UPSTREAM_PIN], cwd=upstream)
            run_cmd(["git", "checkout", "--quiet", UPSTREAM_PIN], cwd=upstream)
    except DemoFailure:
        have_pin = False
    if not have_pin and verbose:
        print("[upstream] Warning: could not confirm the pinned commit; continuing with the checkout.", flush=True)

    forge = tool_path("forge")
    lib = upstream / "lib"
    if not (lib / "forge-std").is_dir() or not (lib / "openzeppelin-contracts").is_dir():
        if verbose:
            print("[upstream] Installing pinned Foundry dependencies (forge-std v1.11.0, OpenZeppelin v5.3.0) ...", flush=True)
        run_cmd(
            [forge, "install", "foundry-rs/forge-std@v1.11.0", "OpenZeppelin/openzeppelin-contracts@v5.3.0"],
            cwd=upstream,
            env={"GIT_TERMINAL_PROMPT": "0"},
        )
    if not (upstream / "out" / "SICEscrow.sol").exists():
        if verbose:
            print("[upstream] Building contracts (forge build) ...", flush=True)
        run_cmd([forge, "build"], cwd=upstream, timeout=900)
    return upstream


def pick_port() -> int:
    preferred = int(os.environ.get("SIC_DEMO_PORT", "18545") or "18545")
    for port in (preferred, 0):
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
            try:
                s.bind(("127.0.0.1", port))
                return int(s.getsockname()[1])
            except OSError:
                continue
    raise DemoFailure("Could not find a free local port for Anvil.")


def rpc_call(rpc_url: str, method: str, params: list[Any], timeout: float = 5.0) -> Any:
    body = json.dumps({"jsonrpc": "2.0", "id": 1, "method": method, "params": params}).encode("utf-8")
    req = urllib.request.Request(rpc_url, data=body, headers={"Content-Type": "application/json"}, method="POST")
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        payload = json.loads(resp.read().decode("utf-8", "replace"))
    if "error" in payload:
        raise DemoFailure(f"RPC {method} failed: {payload['error']}")
    return payload.get("result")


def wait_for_anvil(rpc_url: str, timeout: float = 20.0) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        try:
            chain = int(rpc_call(rpc_url, "eth_chainId", []), 16)
            if chain == 31337:
                return
        except Exception:
            time.sleep(0.15)
    raise DemoFailure(f"Anvil did not become ready at {rpc_url}")


def usdc_balance(rpc_url: str, token: str, holder: str) -> int:
    data = "0x70a08231" + holder.lower().replace("0x", "").rjust(64, "0")
    result = rpc_call(rpc_url, "eth_call", [{"to": token, "data": data}, "latest"])
    return int(result, 16) if result and result != "0x" else 0


def keccak_text(text: str) -> str:
    cast = tool_path("cast")
    out = run_cmd([cast, "keccak", text]).strip()
    match = re.search(r"0x[0-9a-fA-F]{64}", out)
    if not match:
        raise DemoFailure(f"Unexpected cast keccak output: {out!r}")
    return match.group(0).lower()


def deploy_local(upstream: Path, rpc_url: str) -> tuple[str, str]:
    forge = tool_path("forge")
    out = run_cmd(
        [
            forge, "script", "script/DeployLocal.s.sol:DeployLocal",
            "--rpc-url", rpc_url, "--broadcast", "--non-interactive",
        ],
        cwd=upstream,
        env={"PRIVATE_KEY": ANVIL["deployer"]},
        timeout=600,
    )
    usdc = re.search(r"^\s*USDC\s+(0x[0-9a-fA-F]{40})\s*$", out, re.M)
    escrow = re.search(r"^\s*ESCROW\s+(0x[0-9a-fA-F]{40})\s*$", out, re.M)
    if not usdc or not escrow:
        raise DemoFailure("Could not parse USDC/ESCROW addresses from forge script output:\n" + out[-1500:])
    return usdc.group(1), escrow.group(1)


def status_of(task: Any) -> str:
    """Status label from either a read_task payload (statusName) or a write/list payload (status)."""
    if not isinstance(task, dict):
        return ""
    if isinstance(task.get("statusName"), str):
        return task["statusName"]
    return str(task.get("status", ""))


def brief(obj: Any, limit: int = 360) -> str:
    if isinstance(obj, str):
        return obj if len(obj) <= limit else obj[:limit] + "..."
    try:
        text = json.dumps(obj, ensure_ascii=False)
    except Exception:
        text = str(obj)
    return text if len(text) <= limit else text[:limit] + "..."


def call_tool(tools: dict[str, Any], name: str, **kwargs: Any) -> Any:
    if name not in tools:
        raise DemoFailure(f"Tool {name} is not registered for this agent")
    shown = {k: (v if len(str(v)) <= 90 else str(v)[:87] + "...") for k, v in kwargs.items()}
    print(f"  -> {name}({brief(shown)})")
    try:
        result = tools[name](**kwargs)
    except Exception as exc:
        print(f"     error: {type(exc).__name__}: {brief(str(exc), 260)}")
        raise
    print(f"     <- {brief(result)}")
    return result


def run_demo(upstream: Path, verbose: bool = True) -> None:
    tool_path("node")
    anvil = tool_path("anvil")
    port = pick_port()
    rpc_url = f"http://127.0.0.1:{port}"
    anvil_log = tempfile.NamedTemporaryFile(prefix="sic-anvil-", suffix=".log", delete=False)
    anvil_log.close()
    anvil_proc: subprocess.Popen[str] | None = None
    toolkits: list[SicToolkit] = []
    try:
        section("1. Start local Anvil and deploy SIC (MockUSDC + SICEscrow)")
        print(f"  Anvil: {rpc_url} (chain id 31337)")
        with open(anvil_log.name, "w", encoding="utf-8") as log_handle:
            anvil_proc = subprocess.Popen(
                [anvil, "--host", "127.0.0.1", "--port", str(port), "--chain-id", "31337", "--silent"],
                stdout=log_handle, stderr=subprocess.STDOUT, text=True,
            )
        wait_for_anvil(rpc_url)
        usdc, escrow = deploy_local(upstream, rpc_url)
        print(f"  MockUSDC:  {usdc}")
        print(f"  SICEscrow: {escrow}")

        section("2. Build two Camel-AI agents (separate keys, separate MCP processes)")
        common = dict(rpc_url=rpc_url, escrow=escrow, usdc=usdc, mainnet=False, max_task_usdc="5")
        poster = SicToolkit(
            role="poster", allow_writes=True, private_key=ANVIL["poster"]["privateKey"],
            env={"SIC_ALLOW_WRITES": "true"}, **common,
        )
        worker = SicToolkit(
            role="worker", allow_writes=True, private_key=ANVIL["worker"]["privateKey"],
            env={"SIC_ALLOW_WRITES": "true"}, **common,
        )
        reader = SicToolkit(role="reader", allow_writes=False, env={"SIC_ALLOW_WRITES": "false"}, **common)
        toolkits.extend([poster, worker, reader])
        poster_tools = {t.get_function_name(): t for t in poster.get_tools()}
        worker_tools = {t.get_function_name(): t for t in worker.get_tools()}
        reader_tools = {t.get_function_name(): t for t in reader.get_tools()}
        check(list(reader_tools) == list(READ_TOOLS), f"read-only agent exposes exactly the {len(READ_TOOLS)} read tools")
        check(not any(name in reader_tools for name in WRITE_TOOLS), "read-only agent exposes zero write tools")
        check(sorted(poster_tools) == sorted(list(READ_TOOLS) + list(WRITE_TOOLS)), "poster exposes all 15 SIC tools as Camel-AI FunctionTools")
        check(sorted(worker_tools) == sorted(list(READ_TOOLS) + list(WRITE_TOOLS)), "worker exposes all 15 SIC tools as Camel-AI FunctionTools")
        env_reader = reader.child_env()
        check("SIC_PRIVATE_KEY" not in env_reader and env_reader.get("SIC_MCP_ALLOW_WRITES") == "false",
              "read-only MCP child env carries no private key and writes off")
        env_poster = poster.child_env()
        check(env_poster.get("SIC_MCP_ALLOW_WRITES") == "true" and env_poster.get("SIC_PRIVATE_KEY") == ANVIL["poster"]["privateKey"],
              "poster MCP child env has its own key and writes enabled")

        section("3. Local safety gates (before any chain write)")
        try:
            poster.sic_post_task(spec="too big", amountUsdc="6", inSeconds="3600")
            raise DemoFailure("Spend cap did not refuse a 6 USDC task with a 5 USDC cap")
        except SicPolicyError as exc:
            check("6 USDC" in str(exc) and "5 USDC" in str(exc), f"spend cap refused 6 USDC on a 5 USDC cap ({exc})")
        try:
            reader.sic_claim("1")
            raise DemoFailure("Read-only toolkit allowed sic_claim")
        except SicPolicyError:
            check(True, "read-only toolkit refused sic_claim locally")
        # A fresh poster toolkit without the env opt-in stays read-only even if allow_writes=True.
        gated = SicToolkit(
            role="gated", allow_writes=True, private_key=ANVIL["poster"]["privateKey"],
            env={"SIC_ALLOW_WRITES": "false"}, **common,
        )
        toolkits.append(gated)
        check(len(gated.get_tools()) == len(READ_TOOLS), "allow_writes=True without SIC_ALLOW_WRITES=true stays read-only")

        section("4. Poster quotes and locks a 5 USDC task on-chain")
        cfg = call_tool(poster_tools, "sic_config")
        check(int(cfg.get("chainId", 0)) == 31337, f"connected to local Anvil chain id 31337")
        check(int(cfg.get("feeBps", -1)) == 50, "protocol fee is 50 bps (0.50%)")
        check(cfg.get("writesEnabled") is True, "MCP server reports writes enabled for poster")
        check(str(cfg.get("signer", "")).lower() == ANVIL["poster"]["address"].lower(), "poster signer is Anvil account #3")
        print(f"  poster USDC before: {usdc_units(usdc_balance(rpc_url, usdc, ANVIL['poster']['address']))}")

        quote = call_tool(poster_tools, "sic_quote", amountUsdc="5")
        check(Decimal(str(quote.get("feeUsdc"))) == EXPECTED_FEE, "quote: fee = 0.025 USDC")
        check(Decimal(str(quote.get("workerNetUsdc"))) == EXPECTED_WORKER_NET, "quote: worker net = 4.975 USDC")

        post = call_tool(poster_tools, "sic_post_task", amountUsdc="5", inSeconds="3600", spec=SPEC)
        check(post.get("dryRun") is False, "sic_post_task executed (not a dry run)")
        task_id = str(post.get("id") or post.get("taskId") or "")
        if not task_id:
            tasks = call_tool(poster_tools, "sic_list_tasks")
            task_id = str(tasks[-1]["id"]) if tasks else ""
        check(task_id == "1", f"task id is 1 (got {task_id!r})")
        print(f"  post tx: {post.get('tx') or post.get('txHash') or post.get('hash')}")

        section("5. Worker agent discovers, claims and submits")
        tasks = call_tool(worker_tools, "sic_list_tasks")
        check(isinstance(tasks, list) and len(tasks) == 1 and tasks[0].get("status") == "Open", "worker list_tasks sees task 1 as Open")
        task = call_tool(worker_tools, "sic_read_task", taskId=task_id)
        check(status_of(task) == "Open", "worker read_task status is Open")
        claim = call_tool(worker_tools, "sic_claim", taskId=task_id)
        check(status_of(claim) == "Assigned", "worker claim moved task 1 to Assigned")
        submit = call_tool(worker_tools, "sic_submit", taskId=task_id, result=RESULT)
        check(status_of(submit) == "Submitted", "worker submit moved task 1 to Submitted")
        expected_hash = keccak_text(RESULT)
        task = call_tool(poster_tools, "sic_read_task", taskId=task_id)
        check(status_of(task) == "Submitted", "poster sees task 1 as Submitted")
        check(str(task.get("resultHash", "")).lower() == expected_hash, f"resultHash == keccak256({RESULT!r}) = {expected_hash}")

        section("6. Contract refuses the worker trying to accept its own work")
        try:
            call_tool(worker_tools, "sic_accept", taskId=task_id)
            raise DemoFailure("Worker was able to accept its own submission")
        except DemoFailure:
            raise
        except Exception as exc:  # Camel-AI wraps tool exceptions in ValueError
            text = str(exc)
            check(any(word in text for word in ("NotPoster", "poster", "Poster", "reverted", "acceptTask")),
                  "worker sic_accept rejected by the contract (acceptTask reverted)")

        section("7. Poster verifies the result hash and accepts; worker gets paid")
        task = call_tool(poster_tools, "sic_read_task", taskId=task_id)
        check(str(task.get("resultHash", "")).lower() == keccak_text(RESULT), "poster re-checked resultHash before accepting")
        accept = call_tool(poster_tools, "sic_accept", taskId=task_id)
        check(status_of(accept) == "Accepted", "poster accept moved task 1 to Accepted")
        print(f"  accept tx: {accept.get('tx') or accept.get('txHash') or accept.get('hash')}")
        final_task = call_tool(poster_tools, "sic_read_task", taskId=task_id)
        check(status_of(final_task) == "Accepted", "final on-chain status is Accepted")

        section("8. Exact USDC balance deltas")
        poster_after = usdc_balance(rpc_url, usdc, ANVIL["poster"]["address"])
        worker_after = usdc_balance(rpc_url, usdc, ANVIL["worker"]["address"])
        treasury_after = usdc_balance(rpc_url, usdc, ANVIL["treasury"]["address"])
        escrow_after = usdc_balance(rpc_url, usdc, escrow)
        poster_before = 10_000 * 10**6
        poster_delta = poster_after - poster_before
        worker_delta = worker_after - 0
        treasury_delta = treasury_after - 0
        print(f"  poster:   {usdc_units(poster_before)} -> {usdc_units(poster_after)} (delta {usdc_units(poster_delta)})")
        print(f"  worker:   0 -> {usdc_units(worker_after)} (delta {usdc_units(worker_delta)})")
        print(f"  treasury: 0 -> {usdc_units(treasury_after)} (delta {usdc_units(treasury_delta)})")
        print(f"  escrow:   {usdc_units(escrow_after)}")
        check(poster_delta == -5_000_000, "poster delta == -5.000000 USDC")
        check(worker_delta == 4_975_000, "worker delta == +4.975000 USDC (5 - 0.5% fee)")
        check(treasury_delta == 25_000, "treasury delta == +0.025000 USDC (0.5% fee)")
        check(escrow_after == 0, "escrow balance back to 0")

        section("RESULT")
        print("  ALL CHECKS PASSED - SIC x Camel-AI local Anvil demo completed successfully.")
        print(f"  Task 1: {task_id} | poster {ANVIL['poster']['address']} -> worker {ANVIL['worker']['address']}")
        print(f"  Spec hash  : {keccak_text(SPEC)}")
        print(f"  Result hash: {expected_hash}")
    finally:
        for toolkit in toolkits:
            try:
                toolkit.close()
            except Exception:
                pass
        if anvil_proc is not None:
            anvil_proc.terminate()
            try:
                anvil_proc.wait(timeout=5)
            except Exception:
                anvil_proc.kill()
        try:
            os.unlink(anvil_log.name)
        except OSError:
            pass


def main() -> int:
    parser = argparse.ArgumentParser(description="SIC x Camel-AI local Anvil demo")
    parser.add_argument("--upstream", default="", help="Path to an existing sic-escrow checkout (overrides SIC_ROOT)")
    args = parser.parse_args()
    add_foundry_to_path()
    try:
        if args.upstream:
            os.environ["SIC_ROOT"] = args.upstream
        upstream = ensure_upstream()
        run_demo(upstream)
        return 0
    except DemoFailure as exc:
        print(f"\nDEMO FAILED: {exc}", file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        print("\nInterrupted.", file=sys.stderr)
        return 130


if __name__ == "__main__":
    raise SystemExit(main())
