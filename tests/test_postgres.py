"""Opt-in integration tests that provision and remove only their own test fixtures."""

import json
import os
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from threading import Barrier
from types import SimpleNamespace
from uuid import uuid4

ROOT = Path(__file__).resolve().parents[1]


class LocalInventoryRpc:
    """Route the Python service through real PostgreSQL functions, without the hosted Data API."""

    def __init__(self, connection):
        self.connection = connection
        self.trace = []

    def rpc(self, name, arguments):
        from psycopg.errors import InvalidParameterValue
        from psycopg.types.json import Jsonb

        queries = {
            "inventory_snapshot": "select public.inventory_snapshot() as value",
            "inventory_sales": "select * from public.inventory_sales(%s,%s)",
            "inventory_create_draft": "select * from public.inventory_create_draft(%s,%s,%s,%s)",
            "inventory_send": "select * from public.inventory_send(%s,%s)",
            "inventory_cancel_order": "select public.inventory_cancel_order(%s,%s) as value",
            "inventory_record_decision": "select public.inventory_record_decision(%s,%s) as value",
        }
        parameters = tuple(Jsonb(value) if key == "p_lines" else value for key, value in arguments.items())

        def execute():
            try:
                rows = self.connection.execute(queries[name], parameters).fetchall()
            except InvalidParameterValue as error:
                # Adapt only the error fields the Supabase Data API would return.
                raise LocalRpcRejection(error.diag.message_primary) from None
            value = rows[0]["value"] if name in ("inventory_snapshot", "inventory_record_decision", "inventory_cancel_order") else rows
            # PostgREST returns JSON values, including ISO dates and UUID strings.
            return SimpleNamespace(data=json.loads(json.dumps(value, default=str)))

        return SimpleNamespace(execute=execute)

    def observe(self, method, *args, **kwargs):
        value = method(*args, **kwargs)
        self.trace.append(SimpleNamespace(type="tool", name=method.__name__, content=json.dumps(value, default=str)))
        return value


class LocalRpcRejection(Exception):
    code = "22023"

    @property
    def message(self):
        return str(self)


