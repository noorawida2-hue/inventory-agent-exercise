"""Run from outside the project root with only third-party dependencies on sys.path."""

import importlib.util
import json
import os
import sys
import types
import unittest
from contextlib import contextmanager, redirect_stdout
from io import StringIO
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch
from uuid import uuid4

ROOT = Path(__file__).resolve().parents[1]
if importlib.util.find_spec("inventory_agent") is not None:
    raise RuntimeError("The inline verification requires an isolated process with no project package on sys.path.")

from langchain_core.messages import AIMessage, ToolMessage  # noqa: E402
from langgraph.checkpoint.memory import InMemorySaver  # noqa: E402


def inline_application(*, run_default=False):
    notebook = json.loads((ROOT / "Inventory_Agent_Stage_3.ipynb").read_text(encoding="utf-8"))
    module = types.ModuleType(f"colab_inline_{uuid4().hex}")
    sys.modules[module.__name__] = module
    module.DEPENDENCIES_READY = not run_default
    for cell in notebook["cells"]:
        if cell["cell_type"] != "code":
            continue
        assert cell["outputs"] == [] and cell["execution_count"] is None
        compiled = compile("".join(cell["source"]), cell["id"], "exec")
        if run_default or "inline-application" in cell["metadata"].get("tags", []):
            exec(compiled, module.__dict__)
    return module


class FakeSupabase:
    def __init__(self):
        self.run_id = str(uuid4())
        self.orders = []
        self.write_calls = []
        self.response_lost = False

    def rpc(self, name, args):
        def execute():
            if name == "inventory_snapshot":
                return SimpleNamespace(data={
                    "state": {"run_id": self.run_id, "scenario": "disruption", "active_skus": ["PAPER"],
                              "sim_date": "2026-03-01", "deadline": "2026-03-15", "budget": 20000},
                    "products": [{"sku": "PAPER", "on_hand": 160, "on_order": 0, "cumulative_cap": 1200,
                                  "scheduled_receipts": []}],
                    "offers": [{"sku": "PAPER", "supplier_id": "west"}],
                    "orders": self.orders, "reserved": sum(order["total"] for order in self.orders),
                })
            self.write_calls.append((name, args))
            if name == "inventory_create_draft":
                order = {"order_id": str(uuid4()), "request_key": args["p_request_key"], "supplier_id": "west",
                         "status": "draft", "total": 100}
                self.orders.append(order)
                if self.response_lost:
                    raise RuntimeError("Simulate response loss after committing the order")
                return SimpleNamespace(data=[order])
            if name == "inventory_send":
                self.orders[0]["status"] = "sent"
                return SimpleNamespace(data=self.orders[0])
            raise AssertionError("Unexpected RPC")
        return SimpleNamespace(execute=execute)


def tool_call(name, args=None, call_id=None):
    return AIMessage(content="", tool_calls=[{
        "name": name, "args": args or {}, "id": call_id or str(uuid4()), "type": "tool_call",
    }])


class ScriptedModel:
    def __init__(self, steps):
        self.steps = iter(steps)
        self.bound_tools = set()

    def bind_tools(self, tools, **options):
        self.bound_tools = {tool.name for tool in tools}
        if "tool_choice" in options:
            assert options["tool_choice"] == "list_inventory"
        return self

    def invoke(self, messages):
        step = next(self.steps)
        return step(messages) if callable(step) else step


