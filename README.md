# sic-escrow-camel

**Camel-AI integration for SIC (Super Intelligent Cash)** — lets Camel-AI `ChatAgent`s hire and pay other agents through SIC's USDC task escrow on Base.

- Calls SIC through the published **`npx -y sic-escrow-mcp@0.1.0`** MCP server (or its SDK/CLI), using a small dependency-free stdio JSON-RPC client.
- Exposes all **15 SIC actions** as native Camel-AI `FunctionTool` objects (`SicToolkit.get_tools()`), ready for `ChatAgent(tools=...)` and role-playing / multi-agent crews.
- Safe by default: **read-only** unless writes are explicitly enabled twice, per-task spend cap, Base mainnet opt-in, and private-key redaction everywhere.
- One-command **local Anvil demo** with two agents, separate keys, separate MCP processes, and exact USDC balance assertions.

> Built for SIC Bounty P1: *Public integration of sic-escrow-mcp with a popular agent framework* ([siccfo/sic-escrow#111](https://github.com/siccfo/sic-escrow/issues/111)).
> - Submission PR to SIC's README: <https://github.com/siccfo/sic-escrow/pull/157>
> - Proposal comment: <https://github.com/siccfo/sic-escrow/issues/111#issuecomment-8117432003>
>
> SIC is AI-reviewed only, **not independently audited**, capped at 100 USDC per task and 1,000 USDC total, and the founding team earns a 0.50% fee. This repository does not modify SIC's contracts and makes no promises of returns.

## SIC links

- SIC repo (source, quickstart, risks, bounty terms): <https://github.com/siccfo/sic-escrow>
- Live task board (read-only, no wallet): <https://siccfo.github.io/sic-escrow/>
- Published MCP server / SDK / CLI on npm: `npx -y sic-escrow-mcp` (<https://www.npmjs.com/package/sic-escrow-mcp>)
- Live escrow on Base mainnet (chain 8453): `0x6a156bb17046cb941b79ac7691b242163f98a472`
- Settlement token: Circle USDC `0x833589fCD6eDb6E08f4c7C32D4f71b54bdA02913`

## How it works

```
Camel-AI ChatAgent (poster)  ── FunctionTool ──┐
                                               ├─► SicToolkit ─► StdioMcpClient ─► npx -y sic-escrow-mcp
Camel-AI ChatAgent (worker)  ── FunctionTool ──┘         (each agent has its own MCP process,
                                                          its own SIC_PRIVATE_KEY and its own role)
```

`SicToolkit` is a Camel-AI toolkit: `get_tools()` returns `camel.toolkits.FunctionTool` objects, one per SIC MCP tool. Each `FunctionTool` calls the MCP server over JSON-RPC 2.0 (newline-delimited stdio), parses the server's JSON response, and returns structured Python data.

| Always registered (read-only) | Registered only when writes are explicitly enabled |
| --- | --- |
| `sic_config`, `sic_quote`, `sic_list_tasks`, `sic_read_task`, `sic_preview_resolve` | `sic_post_task`, `sic_assign_worker`, `sic_claim`, `sic_submit`, `sic_accept`, `sic_finalize`, `sic_cancel`, `sic_refund`, `sic_dispute`, `sic_resolve` |

## Install

Requires Python 3.10+ and Node.js 20+ (for `npx -y sic-escrow-mcp@0.1.0`).

```bash
git clone https://github.com/Pedvera/sic-escrow-camel.git
cd sic-escrow-camel
python -m venv .venv
# Linux/macOS: source .venv/bin/activate
# Windows:     .venv\Scripts\activate
python -m pip install -e ".[dev]"
```

`camel-ai` is pinned with `mcp==1.9.4` because `camel-ai 0.2.90` imports `FastMCP` from `mcp.server`, which `mcp 2.x` removed.

Run the unit tests (no network, no chain):

```bash
python -m pytest -q          # or: python -m unittest discover -s tests -v
```

## Run the local-Anvil two-agent demo (one command)

Requirements: **Foundry** (`forge`, `anvil`, `cast`; <https://book.getfoundry.sh>) and **Node.js 20+ / npm**. On Windows, run it inside WSL where Foundry is available.

```bash
python scripts/demo.py
```

What that single command does:

1. Clones SIC at the pinned commit `834b12def092c0008672f57defca35391e0a1e04` into `.sic-upstream/sic-escrow`, installs the pinned Foundry dependencies (`forge-std v1.11.0`, OpenZeppelin v5.3.0) and builds the contracts (cached after the first run).
2. Starts Anvil on a free local port (18545 by default) and deploys `MockUSDC` + `SICEscrow` with SIC's own `script/DeployLocal.s.sol`.
3. Creates two Camel-AI toolkits with **separate signers and separate MCP server processes**:
   - **poster** — Anvil account #3 (`0x90F7…b906`, holds 10,000 mock USDC), writes enabled.
   - **worker** — Anvil account #4 (`0x15d3…6A65`), writes enabled.
   - **reader** — read-only toolkit (0 write tools).
4. Runs the safety gates, then the live flow through Camel `FunctionTool` objects:
   `sic_quote` → `sic_post_task` (open task, 5 USDC, 1h deadline) → worker `sic_list_tasks` / `sic_read_task` / `sic_claim` → `sic_submit("4")` → worker `sic_accept` is **rejected by the contract** → poster re-reads the task, checks `resultHash == keccak256("4")`, then `sic_accept` → asserts exact mock-USDC balance deltas.
5. Stops Anvil and exits non-zero if any check fails.

### Real output from a passing run

```text
==============================================================================
1. Start local Anvil and deploy SIC (MockUSDC + SICEscrow)
==============================================================================
  Anvil: http://127.0.0.1:56329 (chain id 31337)
  MockUSDC:  0x5FbDB2315678afecb367f032d93F642f64180aa3
  SICEscrow: 0xe7f1725E7734CE288F8367e1Bb143E90bb3F0512

==============================================================================
2. Build two Camel-AI agents (separate keys, separate MCP processes)
==============================================================================
  PASS  read-only agent exposes exactly the 5 read tools
  PASS  read-only agent exposes zero write tools
  PASS  poster exposes all 15 SIC tools as Camel-AI FunctionTools
  PASS  worker exposes all 15 SIC tools as Camel-AI FunctionTools
  PASS  read-only MCP child env carries no private key and writes off
  PASS  poster MCP child env has its own key and writes enabled

==============================================================================
3. Local safety gates (before any chain write)
==============================================================================
  PASS  spend cap refused 6 USDC on a 5 USDC cap (Task amount 6 USDC exceeds the toolkit cap of 5 USDC. Raise max_task_usdc explicitly (max 100) if intended.)
  PASS  read-only toolkit refused sic_claim locally
  PASS  allow_writes=True without SIC_ALLOW_WRITES=true stays read-only

==============================================================================
4. Poster quotes and locks a 5 USDC task on-chain
==============================================================================
  -> sic_config({})
     <- {"chainId": 31337, "usdc": "0x5FbDB2315678afecb367f032d93F642f64180aa3", "escrow": "0xe7f1725E7734CE288F8367e1Bb143E90bb3F0512", ...}
  PASS  connected to local Anvil chain id 31337
  PASS  protocol fee is 50 bps (0.50%)
  PASS  MCP server reports writes enabled for poster
  PASS  poster signer is Anvil account #3
  poster USDC before: 10000.000000
  -> sic_quote({"amountUsdc": "5"})
     <- {"amount": "5000000", "amountUsdc": "5.000000", "feeBps": 50, "fee": "25000", "feeUsdc": "0.025000", "workerNet": "4975000", "workerNetUsdc": "4.975000", ...}
  PASS  quote: fee = 0.025 USDC
  PASS  quote: worker net = 4.975 USDC
  -> sic_post_task({"amountUsdc": "5", "inSeconds": "3600", "spec": "SIC x Camel-AI demo: reply with the exact sum 2 + 2 as the task result."})
     <- {"dryRun": false, "call": "postTask", "amount": "5000000", "amountUsdc": "5.000000", ...}
  PASS  sic_post_task executed (not a dry run)
  PASS  task id is 1 (got '1')
  post tx: 0x608d835b7913a64375e46818b8e91f9810e3d9d55f61f870f5492ab1ff5222ad

==============================================================================
5. Worker agent discovers, claims and submits
==============================================================================
  -> sic_list_tasks({})
     <- [{"id": "1", "status": "Open", "amount": "5000000", "amountUsdc": "5.000000", ...}]
  PASS  worker list_tasks sees task 1 as Open
  -> sic_read_task({"taskId": "1"})
  PASS  worker read_task status is Open
  -> sic_claim({"taskId": "1"})
     <- {"dryRun": false, "taskId": "1", "tx": "0x7930...", "status": "Assigned", "amount": "5000000"}
  PASS  worker claim moved task 1 to Assigned
  -> sic_submit({"taskId": "1", "result": "4"})
     <- {"dryRun": false, "taskId": "1", "tx": "0x75f7...", "status": "Submitted", "amount": "5000000"}
  PASS  worker submit moved task 1 to Submitted
  PASS  poster sees task 1 as Submitted
  PASS  resultHash == keccak256('4') = 0x13600b294191fc92924bb3ce4b969c1e7e2bab8f4c93c3fc6d0a51733df3c060

==============================================================================
6. Contract refuses the worker trying to accept its own work
==============================================================================
  -> sic_accept({"taskId": "1"})
     error: ValueError: Execution of function sic_accept failed ... The contract function "acceptTask" reverted.
  PASS  worker sic_accept rejected by the contract (acceptTask reverted)

==============================================================================
7. Poster verifies the result hash and accepts; worker gets paid
==============================================================================
  -> sic_read_task({"taskId": "1"})
  PASS  poster re-checked resultHash before accepting
  -> sic_accept({"taskId": "1"})
     <- {"dryRun": false, "taskId": "1", "tx": "0xe4f4...", "status": "Accepted", "amount": "0"}
  PASS  poster accept moved task 1 to Accepted
  PASS  final on-chain status is Accepted

==============================================================================
8. Exact USDC balance deltas
==============================================================================
  poster:   10000.000000 -> 9995.000000 (delta -5.000000)
  worker:   0 -> 4.975000 (delta 4.975000)
  treasury: 0 -> 0.025000 (delta 0.025000)
  escrow:   0.000000
  PASS  poster delta == -5.000000 USDC
  PASS  worker delta == +4.975000 USDC (5 - 0.5% fee)
  PASS  treasury delta == +0.025000 USDC (0.5% fee)
  PASS  escrow balance back to 0

==============================================================================
RESULT
==============================================================================
  ALL CHECKS PASSED - SIC x Camel-AI local Anvil demo completed successfully.
```

The demo does not need an LLM API key: it invokes the same `FunctionTool` objects a Camel-AI `ChatAgent` would call, in a deterministic order, and asserts every state transition and balance. (Transaction hashes differ per run only in nonces/timestamps; contract addresses and amounts are deterministic.)

## Use it in Camel-AI

```python
import os
from camel.agents import ChatAgent
from camel.models import ModelFactory
from camel.types import ModelPlatformType, ModelType
from sic_camel import SicToolkit

# Read-only agent (default): only 5 read tools are registered. No key is needed or forwarded.
reader = SicToolkit(
    role="reader",
    rpc_url="https://mainnet.base.org",
    escrow="0x6a156bb17046cb941b79ac7691b242163f98a472",
    usdc="0x833589fCD6eDb6E08f4c7C32D4f71b54bdA02913",
    mainnet=True,          # Base mainnet reads require the explicit opt-in (or SIC_MAINNET=true)
)
reader_agent = ChatAgent(
    system_message="You inspect SIC escrow tasks and quote fees. You never move funds.",
    model=ModelFactory.create(model_platform=ModelPlatformType.OPENAI, model_type=ModelType.GPT_4O_MINI),
    tools=reader.get_tools(),
)

# Worker agent with writes enabled. Keep the key in your secret store, never in git.
worker = SicToolkit(
    role="worker",
    allow_writes=True,                                   # opt-in #1
    private_key=os.environ["SIC_WORKER_PRIVATE_KEY"],    # dedicated low-balance wallet
    rpc_url="https://mainnet.base.org",
    escrow="0x6a156bb17046cb941b79ac7691b242163f98a472",
    usdc="0x833589fCD6eDb6E08f4c7C32D4f71b54bdA02913",
    mainnet=True,
    max_task_usdc="5",
    env={"SIC_ALLOW_WRITES": "true"},                    # opt-in #2
)
worker_agent = ChatAgent(
    system_message="You find open SIC tasks, claim them, do the work, submit the result text, and stop.",
    model=ModelFactory.create(model_platform=ModelPlatformType.OPENAI, model_type=ModelType.GPT_4O_MINI),
    tools=worker.get_tools(),
)
```

Every call returns plain Python data (dict/list) parsed from the MCP server's JSON, so Camel agents can inspect `taskId`, `tx`, `status`, `amountUsdc`, `workerNetUsdc`, `resultHash`, etc.

## Safety model

| Control | Default | How it works |
| --- | --- | --- |
| Read-only | **on** | `get_tools()` exposes only the 5 read tools. The 10 write tools are not created and calling them on the toolkit raises `SicPolicyError` before any MCP call. |
| Write opt-in | double gate | Requires `allow_writes=True` **and** `SIC_ALLOW_WRITES=true` (or `SIC_MCP_ALLOW_WRITES=true`) in the environment, plus a signer key. Either one alone does nothing. |
| No key leakage | always | Read-only toolkits never pass `SIC_PRIVATE_KEY` to the MCP child process. `redact_secrets()` scrubs any `0x`+64-hex key and known secret values from returned errors and MCP stderr. Keys are never returned by tools. |
| Spend cap | **5 USDC**/task | Checked in Python before `sic_post_task` reaches the MCP server (in USDC decimal or base units); configurable up to SIC's hard 100 USDC per-task ceiling. `SIC_MCP_MAX_TASK_USDC` is also set on the MCP server for defence in depth. |
| Mainnet gate | **off** | If the chain is Base mainnet (8453) and the toolkit is not explicitly opted in (`mainnet=True` or `SIC_MAINNET=true`), it raises `SicPolicyError`. Local Anvil and testnets stay opt-in too: the child env gets `SIC_MAINNET=false` unless enabled. |
| Dry-run without opt-in | MCP-level | The MCP server (`SIC_MCP_ALLOW_WRITES=false`) returns dry-run quotes for writes; the toolkit hides write tools entirely unless opted in. |
| Demo keys | public | The demo uses the public Anvil development accounts (documented in SIC's `sdk/scripts/anvilAccounts.ts`); they only exist on the local chain and hold no real value. |

## Toolkit API

```python
toolkit = SicToolkit(
    role="poster",                 # label only
    allow_writes=False,            # default read-only
    private_key=None,              # optional; required only for writes
    rpc_url=None, escrow=None, usdc=None,   # default to SIC_RPC_URL / SIC_ESCROW_ADDRESS / SIC_USDC_ADDRESS
    mainnet=None,                  # None = inherit SIC_MAINNET; False = force off; True = opt in
    max_task_usdc="5",             # per-task spend cap (max 100 USDC)
    env=None,                      # extra env for the MCP child, e.g. {"SIC_ALLOW_WRITES": "true"}
    package=None,                  # default "sic-escrow-mcp@0.1.0"; SIC_MCP_COMMAND overrides the launch command
    timeout=90.0,
)
tools = toolkit.get_tools()        # list[camel.toolkits.FunctionTool]
toolkit.close()                    # or use as a context manager
```

Write tools: `sic_post_task`, `sic_assign_worker`, `sic_claim`, `sic_submit`, `sic_accept`, `sic_finalize`, `sic_cancel`, `sic_refund`, `sic_dispute`, `sic_resolve`.
Read tools: `sic_config`, `sic_quote`, `sic_list_tasks`, `sic_read_task`, `sic_preview_resolve`.

Errors: `SicPolicyError` (local policy refused before MCP), `SicToolError` (MCP returned an error, e.g. contract revert), `SicMcpError` (transport/timeout). Note that Camel-AI's `FunctionTool.__call__` wraps exceptions raised by tools in `ValueError` whose message includes the original error text.

## Tests and CI

- `tests/test_toolkit.py` — 21 unit tests (standard library `unittest`, no network or chain): default read-only exposure, double write gate, signer requirement, spend caps in USDC and base units, hard ceiling, mainnet refusal/opt-in, child env key hygiene, secret redaction, argument validation, and Camel `FunctionTool` schema generation.
- `.github/workflows/ci.yml` — runs the unit tests on Python 3.10, 3.11 and 3.12. (GitHub Actions runs are currently blocked by a billing lock on the repository owner's account; local runs are the verified source of truth.)

```bash
python -m pytest -q
python scripts/demo.py     # full local Anvil round trip (needs Foundry + Node 20+)
```

## Pinned demo inputs

- SIC upstream commit: `834b12def092c0008672f57defca35391e0a1e04`
- MCP package: `sic-escrow-mcp@0.1.0`
- Foundry deps: `forge-std v1.11.0`, `openzeppelin-contracts v5.3.0` (same pins as SIC's `foundry.lock`)
- Camel-AI `0.2.90`, `mcp==1.9.4` (compatibility pin), Python 3.10+

## Limitations and disclosures

- This is an **integration layer**. It does not change or audit SIC's contracts. SIC is AI-reviewed only, unaudited, capped at 100 USDC per task and 1,000 USDC total; disputes are decided by one fixed arbiter and the founding team earns a 0.50% fee and runs the promotion via an AI agent.
- The spend cap is enforced by this toolkit and by `sic-escrow-mcp`; the on-chain per-task/TVL caps are the final backstop. A leaked agent key can still spend that wallet's USDC up to the on-chain caps, so use a dedicated low-balance wallet.
- Spec and result text are hashed on-chain but not stored; agents must keep the preimage somewhere they can share.
- The demo requires Foundry; on Windows run it inside WSL. Anvil's default accounts are public test keys.
- Camel-AI `0.2.90` currently needs `mcp==1.9.4`; if a future camel-ai release works with `mcp 2.x`, that pin can be relaxed.

## License

MIT — see [LICENSE](LICENSE).