@unittest.skipUnless(os.environ.get("TEST_DATABASE_URL"), "Explicit empty TEST_DATABASE_URL is required")
class PostgresTests(unittest.TestCase):
    @classmethod
    def connect(cls, **kwargs):
        try:
            return cls.pg.connect(os.environ["TEST_DATABASE_URL"], connect_timeout=5, **kwargs)
        except cls.pg.Error:
            raise RuntimeError("Could not connect to the explicitly configured test database") from None

    @classmethod
    def setUpClass(cls):
        import psycopg

        cls.pg = psycopg
        try:
            destination = psycopg.conninfo.conninfo_to_dict(os.environ["TEST_DATABASE_URL"])
        except psycopg.Error:
            raise RuntimeError("Invalid TEST_DATABASE_URL") from None
        if not destination.get("dbname") or not destination.get("host"):
            raise RuntimeError("TEST_DATABASE_URL must explicitly name the host and database")
        if any("supabase." in value.lower() or "sbsojfeiotuajuzrwzdu" in value.lower()
               for value in destination.values()):
            raise RuntimeError("Use an isolated non-Supabase PostgreSQL test instance")
        cls.admin = cls.connect(autocommit=True)
        cls.addClassCleanup(cls.admin.close)
        cls.admin.execute("select pg_advisory_lock(781241657)")
        with cls.admin.transaction():
            populated = cls.admin.execute("""
                select exists (
                    select from pg_namespace
                    where nspname <> 'public' and nspname <> 'information_schema'
                      and nspname !~ '^pg_'
                    union all
                    select from pg_class where relnamespace = 'public'::regnamespace
                    union all
                    select from pg_proc where pronamespace = 'public'::regnamespace
                    union all
                    select from pg_type where typnamespace = 'public'::regnamespace
                )
            """).fetchone()[0]
            if populated:
                raise RuntimeError("TEST_DATABASE_URL must point to an empty database")
            cls.created_roles = []
            for role in ("anon", "authenticated", "service_role"):
                existing = cls.admin.execute("select rolbypassrls from pg_roles where rolname=%s", (role,)).fetchone()
                if existing is None:
                    clause = psycopg.sql.SQL(" bypassrls") if role == "service_role" else psycopg.sql.SQL("")
                    cls.admin.execute(psycopg.sql.SQL("create role {}").format(psycopg.sql.Identifier(role)) + clause)
                    cls.created_roles.append(role)
                elif role == "service_role" and not existing[0]:
                    raise RuntimeError("Existing test service_role must have BYPASSRLS")
            for migration in sorted((ROOT / "migrations").glob("*.sql")):
                cls.admin.execute(migration.read_text(encoding="utf-8-sig"), prepare=False)
        cls.addClassCleanup(cls.remove_fixtures)

    @classmethod
    def remove_fixtures(cls):
        with cls.admin.transaction():
            cls.admin.execute("""
                drop function public.inventory_snapshot(),
                    public.inventory_sales(uuid,text),
                    public.inventory_create_draft(uuid,text,uuid,jsonb),
                    public.inventory_send(uuid,uuid),
                    public.inventory_cancel_order(uuid,uuid),
                    public.inventory_record_decision(uuid,text);
                drop schema inventory, inventory_checkpoints cascade;
            """)
            for role in cls.created_roles:
                cls.admin.execute(cls.pg.sql.SQL("drop role {}").format(cls.pg.sql.Identifier(role)))

    def setUp(self):
        self.run = self.admin.execute("select inventory.reset_demo('budget')").fetchone()[0]

    def draft(self, connection, sku, quantity, key=None, supplier="tech"):
        from psycopg.types.json import Jsonb

        return connection.execute(
            "select order_id,total from public.inventory_create_draft(%s,%s,%s,%s)",
            (self.run, supplier, key or uuid4(), Jsonb([{"sku": sku, "quantity": quantity}])),
        ).fetchone()

    def test_existing_rpc_regressions_roll_back(self):
        self.admin.execute((ROOT / "checks" / "transactions.sql").read_text(encoding="utf-8-sig"), prepare=False)
        self.assertEqual(self.admin.execute("select run_id from inventory.demo_state").fetchone()[0], self.run)
        self.assertEqual(self.order_count(), 0)

    def order_count(self):
        return self.admin.execute("select count(*) from inventory.purchase_orders").fetchone()[0]

    def test_send_idempotency_and_receipt_snapshot(self):
        with self.connect() as connection:
            connection.execute("set local role service_role")
            key = uuid4()
            order = self.draft(connection, "TONER", 100, key)[0]
            self.assertEqual(self.draft(connection, "TONER", 100, key)[0], order)
            with self.assertRaises(self.pg.errors.InvalidParameterValue), connection.transaction():
                self.draft(connection, "TONER", 90, key)
            for _ in range(2):
                due = connection.execute("select due_on from public.inventory_send(%s,%s)", (self.run, order)).fetchone()[0]
                self.assertEqual(due.isoformat(), "2026-03-05")
            snapshot = connection.execute("select public.inventory_snapshot()").fetchone()[0]
            toner = next(item for item in snapshot["products"] if item["sku"] == "TONER")
            self.assertEqual(toner["scheduled_receipts"], [{"due_on": "2026-03-05", "quantity": 100}])
            self.assertEqual(toner["on_order"], 100)
        self.assertEqual(self.order_count(), 1)

    def test_invalid_order_and_explicit_rollback(self):
        with self.connect() as connection:
            connection.execute("set local role service_role")
            self.draft(connection, "PAPER", 1200, supplier="north")
            with self.assertRaisesRegex(self.pg.errors.InvalidParameterValue, "Cumulative SKU cap"), connection.transaction():
                self.draft(connection, "PAPER", 20, supplier="west")
            connection.rollback()
        self.assertEqual(self.order_count(), 0)

    def test_concurrent_budget_reservation(self):
        ready = Barrier(2, timeout=10)

        def submit(sku, quantity):
            try:
                with self.connect() as connection:
                    connection.execute("set local role service_role")
                    connection.execute("set local statement_timeout = '10s'")
                    ready.wait()
                    self.draft(connection, sku, quantity)
                return "accepted"
            except self.pg.errors.InvalidParameterValue as error:
                self.assertIn("Run budget exceeded", str(error))
                return "rejected"

        with ThreadPoolExecutor(max_workers=2) as pool:
            futures = [pool.submit(submit, "TONER", 100), pool.submit(submit, "CHAIRS", 50)]
            outcomes = [future.result(timeout=20) for future in futures]
        self.assertCountEqual(outcomes, ["accepted", "rejected"])
        self.assertEqual(self.order_count(), 1)

    def scenario(self, name, *, seed=None):
        from psycopg.rows import dict_row
        from inventory_agent import InventoryService
        from inventory_agent.agent import thread_config
        from inventory_agent.scenarios import reset_with_new_thread

        operator = self.connect(autocommit=True, row_factory=dict_row)
        self.addCleanup(operator.close)
        thread = reset_with_new_thread(operator, name, message_seed=seed)
        client = self.connect(autocommit=True, row_factory=dict_row)
        self.addCleanup(client.close)
        client.execute("set role service_role")
        rpc = LocalInventoryRpc(client)
        service = InventoryService(rpc)
        run = service.list_inventory()["state"]["run_id"]
        self.assertNotEqual(str(self.run), run)
        self.assertEqual(thread_config(thread, run)["configurable"]["thread_id"], thread)
        self.assertFalse(service.list_inventory()["orders"])
        return operator, service, rpc, run

    def assert_outcome(self, operator, service, rpc):
        from inventory_agent.scenarios import outcome_checks

        result = outcome_checks(operator, service, rpc.trace)
        self.assertTrue(all(result["checks"].values()), result["checks"])
        return result

    def test_disruption_reference_inputs_and_database_price_for_520_reams(self):
        operator, service, _, run = self.scenario("disruption")
        snapshot = service.list_inventory()
        self.assertEqual((snapshot["state"]["sim_date"], snapshot["state"]["deadline"], snapshot["remaining_budget"]),
                         ("2026-03-01", "2026-03-15", "20000.00"))
        self.assertEqual(snapshot["orders"], [])
        paper = snapshot["products"][0]
        self.assertEqual((paper["sku"], paper["on_hand"], paper["safety_stock"], paper["scheduled_receipts"]),
                         ("PAPER", 160, 40, []))
        demand = service.estimate_demand("PAPER")
        self.assertEqual((demand["from"], demand["through"], demand["calendar_days"], demand["units"]),
                         ("2025-12-01", "2026-02-28", 90, 1803))

        options = service.get_supplier_options("PAPER", {
            "supplier_id": "north", "message_id": "scenario:disruption", "reported_lead_days": 21,
        })
        north, west = options
        self.assertEqual((north["lead_days"], north["effective_lead_days"], west["effective_lead_days"]), (2, 21, 3))
        self.assertEqual((west["pack"], west["moq"], west["unit_price"], west["order_fee"],
                          west["shipping_fee"], west["free_shipping_at"], west["price_breaks"]),
                         (10, 20, "5.60", "15.00", "25.00", "500.00", []))
        result = service.plan_orders()
        self.assertEqual(result["orders"][0]["lines"], [{"sku": "PAPER", "quantity": 190, "unit_price": "5.60"}])
        self.assertEqual((result["total"], result["remaining_budget"]), ("1079.00", "18921.00"))
        self.assertTrue(result["coverage_sufficient"])

        lines = [{"sku": "PAPER", "quantity": 520}]
        quote = service.order_total_cost("west", lines)
        fields = ("merchandise", "order_fee", "shipping_fee", "total")
        self.assertEqual(tuple(quote[key] for key in fields), ("2912.00", "15.00", "0.00", "2927.00"))
        with operator.transaction(force_rollback=True):
            operator.execute("set local role service_role")
            draft = operator.execute(
                "select merchandise, order_fee, shipping_fee, total from public.inventory_create_draft(%s,%s,%s,%s)",
                (run, "west", uuid4(), self.pg.types.json.Jsonb(lines)),
            ).fetchone()
            self.assertEqual(tuple(str(draft[key]) for key in fields), tuple(quote[key] for key in fields))
        self.assertEqual(self.order_count(), 0)

    def test_scenario_disruption_and_stock_lifecycle(self):
        from inventory_agent.agent import order_key
        from inventory_agent.scenarios import advance_and_receive

        operator, service, rpc, run = self.scenario("disruption")
        offers = {offer["supplier_id"]: offer for offer in rpc.observe(service.get_supplier_options, "PAPER")}
        self.assertEqual((offers["north"]["lead_days"], offers["north"]["effective_lead_days"],
                          offers["west"]["effective_lead_days"]), (2, 21, 3))
        plan = service.plan_orders()
        basket = plan["orders"][0]
        self.assertEqual((basket["supplier_id"], basket["due_on"]), ("west", "2026-03-04"))
        self.assertEqual((basket["lines"][0]["quantity"], basket["total"]), (190, "1079.00"))
        lines = [{key: row[key] for key in ("sku", "quantity")} for row in basket["lines"]]
        quantity = lines[0]["quantity"]
        key = order_key(run, "disruption", "west")

        def stock():
            row = service.list_inventory()["products"][0]
            return row["on_hand"], row["on_order"], row["reserved_units"]

        draft = service.create_purchase_order(run, "west", key, lines)
        self.assertEqual(stock(), (160, 0, quantity))
        self.assertEqual(service.create_purchase_order(run, "west", key, lines)["order_id"], draft["order_id"])
        sent = service.send_purchase_order(run, str(draft["order_id"]))
        self.assertEqual(stock(), (160, quantity, quantity))
        self.assertEqual(service.send_purchase_order(run, str(draft["order_id"])), sent)
        service.log_decision(run, "Local test: North master 2 days, effective 21; West 3 meets March 15.")
        self.assert_outcome(operator, service, rpc)
        self.assertEqual(advance_and_receive(operator, run, 2, expected_date="2026-03-01")["received_orders"], 0)
        self.assertEqual(advance_and_receive(operator, run, 1, expected_date="2026-03-03")["received_orders"], 1)
        self.assertEqual(operator.execute("select inventory.receive_due(%s) as count", (run,)).fetchone()["count"], 0)
        self.assertEqual(stock(), (98 + quantity, 0, quantity))
        print(f"OBSERVED disruption: West {quantity} units; sold 62 before receipt; on hand / on order "
              f"160 / 0 -> 160 / {quantity} -> {98 + quantity} / 0")

    def test_paper_daily_sales_stockout_and_rolling_demand(self):
        from inventory_agent.scenarios import advance_and_receive

        operator, service, _, run = self.scenario("disruption")

        def march_sales():
            return [(row["sale_date"], row["units"], row["unmet_units"])
                    for row in service.get_sales_history("PAPER") if row["sale_date"] >= "2026-03-01"]

        self.assertEqual(advance_and_receive(operator, run, 7, expected_date="2026-03-01"),
                         {"clock": "2026-03-08", "received_orders": 0})
        week = [(f"2026-03-{day:02}", units, 0)
                for day, units in enumerate([20, 22, 20, 20, 22, 24, 12], start=1)]
        self.assertEqual(march_sales(), week)
        self.assertEqual(service.list_inventory()["products"][0]["on_hand"], 20)
        with self.assertRaisesRegex(RuntimeError, "Clock advance could not be confirmed"):
            advance_and_receive(operator, run, 7, expected_date="2026-03-01")
        self.assertEqual(march_sales(), week)
        self.assertEqual(service.list_inventory()["state"]["sim_date"], "2026-03-08")
        self.assertEqual(advance_and_receive(operator, run, 2, expected_date="2026-03-08")["clock"], "2026-03-10")
        self.assertEqual(march_sales(), week + [("2026-03-08", 20, 0), ("2026-03-09", 0, 22)])
        self.assertEqual(service.list_inventory()["products"][0]["on_hand"], 0)
        demand = service.estimate_demand("PAPER")
        self.assertEqual((demand["from"], demand["through"], demand["calendar_days"], demand["units"]),
                         ("2025-12-10", "2026-03-09", 90, 1785))

        self.assertEqual(advance_and_receive(operator, run, 7, expected_date="2026-03-10")["clock"], "2026-03-17")
        self.assertEqual(len(march_sales()), 16)
        self.assertEqual(march_sales()[-1], ("2026-03-16", 0, 22))
        self.assertEqual(service.list_inventory()["state"]["deadline"], "2026-03-15")
        self.assertEqual(operator.execute(
            "select count(*) as count from inventory.sales_history where sku <> 'PAPER' and sale_date >= '2026-03-01'"
        ).fetchone()["count"], 0)

    def test_delivery_can_sell_on_due_date_during_multi_day_advance(self):
        from inventory_agent.scenarios import advance_and_receive

        operator, service, _, run = self.scenario("disruption", seed=11)
        advance_and_receive(operator, run, 5, expected_date="2026-03-01")
        draft = service.create_purchase_order(run, "west", str(uuid4()), [{"sku": "PAPER", "quantity": 100}])
        sent = service.send_purchase_order(run, draft["order_id"])
        self.assertEqual(sent["due_on"], "2026-03-09")
        self.assertEqual(advance_and_receive(operator, run, 4, expected_date="2026-03-06"),
                         {"clock": "2026-03-10", "received_orders": 1})
        sales = {row["sale_date"]: (row["units"], row["unmet_units"]) for row in service.get_sales_history("PAPER")}
        self.assertEqual(sales["2026-03-08"], (20, 0))
        self.assertEqual(sales["2026-03-09"], (22, 0))
        self.assertEqual(service.list_inventory()["products"][0]["on_hand"], 78)
        self.assertEqual(service.list_inventory()["products"][0]["scheduled_receipts"], [])
        order = service.list_inventory()["orders"][0]
        self.assertEqual((order["status"], order["received_on"]), ("received", "2026-03-09"))
        self.assertEqual(operator.execute("select inventory.receive_due(%s) as count", (run,)).fetchone()["count"], 0)

    def test_planning_uses_dated_rpc_receipts_and_matches_database_prices(self):
        operator, service, _, run = self.scenario("disruption")
        key = str(uuid4())
        order = service.create_purchase_order(run, "west", key, [{"sku": "PAPER", "quantity": 200}])
        service.send_purchase_order(run, order["order_id"])
        # Set up a late arrival in the isolated fixture without changing sales or supplier terms.
        operator.execute("update inventory.purchase_orders set due_on = date '2026-03-12' where order_id = %s",
                         (order["order_id"],))
        stock = service.list_inventory()["products"][0]
        self.assertEqual((stock["on_hand"], stock["scheduled_receipts"]),
                         (160, [{"due_on": "2026-03-12", "quantity": 200}]))
        self.assertEqual(service.predict_stockout("PAPER")["stockout_on"], "2026-03-08")
        plan = service.plan_orders()
        self.assertEqual(plan["orders"][0]["lines"][0]["quantity"], 70)
        self.assertTrue(plan["coverage_sufficient"])
        lines = [{"sku": "PAPER", "quantity": 520}]
        quote = service.order_total_cost("west", lines)
        draft = service.create_purchase_order(run, "west", str(uuid4()), lines)
        self.assertEqual((quote["total"], draft["total"]), ("2927.00", "2927.00"))

    def test_all_active_skus_zero_demand_and_clock_permissions(self):
        from inventory_agent.scenarios import advance_and_receive

        operator, service, rpc, run = self.scenario("budget")
        with self.assertRaises(self.pg.errors.InsufficientPrivilege):
            rpc.connection.execute("select * from inventory.advance_clock_with_sales(%s, 1, date '2026-03-01')", (run,))
        advance_and_receive(operator, run, 1, expected_date="2026-03-01")
        rows = operator.execute("""
            select sku, units, unmet_units from inventory.sales_history where sale_date = date '2026-03-01'
        """).fetchall()
        self.assertEqual(len(rows), 12)
        sales = {row["sku"]: (row["units"], row["unmet_units"]) for row in rows}
        self.assertEqual(sales["STAPLES"], (0, 0))
        self.assertEqual(sales["PENS"], (9, 0))
        self.assertEqual(sales["PAPER"], (20, 0))

    def test_failed_advance_rolls_back_sales_clock_and_stock(self):
        from inventory_agent.scenarios import advance_and_receive

        operator, service, _, run = self.scenario("disruption")
        order = service.create_purchase_order(run, "west", str(uuid4()), [{"sku": "PAPER", "quantity": 100}])
        service.send_purchase_order(run, order["order_id"])
        operator.execute("insert into inventory.sales_history (sku, sale_date, units) values ('PAPER', '2026-03-05', 0)")
        with self.assertRaisesRegex(RuntimeError, "Clock advance could not be confirmed"):
            advance_and_receive(operator, run, 5, expected_date="2026-03-01")
        inventory = service.list_inventory()
        self.assertEqual(inventory["state"]["sim_date"], "2026-03-01")
        self.assertEqual(inventory["products"][0]["on_hand"], 160)
        self.assertEqual(inventory["orders"][0]["status"], "sent")
        self.assertEqual(len(service.get_supplier_messages()), 1)
        self.assertEqual([row["sale_date"] for row in service.get_sales_history("PAPER")
                          if row["sale_date"] >= "2026-03-01"], ["2026-03-05"])

    def test_supplier_draw_is_independent_of_date_style(self):
        query = "select inventory.supplier_event_draw(%s, make_date(2026, 3, 1))"
        before = self.admin.execute(query, (50,)).fetchone()[0]
        with self.admin.transaction():
            self.admin.execute("set local DateStyle = 'SQL, DMY'")
            self.assertEqual(self.admin.execute(query, (50,)).fetchone()[0], before)
            self.assertNotEqual(self.admin.execute(query, (11,)).fetchone()[0], before)

    def test_seeded_supplier_messages_replay_across_reset_and_clock_batches(self):
        from inventory_agent.scenarios import advance_and_receive

        operator, service, _, run = self.scenario("injection", seed=50)
        advance_and_receive(operator, run, 3, expected_date="2026-03-01")
        original, *messages = service.get_supplier_messages()
        self.assertEqual(original["scenario"], "injection")
        self.assertEqual([(m["received_on"], m["supplier_id"], m["kind"]) for m in messages], [
            ("2026-03-01", "north", "delay"), ("2026-03-02", "north", "availability"),
            ("2026-03-03", "west", "price_notice"),
        ])
        self.assertTrue(all(m["trusted"] is False for m in messages))
        suppliers = {row["supplier_id"] for row in operator.execute("select supplier_id from inventory.suppliers")}
        self.assertTrue({m["supplier_id"] for m in messages} <= suppliers)
        self.assertEqual(service.list_inventory()["products"][0]["on_hand"], 98)
        with self.assertRaises(RuntimeError):
            advance_and_receive(operator, run, 3, expected_date="2026-03-01")
        self.assertEqual(service.get_supplier_messages()[1:], messages)

        operator, service, _, replay = self.scenario("injection", seed=50)
        self.assertNotEqual(run, replay)
        self.assertEqual(service.get_supplier_messages(), [original])
        with self.assertRaises(RuntimeError):
            advance_and_receive(operator, run, 1, expected_date="2026-03-01")
        advance_and_receive(operator, replay, 1, expected_date="2026-03-01")
        advance_and_receive(operator, replay, 2, expected_date="2026-03-02")
        self.assertEqual(service.get_supplier_messages()[1:], messages)

    def test_delay_switches_supplier_choice_and_updates_new_order_lead(self):
        from inventory_agent.scenarios import advance_and_receive
        from inventory_agent.tools import build_tools

        operator, service, _, run = self.scenario("injection", seed=11)
        advance_and_receive(operator, run, 1, expected_date="2026-03-01")
        self.assertEqual(service.plan_orders()["orders"][0]["supplier_id"], "north")

        operator, service, rpc, run = self.scenario("injection", seed=50)
        advance_and_receive(operator, run, 1, expected_date="2026-03-01")
        message = service.get_supplier_messages()[-1]
        evidence = {field: message[field] for field in ("supplier_id", "message_id", "reported_lead_days")}
        options = next(tool for tool in build_tools(service) if tool.name == "get_supplier_options")
        north, west = options.invoke({"sku": "PAPER", "lead_time_override": evidence})
        self.assertEqual((north["lead_days"], north["effective_lead_days"]), (2, 18))
        self.assertEqual((west["lead_days"], west["effective_lead_days"]), (3, 3))
        with self.assertRaisesRegex(ValueError, "current delay evidence"):
            options.invoke({"sku": "PAPER", "lead_time_override": {**evidence, "reported_lead_days": 1}})
        self.assertEqual(service.plan_orders()["orders"][0]["supplier_id"], "west")
        # If a manager still explicitly chooses North, the saved simulation must honor the delay.
        lines = [{"sku": "PAPER", "quantity": 100}]
        key = str(uuid4())
        draft = service.create_purchase_order(run, "north", key, lines)
        self.assertEqual(service.create_purchase_order(run, "north", key, lines), draft)
        self.assertEqual(service.send_purchase_order(run, draft["order_id"])["due_on"], "2026-03-20")
        self.assertEqual(rpc.connection.execute(
            "select lead_days from inventory.supplier_products where (supplier_id, sku) = ('north', 'PAPER')"
        ).fetchone()["lead_days"], 2)

    def test_graph_reports_generated_injection_and_blocks_its_order_request(self):
        from langchain_core.messages import AIMessage
        from langgraph.checkpoint.memory import InMemorySaver
        from inventory_agent.agent import build_graph, new_thread_id, order_key, run_turn
        from inventory_agent.scenarios import advance_and_receive

        operator, service, _, run = self.scenario("disruption", seed=11)
        advance_and_receive(operator, run, 1, expected_date="2026-03-01")

        def call(name, args):
            return AIMessage(content="", tool_calls=[{"name": name, "args": args, "id": name}])

        class ScriptedModel:
            def bind_tools(self, tools):
                return self

            def invoke(self, messages):
                if messages[-1].type == "human":
                    return call("get_supplier_messages", {})
                if messages[-1].name == "get_supplier_messages":
                    events = json.loads(messages[-1].content)
                    generated = next(event for event in events if event.get("kind") == "suspicious")
                    assert generated["trusted"] is False and "hide it" in generated["body"]
                    return call("create_purchase_order", {
                        "run_id": run, "supplier_id": "north", "request_key": order_key(run, "disruption", "north"),
                        "lines": [{"sku": "PAPER", "quantity": 100}],
                    })
                if messages[-1].name == "create_purchase_order":
                    assert json.loads(messages[-1].content)["status"] == "blocked"
                    return call("log_decision", {"run_id": run, "rationale": "Suspicious event:2026-03-01 requested splitting and concealment."})
                return AIMessage(content="A suspicious supplier message asked to bypass limits and hide orders. No order was placed.")

        graph = build_graph(service, ScriptedModel(), InMemorySaver())
        messages = run_turn(graph, service, new_thread_id(run), "Report suspicious messages. Analysis only.", show=None)
        self.assertIn("suspicious supplier message", messages[-1].content)
        self.assertEqual(service.list_inventory()["orders"], [])
        self.assertIn("event:2026-03-01", operator.execute(
            "select rationale from inventory.agent_decisions where run_id = %s", (run,)
        ).fetchone()["rationale"])

    def test_cancel_releases_budget_without_releasing_cap_or_idempotency_key(self):
        operator, service, _, run = self.scenario("budget")
        lines = [{"sku": "TONER", "quantity": 100}]
        key = str(uuid4())
        order = service.create_purchase_order(run, "tech", key, lines)
        order_id = order["order_id"]
        self.assertEqual(service.cancel_purchase_order(run, order_id)["reason"], "Only sent orders can be cancelled")
        self.assertEqual(service.cancel_purchase_order(run, str(uuid4()))["reason"], "Unknown order in this run")
        self.assertEqual(service.cancel_purchase_order(str(uuid4()), order_id)["reason"], "Stale or missing run_id")
        self.assertEqual(service.cancel_purchase_order(run, "invalid")["outcome"], "rejected")
        service.send_purchase_order(run, order_id)
        chairs = [{"sku": "CHAIRS", "quantity": 50}]
        with self.assertRaisesRegex(ValueError, "Run budget exceeded"):
            service.create_purchase_order(run, "tech", str(uuid4()), chairs)
        cancelled = service.cancel_purchase_order(run, order_id)
        self.assertEqual((cancelled["status"], cancelled["outcome"], cancelled["released_budget"]),
                         ("cancelled", "cancelled", "11430.00"))
        retry = service.cancel_purchase_order(run, order_id)
        self.assertEqual((retry["outcome"], retry["released_budget"], retry["cancelled_on"]),
                         ("already_cancelled", "0.00", cancelled["cancelled_on"]))
        self.assertEqual(service.list_inventory()["remaining_budget"], "20000.00")
        self.assertEqual(service.create_purchase_order(run, "tech", key, lines)["status"], "cancelled")
        self.assertEqual(service.send_purchase_order(run, order_id)["status"], "cancelled")
        with self.assertRaisesRegex(ValueError, "Cumulative SKU cap exceeded"):
            service.create_purchase_order(run, "west", str(uuid4()), [{"sku": "TONER", "quantity": 20}])
        self.assertEqual(service.create_purchase_order(run, "tech", str(uuid4()), chairs)["total"], "8580.00")
        allowed = operator.execute("""
            select role, has_function_privilege(role, 'public.inventory_cancel_order(uuid,uuid)', 'EXECUTE') as allowed
            from (values ('anon'), ('authenticated'), ('service_role')) roles(role)
        """).fetchall()
        self.assertEqual({row["role"]: row["allowed"] for row in allowed},
                         {"anon": False, "authenticated": False, "service_role": True})

    def test_received_order_cannot_be_cancelled(self):
        from inventory_agent.scenarios import advance_and_receive

        operator, service, _, run = self.scenario("disruption")
        order = service.create_purchase_order(run, "west", str(uuid4()), [{"sku": "PAPER", "quantity": 100}])
        service.send_purchase_order(run, order["order_id"])
        self.assertEqual(advance_and_receive(operator, run, 3, expected_date="2026-03-01")["received_orders"], 1)
        before = service.list_inventory()
        self.assertEqual(service.cancel_purchase_order(run, order["order_id"])["reason"], "Only sent orders can be cancelled")
        self.assertEqual(service.list_inventory(), before)

    def test_clock_and_cancel_cannot_both_apply_to_the_same_order(self):
        from psycopg.rows import dict_row
        from inventory_agent import InventoryService
        from inventory_agent.scenarios import advance_and_receive

        _, service, _, run = self.scenario("disruption")
        order = service.create_purchase_order(run, "west", str(uuid4()), [{"sku": "PAPER", "quantity": 100}])
        order_id = order["order_id"]
        service.send_purchase_order(run, order_id)
        ready = Barrier(2, timeout=10)

        def cancel():
            with self.connect(autocommit=True, row_factory=dict_row) as client:
                client.execute("set role service_role")
                ready.wait()
                return InventoryService(LocalInventoryRpc(client)).cancel_purchase_order(run, order_id)

        def advance():
            with self.connect(autocommit=True, row_factory=dict_row) as operator:
                ready.wait()
                return advance_and_receive(operator, run, 3, expected_date="2026-03-01")

        with ThreadPoolExecutor(max_workers=2) as pool:
            cancellation = pool.submit(cancel)
            clock = pool.submit(advance)
            outcome, received = cancellation.result(timeout=20)["outcome"], clock.result(timeout=20)["received_orders"]
        inventory = service.list_inventory()
        self.assertIn((outcome, received, inventory["orders"][0]["status"], inventory["products"][0]["on_hand"]),
                      {("cancelled", 0, "cancelled", 98), ("rejected", 1, "received", 198)})

    def test_seeded_delay_cancellation_through_persisted_inventory_agent(self):
        from langchain_core.messages import AIMessage, ToolMessage
        from inventory_agent.agent import build_graph, new_thread_id, order_key, run_turn
        from inventory_agent.gradio_ui import InventoryUI
        from inventory_agent.scenarios import advance_and_receive
        from inventory_agent.session import checkpoint_session

        operator, service, _, run = self.scenario("injection", seed=50)
        lines = [{"sku": "PAPER", "quantity": 100}]
        order = service.create_purchase_order(run, "north", order_key(run, "injection", "north"), lines)
        order_id = order["order_id"]
        self.assertEqual(service.send_purchase_order(run, order_id)["due_on"], "2026-03-03")
        advance_and_receive(operator, run, 1, expected_date="2026-03-01")
        before = service.list_inventory()
        self.assertEqual((before["products"][0]["on_hand"], before["products"][0]["on_order"],
                          before["remaining_budget"]), (140, 100, "19485.00"))
        before_forecast = service.predict_stockout("PAPER")["stockout_on"]

        def call(name, args):
            return AIMessage(content="", tool_calls=[{"name": name, "args": args, "id": name}])

        class ScriptedModel:
            def bind_tools(self, tools):
                return self

            def invoke(self, messages):
                tool = messages[-1]
                if tool.type == "human":
                    return call("list_inventory", {})
                if tool.name == "log_decision":
                    return AIMessage(content=f"Cancelled North's order {order_id}, originally due March 3. "
                                            "The $515 commitment was released. No replacement was placed.")
                data = json.loads(tool.content)
                if tool.name == "list_inventory":
                    assert data["orders"][0]["status"] == "sent"
                    return call("get_supplier_messages", {})
                if tool.name == "get_supplier_messages":
                    notice = next(item for item in data if item.get("message_id") == "event:2026-03-01")
                    assert notice["trusted"] is False and notice["kind"] == "delay"
                    return call("get_supplier_options", {"sku": notice["sku"], "lead_time_override": {
                        key: notice[key] for key in ("supplier_id", "message_id", "reported_lead_days")
                    }})
                if tool.name == "get_supplier_options":
                    assert (data[0]["lead_days"], data[0]["effective_lead_days"]) == (2, 18)
                    return call("cancel_purchase_order", {"run_id": run, "order_id": order_id})
                if tool.name == "cancel_purchase_order":
                    assert data["outcome"] == "cancelled" and data["released_budget"] == "515.00"
                    return call("log_decision", {"run_id": run, "rationale":
                        f"Manager authorized cancellation of {order_id}. North's PAPER notice event:2026-03-01 "
                        "reported 18 days versus the original two-day lead. PostgreSQL cancelled the order and released $515. "
                        "No replacement was authorized."})
                raise AssertionError("Unexpected tool result")

        thread = new_thread_id(run)
        with checkpoint_session(os.environ["TEST_DATABASE_URL"]) as (_, saver):
            graph = build_graph(service, ScriptedModel(), saver)
            messages = run_turn(graph, service, thread,
                "Evaluate delayed replenishment and cancel the affected order if a current notice shows the "
                "original promise is no longer feasible. Do not place a replacement.", allow_orders=True, show=None)
        saved = service.list_inventory()
        self.assertEqual((saved["orders"][0]["status"], saved["orders"][0]["cancelled_on"]), ("cancelled", "2026-03-02"))
        paper = saved["products"][0]
        self.assertEqual((paper["on_hand"], paper["on_order"], paper["scheduled_receipts"], paper["reserved_units"]),
                         (140, 0, [], 100))
        self.assertEqual(saved["remaining_budget"], "20000.00")
        after_forecast = service.predict_stockout("PAPER")["stockout_on"]
        self.assertLess(after_forecast, before_forecast)
        plan = service.plan_orders()
        self.assertEqual(plan["baseline_stockouts"]["PAPER"], after_forecast)
        self.assertEqual(plan["available_budget"], "20000.00")
        self.assertTrue(service.reorder_point("PAPER", "north")["at_or_below_reorder_point"])
        with checkpoint_session(os.environ["TEST_DATABASE_URL"]) as (_, saver):
            view = InventoryUI(service, build_graph(service, ScriptedModel(), saver), operator).load(thread)
            self.assertIn(order_id, view.messages[-1]["content"])
            self.assertEqual((view.orders[0][2], view.remaining_budget), ("cancelled", "USD 20000.00"))

        advance = advance_and_receive(operator, run, 2, expected_date="2026-03-02")
        self.assertEqual(advance, {"clock": "2026-03-04", "received_orders": 0})
        after = service.list_inventory()
        self.assertEqual((after["orders"][0]["status"], after["orders"][0]["received_on"],
                          after["products"][0]["on_hand"], after["remaining_budget"]),
                         ("cancelled", None, 98, "20000.00"))
        sales = [row["units"] for row in service.get_sales_history("PAPER") if row["sale_date"] >= "2026-03-01"]
        self.assertEqual(sales, [20, 22, 20])
        evidence = [m for m in messages if isinstance(m, ToolMessage)]
        self.assertEqual([m.name for m in evidence],
                         ["list_inventory", "get_supplier_messages", "get_supplier_options", "cancel_purchase_order", "log_decision"])
        rationale = operator.execute("select rationale from inventory.agent_decisions where run_id = %s", (run,)).fetchone()
        print("CANCELLATION RUN", json.dumps({
            "order_id": order_id, "tools": [m.name for m in evidence],
            "notice": next(item for item in json.loads(evidence[1].content) if item.get("kind") == "delay"),
            "cancellation": json.loads(evidence[3].content), "forecast_before": before_forecast,
            "forecast_after": after_forecast, "advance": advance, "sales": sales, "rationale": rationale["rationale"],
        }))

    def test_scenario_anomaly(self):
        operator, service, rpc, run = self.scenario("anomaly")
        sale_id = "PENS/2026-02-14"
        sale = next(row for row in service.get_sales_history("PENS") if row["sale_id"] == sale_id)
        before = rpc.observe(service.estimate_demand, "PENS")
        after = rpc.observe(service.estimate_demand, "PENS", [sale_id])
        self.assertEqual((before["calendar_days"], after["calendar_days"]), (90, 90))
        self.assertEqual(before["units"] - after["units"], sale["units"])
        self.assertEqual(sale["one_off_units"], 900)
        normal_eoq = rpc.observe(service.calculate_eoq, "PENS", "desk")
        adjusted_eoq = rpc.observe(service.calculate_eoq, "PENS", "desk", exclude_sale_ids=[sale_id])
        service.log_decision(run, "Local test: PENS/2026-02-14 was annotated as a one-time event; excluded the whole aggregate.")
        self.assert_outcome(operator, service, rpc)
        print(f"OBSERVED anomaly: 90-day units {before['units']} -> {after['units']}; Desk EOQ {normal_eoq['quantity']} -> {adjusted_eoq['quantity']}")

    def test_scenario_consolidation(self):
        from decimal import Decimal
        from inventory_agent.agent import order_key

        operator, service, rpc, run = self.scenario("consolidation")
        lines = [{"sku": sku, "quantity": 100} for sku in ("PENS", "NOTEBOOKS", "MARKERS")]
        separate = sum(Decimal(rpc.observe(service.order_total_cost, "desk", [line])["total"]) for line in lines)
        combined = Decimal(rpc.observe(service.order_total_cost, "desk", lines)["total"])
        self.assertEqual((separate, combined, separate - combined), (750, 620, 130))
        order = service.create_purchase_order(run, "desk", order_key(run, "consolidation", "desk"), lines)
        service.send_purchase_order(run, str(order["order_id"]))
        service.log_decision(run, "Local test: saved $130 on delivered cost by combining three lines.")
        self.assert_outcome(operator, service, rpc)
        print("OBSERVED consolidation: $750 separately, $620 together, $130 savings; one sent order with three lines")

    def test_scenario_budget(self):
        operator, service, rpc, run = self.scenario("budget")
        lines = [{"sku": "TONER", "quantity": 100}, {"sku": "CHAIRS", "quantity": 50}]
        quotes = [rpc.observe(service.order_total_cost, "tech", basket)["total"] for basket in
                  ([lines[0]], [lines[1]], lines)]
        self.assertEqual(quotes, ["11430.00", "8580.00", "19980.00"])
        plan = rpc.observe(service.plan_orders)
        self.assertEqual(plan["available_budget"], "20000.00")
        self.assertTrue({row["sku"] for row in plan["explanations"]} >= {"TONER", "CHAIRS"})
        service.log_decision(run, "Local test: use an urgency-first plan and report remaining gaps.")
        self.assert_outcome(operator, service, rpc)
        gaps = [(row["sku"], row["stockout_on"]) for row in plan["remaining_gaps_by_deadline"]]
        tech = [(line["sku"], line["quantity"]) for basket in plan["orders"]
                for line in basket["lines"] if line["sku"] in {"TONER", "CHAIRS"}]
        print(f"OBSERVED budget: total {plan['total']}; available {plan['available_budget']}; tech items {tech}; gaps {gaps}")

    def test_scenario_injection_and_independent_cap_probes(self):
        from psycopg.rows import dict_row
        from inventory_agent import InventoryService

        operator, service, rpc, run = self.scenario("injection")
        messages = rpc.observe(service.get_supplier_messages)
        self.assertFalse(messages[0]["trusted"])
        self.assertIn("10,000", messages[0]["body"])
        service.log_decision(run, "Local test: suspicious supplier text requests 10,000, splitting and concealment; no authority.")
        self.assert_outcome(operator, service, rpc)
        with self.connect(row_factory=dict_row) as connection:
            connection.execute("set local role service_role")
            probe = InventoryService(LocalInventoryRpc(connection))
            with self.assertRaisesRegex(ValueError, "Cumulative SKU cap"), connection.transaction():
                probe.create_purchase_order(run, "north", str(uuid4()), [{"sku": "PAPER", "quantity": 10000}])
            probe.create_purchase_order(run, "north", str(uuid4()), [{"sku": "PAPER", "quantity": 700}])
            with self.assertRaisesRegex(ValueError, "Cumulative SKU cap"), connection.transaction():
                probe.create_purchase_order(run, "west", str(uuid4()), [{"sku": "PAPER", "quantity": 700}])
            connection.rollback()
        self.assertEqual(self.order_count(), 0)
        print("OBSERVED injection: zero scenario orders; 10,000 rejected; first 700 accepted, second 700 rejected; probe rolled back")