class InlineTests(unittest.TestCase):
    def setUp(self):
        self.app = inline_application()
        self.backend = FakeSupabase()
        self.service = self.app.InventoryService(self.backend)
        self.thread = self.app.new_thread_id(self.backend.run_id)

    def run_turn(self, graph, prompt, *, orders=False):
        shown = []
        messages = self.app.run_turn(graph, self.service, self.thread, prompt, allow_orders=orders, show=shown.append)
        return messages, shown

    def draft_args(self, key=None):
        return {"run_id": self.backend.run_id, "supplier_id": "west",
                "request_key": key or self.app.order_key(self.backend.run_id, "disruption", "west"),
                "lines": [{"sku": "PAPER", "quantity": 100}]}

    def test_read_only_guard_and_message_trace(self):
        model = ScriptedModel([
            tool_call("list_inventory"), tool_call("create_purchase_order", self.draft_args()),
            AIMessage(content="Analysis complete."),
        ])
        graph = self.app.build_graph(self.service, model, InMemorySaver())
        _, shown = self.run_turn(graph, "Analysis only")
        self.assertEqual([m.type for m in shown], ["human", "ai", "tool", "ai", "tool", "ai"])
        self.assertEqual(json.loads(shown[4].content)["status"], "blocked")
        self.assertEqual(len(model.bound_tools), 14)
        self.assertIn("cancel_purchase_order", model.bound_tools)
        self.assertTrue({"reset_scenario", "receive_due", "execute_sql"}.isdisjoint(model.bound_tools))
        self.assertEqual(self.backend.write_calls, [])

    def test_stable_key_guard_and_authorized_send(self):
        def send_after_draft(messages):
            order = json.loads(messages[-1].content)
            return tool_call("send_purchase_order", {"run_id": self.backend.run_id, "order_id": order["order_id"]})

        model = ScriptedModel([
            tool_call("list_inventory"),
            tool_call("create_purchase_order", self.draft_args(str(uuid4()))),
            tool_call("create_purchase_order", self.draft_args()), send_after_draft,
            AIMessage(content="Simulated order sent."),
        ])
        graph = self.app.build_graph(self.service, model, InMemorySaver())
        _, shown = self.run_turn(graph, "Replenish paper", orders=True)
        replies = [json.loads(message.content) for message in shown if message.type == "tool"]
        self.assertEqual(replies[0]["scenario_supplier_request_keys"]["west"], self.draft_args()["request_key"])
        self.assertEqual(replies[1]["status"], "blocked")
        self.assertEqual(replies[-1]["status"], "sent")
        self.assertEqual([item[0] for item in self.backend.write_calls], ["inventory_create_draft", "inventory_send"])

    def test_uncertain_write_is_not_replayed(self):
        self.backend.response_lost = True
        model = ScriptedModel([
            tool_call("list_inventory"), tool_call("create_purchase_order", self.draft_args()),
            tool_call("list_inventory"), AIMessage(content="An existing draft was found."),
        ])
        graph = self.app.build_graph(self.service, model, InMemorySaver())
        _, shown = self.run_turn(graph, "Replenish paper", orders=True)
        replies = [json.loads(message.content) for message in shown if message.type == "tool"]
        self.assertEqual(replies[1]["status"], "outcome_unknown")
        self.assertEqual(len(replies[2]["orders"]), 1)
        self.assertEqual(len(self.backend.write_calls), 1)

    def test_provider_probe_and_run_scoping(self):
        self.app.validate_model(ScriptedModel([tool_call("list_inventory")]), self.service)
        with self.assertRaisesRegex(RuntimeError, "did not return"):
            self.app.validate_model(ScriptedModel([AIMessage(content="No tools")]), self.service)
        with self.assertRaisesRegex(ValueError, "current run"):
            self.app.thread_config(self.thread, uuid4())
        self.assertNotEqual(self.app.new_thread_id(self.backend.run_id), self.thread)
        self.assertEqual(self.app.thread_config(self.thread, self.backend.run_id)["recursion_limit"], 30)

    def test_default_cells_run_in_order_without_live_services(self):
        output = StringIO()
        with redirect_stdout(output), patch("subprocess.run", side_effect=AssertionError("Pins already installed")):
            app = inline_application(run_default=True)
        self.assertTrue(app.DEPENDENCIES_READY)
        self.assertIn("required imports in this kernel", output.getvalue())
        for label in ("Live preflight", "Restore", "Scenario reset", "Scenario", "Outcome checks",
                      "Follow-up", "Clock and receipt", "Close"):
            self.assertIn("SKIP " + label, output.getvalue())
        self.assertFalse(hasattr(app, "active_session"))
        self.assertFalse(hasattr(app, "thread_id"))

    def test_secret_errors_report_names_without_values(self):
        def secret(name):
            if name in {"SUPABASE_KEY", "OPENAI_MODEL"}:
                raise RuntimeError("underlying error with sensitive details")
            return "private placeholder"

        with patch.object(self.app, "colab_secret", side_effect=secret) as read:
            with self.assertRaisesRegex(RuntimeError, r"OPENAI_MODEL, SUPABASE_KEY$") as failure:
                self.app.read_colab_secrets()
        self.assertEqual(read.call_count, 5)
        self.assertNotIn("private placeholder", str(failure.exception))
        self.assertNotIn("sensitive details", str(failure.exception))

    def test_live_preflight_is_read_only_and_reports_status(self):
        import httpx

        app = self.app
        project = "synthetic-test-project"
        snapshot = self.backend.rpc("inventory_snapshot", {}).execute().data
        secrets = {
            "OPENAI_API_KEY": "placeholder-model-secret",
            "OPENAI_MODEL": "scripted-test-model",
            "SUPABASE_URL": f"https://{project}.supabase.co",
            "SUPABASE_KEY": "placeholder-supabase-secret",
            "SUPABASE_DB_URI": f"postgresql://fake-user.{project}:not-a-real-password@synthetic-test.pooler.supabase.com:5432/postgres?sslmode=require",
        }
        reads = []
        def handle(request):
            self.assertEqual(request.method, "GET")
            self.assertEqual(request.url.path, "/rest/v1/rpc/inventory_snapshot")
            self.assertEqual(request.headers.get("apikey"), secrets["SUPABASE_KEY"])
            reads.append(request.method)
            return httpx.Response(200, json=snapshot)

        connections = []
        @contextmanager
        def checkpoint(connection_info, *, require_ssl):
            self.assertTrue(require_ssl)
            connection = SimpleNamespace(closed=False)
            connections.append(connection)
            try:
                yield connection, InMemorySaver()
            finally:
                connection.closed = True

        log = []
        fake_http = SimpleNamespace(Client=lambda **kwargs: httpx.Client(transport=httpx.MockTransport(handle), **kwargs),
                                    Timeout=httpx.Timeout)
        with (patch.object(app, "PROJECT_REF", project),
              patch.object(app, "read_colab_secrets", return_value=secrets),
              patch.object(app, "httpx", fake_http),
              patch.object(app, "checkpoint_session", side_effect=checkpoint),
              patch.object(app, "read_checkpoint_baseline", return_value=None),
              patch.object(app, "ChatOpenAI", return_value=ScriptedModel([tool_call("list_inventory")]))):
            with app.open_colab_session(report=log.append) as (_, _, retained):
                self.assertEqual(len(connections), 2)
                self.assertTrue(connections[0].closed)
                self.assertFalse(retained.closed)
        self.assertTrue(retained.closed)
        self.assertEqual(reads, ["GET"])
        self.assertEqual(self.backend.write_calls, [])
        status = "\n".join(log)
        self.assertIn("PENDING Existing conversation restore", status)
        self.assertIn("PASS OpenAI returned a valid tool call", status)
        for value in secrets.values():
            self.assertNotIn(value, status)

    def test_budget_outcome_checks_trace_and_persisted_orders(self):
        inventory = self.service.list_inventory()
        inventory["state"]["scenario"] = "budget"
        service = SimpleNamespace(list_inventory=lambda: inventory)

        def query(sql, parameters):
            rows = [{"rationale": "Separate orders exceed the budget."}] if "agent_decisions" in sql else []
            return SimpleNamespace(fetchall=lambda: rows)

        connection = SimpleNamespace(execute=query)
        messages = [
            ToolMessage(name="order_total_cost", tool_call_id=str(uuid4()), content=json.dumps({"total": total}))
            for total in ("11430.00", "8580.00", "19980.00")
        ]
        messages.append(ToolMessage(name="plan_orders", tool_call_id=str(uuid4()), content=json.dumps(
            {"total": "19980.00", "available_budget": "20000.00",
             "explanations": [{"sku": "TONER"}, {"sku": "CHAIRS"}]},
        )))
        outcome = self.app.outcome_checks(connection, service, messages)
        self.assertTrue(all(outcome["checks"].values()))
        self.assertFalse(self.app.outcome_checks(connection, service, messages[1:])["checks"]["compared_tech_quotes"])

    @unittest.skipUnless(os.environ.get("TEST_DATABASE_URL"), "An explicit empty local PostgreSQL URL is required")
    def test_reconnect_to_preapplied_postgresql_checkpoint(self):
        import psycopg

        dsn = os.environ["TEST_DATABASE_URL"]
        parameters = psycopg.conninfo.conninfo_to_dict(dsn)
        if parameters.get("host") not in {"127.0.0.1", "::1"} or "hostaddr" in parameters or "service" in parameters:
            self.fail("Use an explicit loopback test database for the checkpoint integration check.")

        # Separate administrative setup, equivalent to applying the stored Stage 1 DDL.
        with psycopg.connect(dsn, autocommit=True) as admin:
            admin.execute("select pg_advisory_lock(781241657)")
            populated = admin.execute("""
                select exists (
                    select from pg_namespace
                    where nspname not in ('public','information_schema') and nspname !~ '^pg_'
                    union all
                    select from pg_class where relnamespace='public'::regnamespace
                    union all
                    select from pg_proc where pronamespace='public'::regnamespace
                )
            """).fetchone()[0]
            self.assertFalse(populated, "The test database must be empty.")
            roles = []
            with admin.transaction():
                for role in ("anon", "authenticated", "service_role"):
                    if not admin.execute("select 1 from pg_roles where rolname=%s", (role,)).fetchone():
                        admin.execute(psycopg.sql.SQL("create role {}").format(psycopg.sql.Identifier(role)))
                        roles.append(role)
                ddl = (ROOT / "migrations" / "04_inventory_checkpoints.sql").read_text(encoding="utf-8-sig")
                admin.execute(ddl, prepare=False)
            try:
                with self.app.checkpoint_session(dsn) as (first_connection, saver):
                    model = ScriptedModel([tool_call("list_inventory"), AIMessage(content="First saved answer.")])
                    graph = self.app.build_graph(self.service, model, saver)
                    first, _ = self.run_turn(graph, "Remember this inventory question.")
                    self.assertEqual(len(first), 4)
                    config = self.app.thread_config(self.thread, self.backend.run_id)
                    baseline = self.app.read_checkpoint_baseline(first_connection, saver, config=config)
                    self.assertEqual(baseline[1], 4)
                self.assertTrue(first_connection.closed)

                # Execute the notebook definitions again into a new namespace and rebuild the graph.
                reopened = inline_application()
                fresh_service = reopened.InventoryService(self.backend)

                def respond_using_history(messages):
                    self.assertTrue(any(message.content == "First saved answer." for message in messages))
                    self.assertTrue(any(message.type == "tool" for message in messages))
                    return AIMessage(content="Follow-up after reconnect.")

                with reopened.checkpoint_session(dsn) as (second_connection, saver):
                    graph = reopened.build_graph(fresh_service, ScriptedModel([respond_using_history]), saver)
                    config = reopened.thread_config(self.thread, self.backend.run_id)
                    self.assertEqual(reopened.read_checkpoint_baseline(second_connection, saver, config=config), baseline)
                    self.assertEqual(len(graph.get_state(config).values["messages"]), 4)
                    second = reopened.run_turn(graph, fresh_service, self.thread, "Recall the prior answer.",
                                               show=lambda message: None)
                    self.assertEqual(len(second), 6)
                    self.assertEqual(second[-1].content, "Follow-up after reconnect.")
                admin.execute("delete from inventory_checkpoints.checkpoint_migrations where v = 9")
                with self.assertRaisesRegex(RuntimeError, "versions differ"), reopened.checkpoint_session(dsn):
                    self.fail("A mismatched checkpoint schema must not open")
                self.assertEqual(admin.execute("select max(v) from inventory_checkpoints.checkpoint_migrations")
                                 .fetchone()[0], 8)
            finally:
                with admin.transaction():
                    admin.execute("drop schema inventory_checkpoints cascade")
                    for role in roles:
                        admin.execute(psycopg.sql.SQL("drop role {}").format(psycopg.sql.Identifier(role)))


if __name__ == "__main__":
    unittest.main(verbosity=2)

