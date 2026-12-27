from __future__ import annotations

import os
import unittest
from decimal import Decimal
from unittest import mock

from sic_camel import (
    HARD_TASK_CAP_USDC,
    READ_TOOLS,
    WRITE_TOOLS,
    SicMcpError,
    SicPolicyError,
    SicToolError,
    SicToolkit,
    redact_secrets,
)

FAKE_KEY = "0x" + "ab" * 32
FAKE_RPC = "http://127.0.0.1:18545"
FAKE_ESCROW = "0x" + "11" * 20
FAKE_USDC = "0x" + "22" * 20


class FakeClient:
    def __init__(self, *, chain_id: int = 31337, responses: dict | None = None, error: str | None = None):
        self.chain_id = chain_id
        self.responses = responses or {}
        self.error = error
        self.calls: list[tuple[str, dict]] = []

    def call_tool(self, name: str, arguments: dict | None = None):
        args = dict(arguments or {})
        self.calls.append((name, args))
        if self.error and name != "sic_config":
            raise SicToolError(self.error)
        if name == "sic_config":
            return {
                "chainId": self.chain_id,
                "feeBps": 50,
                "writesEnabled": True,
                "signer": None,
                "maxTaskAmountUsdc": "100",
                "maxTotalEscrowedUsdc": "1000",
            }
        return self.responses.get(name, {"ok": True, "tool": name, "arguments": args})

    def calls_for(self, name: str) -> list[dict]:
        return [args for tool, args in self.calls if tool == name]


def make_toolkit(**kwargs) -> tuple[SicToolkit, FakeClient]:
    client = kwargs.pop("client", None) or FakeClient()
    env = {"SIC_ALLOW_WRITES": "true"}
    env.update(kwargs.pop("env", {}))
    toolkit = SicToolkit(client=client, env=env, **kwargs)
    return toolkit, client


class TestExposureAndGates(unittest.TestCase):
    def test_read_only_by_default(self):
        toolkit, client = make_toolkit(role="reader")
        names = [t.get_function_name() for t in toolkit.get_tools()]
        self.assertEqual(names, list(READ_TOOLS))
        self.assertFalse(toolkit.writes_enabled)
        with self.assertRaises(SicPolicyError):
            toolkit.sic_post_task(spec="x", amountUsdc="1", inSeconds="60")
        with self.assertRaises(SicPolicyError):
            toolkit.sic_claim("1")
        self.assertEqual(client.calls, [])

    def test_allow_writes_without_env_flag_stays_read_only(self):
        toolkit, client = make_toolkit(
            role="poster", allow_writes=True, private_key=FAKE_KEY,
            env={"SIC_ALLOW_WRITES": "false"},
        )
        self.assertFalse(toolkit.writes_enabled)
        self.assertEqual(len(toolkit.get_tools()), len(READ_TOOLS))
        with self.assertRaises(SicPolicyError):
            toolkit.sic_accept("1")
        self.assertEqual(client.calls, [])

    def test_env_flag_alone_does_not_enable_writes(self):
        toolkit, _ = make_toolkit(role="reader", allow_writes=False)
        self.assertFalse(toolkit.writes_enabled)
        self.assertEqual(len(toolkit.get_tools()), len(READ_TOOLS))

    def test_mcp_allow_writes_env_alias_is_accepted(self):
        toolkit, _ = make_toolkit(
            role="poster", allow_writes=True, private_key=FAKE_KEY,
            env={"SIC_ALLOW_WRITES": "", "SIC_MCP_ALLOW_WRITES": "true"},
        )
        self.assertTrue(toolkit.writes_enabled)
        self.assertEqual(len(toolkit.get_tools()), len(READ_TOOLS) + len(WRITE_TOOLS))

    def test_writes_require_signer_key(self):
        with mock.patch.dict(os.environ, {"SIC_ALLOW_WRITES": "true"}, clear=True):
            with self.assertRaises(SicPolicyError):
                SicToolkit(client=FakeClient(), allow_writes=True)

    def test_enabled_toolkit_exposes_all_fifteen_camel_tools(self):
        toolkit, _ = make_toolkit(role="poster", allow_writes=True, private_key=FAKE_KEY)
        tools = toolkit.get_tools()
        names = [t.get_function_name() for t in tools]
        self.assertEqual(names, list(READ_TOOLS) + list(WRITE_TOOLS))
        self.assertEqual(len(tools), 15)
        # Camel-AI FunctionTool generates a strict OpenAI function schema.
        schema = tools[1].get_openai_tool_schema()
        self.assertEqual(schema["type"], "function")
        self.assertEqual(schema["function"]["name"], "sic_quote")
        self.assertIn("parameters", schema["function"])
        self.assertEqual(schema["function"]["parameters"]["type"], "object")


class TestSpendCap(unittest.TestCase):
    def test_over_cap_is_refused_before_mcp(self):
        toolkit, client = make_toolkit(role="poster", allow_writes=True, private_key=FAKE_KEY, max_task_usdc="5")
        with self.assertRaises(SicPolicyError) as ctx:
            toolkit.sic_post_task(spec="x", amountUsdc="6", inSeconds="3600")
        self.assertIn("exceeds the toolkit cap", str(ctx.exception))
        self.assertEqual(client.calls_for("sic_post_task"), [])

    def test_base_units_cap_is_refused(self):
        toolkit, client = make_toolkit(role="poster", allow_writes=True, private_key=FAKE_KEY, max_task_usdc="5")
        with self.assertRaises(SicPolicyError):
            toolkit.sic_post_task(spec="x", amount="5000001", inSeconds="3600")
        self.assertEqual(client.calls_for("sic_post_task"), [])

    def test_at_cap_is_allowed(self):
        toolkit, client = make_toolkit(role="poster", allow_writes=True, private_key=FAKE_KEY, max_task_usdc="5")
        toolkit.sic_post_task(spec="x", amountUsdc="5", inSeconds="3600")
        calls = client.calls_for("sic_post_task")
        self.assertEqual(len(calls), 1)
        self.assertEqual(calls[0]["amountUsdc"], "5")
        self.assertEqual(calls[0]["inSeconds"], "3600")

    def test_cap_cannot_exceed_hard_ceiling(self):
        with self.assertRaises(SicPolicyError):
            make_toolkit(role="poster", allow_writes=True, private_key=FAKE_KEY, max_task_usdc=HARD_TASK_CAP_USDC + Decimal("1"))

    def test_cap_must_be_positive(self):
        with self.assertRaises(SicPolicyError):
            make_toolkit(role="poster", allow_writes=True, private_key=FAKE_KEY, max_task_usdc="0")


class TestMainnetGuard(unittest.TestCase):
    def test_mainnet_refused_without_opt_in(self):
        fake = FakeClient(chain_id=8453)
        toolkit, _ = make_toolkit(role="reader", client=fake, mainnet=False)
        with self.assertRaises(SicPolicyError) as ctx:
            toolkit.sic_config()
        self.assertIn("8453", str(ctx.exception))
        self.assertIn("SIC_MAINNET", str(ctx.exception))

    def test_mainnet_allowed_with_explicit_opt_in(self):
        fake = FakeClient(chain_id=8453)
        toolkit, _ = make_toolkit(role="reader", client=fake, mainnet=True, env={"SIC_MAINNET": "true"})
        cfg = toolkit.sic_config()
        self.assertEqual(cfg["chainId"], 8453)

    def test_mainnet_env_is_forced_false_when_mainnet_false(self):
        toolkit = SicToolkit(
            role="reader", allow_writes=False, rpc_url=FAKE_RPC, escrow=FAKE_ESCROW, usdc=FAKE_USDC,
            mainnet=False, env={"SIC_MAINNET": "true", "SIC_PRIVATE_KEY": FAKE_KEY},
            command=["python", "-c", "pass"],
        )
        try:
            env = toolkit.child_env()
            self.assertEqual(env["SIC_MAINNET"], "false")
        finally:
            toolkit.close()


class TestEnvAndRedaction(unittest.TestCase):
    def test_read_only_child_env_never_contains_key(self):
        toolkit = SicToolkit(
            role="reader", allow_writes=False, rpc_url=FAKE_RPC, escrow=FAKE_ESCROW, usdc=FAKE_USDC,
            env={"SIC_PRIVATE_KEY": FAKE_KEY, "SIC_ALLOW_WRITES": "true"},
            command=["python", "-c", "pass"],
        )
        try:
            env = toolkit.child_env()
            self.assertNotIn("SIC_PRIVATE_KEY", env)
            self.assertEqual(env["SIC_MCP_ALLOW_WRITES"], "false")
            self.assertEqual(env["SIC_MCP_MAX_TASK_USDC"], "5")
            self.assertEqual(env["SIC_RPC_URL"], FAKE_RPC)
        finally:
            toolkit.close()

    def test_write_child_env_has_own_key_and_cap(self):
        toolkit, _ = make_toolkit(
            role="poster", allow_writes=True, private_key=FAKE_KEY, max_task_usdc="2.5",
            rpc_url=FAKE_RPC, escrow=FAKE_ESCROW, usdc=FAKE_USDC,
            command=["python", "-c", "pass"], client=None,
        )
        try:
            env = toolkit.child_env()
            self.assertEqual(env["SIC_PRIVATE_KEY"], FAKE_KEY)
            self.assertEqual(env["SIC_MCP_ALLOW_WRITES"], "true")
            self.assertEqual(env["SIC_MCP_MAX_TASK_USDC"], "2.5")
        finally:
            toolkit.close()

    def test_redact_secrets(self):
        text = f"boom key={FAKE_KEY} other=0x{'cd' * 32} done"
        out = redact_secrets(text, [FAKE_KEY])
        self.assertNotIn(FAKE_KEY, out)
        self.assertNotIn("cd" * 32, out)
        self.assertIn("0x[redacted]", out)

    def test_mcp_error_is_redacted(self):
        fake = FakeClient(error=f"reverted while using {FAKE_KEY}")
        toolkit, _ = make_toolkit(role="poster", allow_writes=True, private_key=FAKE_KEY, client=fake)
        with self.assertRaises(SicToolError) as ctx:
            toolkit.sic_claim("1")
        self.assertNotIn(FAKE_KEY, str(ctx.exception))
        self.assertIn("[redacted]", str(ctx.exception))


class TestArgumentValidation(unittest.TestCase):
    def test_task_id_validation(self):
        toolkit, client = make_toolkit(role="reader")
        for bad in ("0", "-1", "abc", ""):
            with self.assertRaises(SicPolicyError):
                toolkit.sic_read_task(bad)
        toolkit.sic_read_task("7")
        self.assertEqual(client.calls_for("sic_read_task")[-1], {"taskId": "7"})

    def test_quote_requires_exactly_one_amount(self):
        toolkit, client = make_toolkit(role="reader")
        with self.assertRaises(SicPolicyError):
            toolkit.sic_quote()
        with self.assertRaises(SicPolicyError):
            toolkit.sic_quote(amountUsdc="5", amount="5000000")
        toolkit.sic_quote(amountUsdc="5")
        self.assertEqual(client.calls_for("sic_quote")[-1], {"amountUsdc": "5"})

    def test_post_task_requires_spec_deadline_and_single_amount(self):
        toolkit, _ = make_toolkit(role="poster", allow_writes=True, private_key=FAKE_KEY)
        with self.assertRaises(SicPolicyError):
            toolkit.sic_post_task(spec="", amountUsdc="1", inSeconds="60")
        with self.assertRaises(SicPolicyError):
            toolkit.sic_post_task(spec="x", amountUsdc="1")
        with self.assertRaises(SicPolicyError):
            toolkit.sic_post_task(spec="x", amountUsdc="1", inSeconds="60", deadline="9999999999")
        with self.assertRaises(SicPolicyError):
            toolkit.sic_post_task(spec="x", amountUsdc="1", amount="1000000", inSeconds="60")


if __name__ == "__main__":
    unittest.main()
