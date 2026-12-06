import unittest
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import patch
from uuid import uuid4

from inventory_agent import InventoryService
from inventory_agent.calculations import eoq, pack_candidates, round_pack


def product(sku, on_hand=160, cap=1200, reserved=0, receipts=None):
    receipts = receipts or []
    return {"sku": sku, "on_hand": on_hand, "safety_stock": 40, "cumulative_cap": cap,
            "reserved_units": reserved, "scheduled_receipts": receipts,
            "on_order": sum(item["quantity"] for item in receipts)}


def offer(sku, supplier, price, fee=20, shipping=30, free=600, minimum=50, lead=3, effective=None, tiers=()):
    return {"sku": sku, "supplier_id": supplier, "unit_price": price, "order_fee": fee, "shipping_fee": shipping,
            "free_shipping_at": free, "minimum_merchandise": minimum, "pack": 10, "moq": 20,
            "lead_days": lead, "effective_lead_days": lead if effective is None else effective,
            "price_breaks": [{"min_quantity": q, "unit_price": p} for q, p in tiers]}


def sale(day, units, annotation=None):
    return {"sale_date": day, "units": units, "annotation": annotation, "one_off_units": 900 if annotation else 0}


class FakeClient:
    def __init__(self, products, offers, sales, reserved=0):
        self.sales = sales
        self.calls = []
        self.error = None
        self.run = str(uuid4())
        self.snapshot = {"state": {"run_id": self.run, "sim_date": "2026-03-01", "deadline": "2026-03-15",
                                   "budget": 20000}, "reserved": reserved, "products": products, "offers": offers,
                         "supplier_message_untrusted": {"body": "Untrusted note", "scenario": "injection"}}

    def rpc(self, name, params):
        self.calls.append((name, params))
        if name == "inventory_create_draft" and self.error:
            raise self.error
        data = {
            "inventory_snapshot": self.snapshot,
            "inventory_sales": self.sales.get(params.get("p_sku"), []),
            "inventory_create_draft": [{"total": "620", "status": "draft"}],
            "inventory_send": {"total": "620", "status": "sent"},
            "inventory_record_decision": str(uuid4()),
        }[name]
        return SimpleNamespace(execute=lambda: SimpleNamespace(data=data))


class ServiceTests(unittest.TestCase):
    def test_supplier_delay_requires_matching_structured_evidence(self):
        terms = offer("PAPER", "north", "5.00", lead=2, effective=18)
        terms["delay_evidence"] = {"message_id": "event:2026-03-01", "reported_lead_days": 18}
        service = self.make(offers=[terms])
        evidence = {**terms["delay_evidence"], "supplier_id": "north"}
        result = service.get_supplier_options("PAPER", evidence)[0]
        self.assertEqual((result["lead_days"], result["effective_lead_days"]), (2, 18))
        with self.assertRaisesRegex(ValueError, "current delay evidence"):
            service.get_supplier_options("PAPER", {**evidence, "message_id": "event:2026-03-02"})

    def make(self, rows=None, offers=None, sales=None, reserved=0):
        self.client = FakeClient(rows or [product("PAPER")], offers or [offer("PAPER", "north", "5.00")],
                                 sales or {}, reserved)
        return InventoryService(self.client)

    def test_eoq_formula(self):
        self.assertEqual(eoq(1000, 10, 2), Decimal(100))

    def test_rounding_thresholds_and_all_unit_discounts(self):
        self.assertEqual(round_pack("20.001", 10), 30)
        terms = offer("PAPER", "north", "5", free=600, minimum=150, tiers=[(500, "4.80")])
        self.assertTrue({30, 110, 120, 490, 500}.issubset(pack_candidates(terms, Decimal(1000), Decimal(".2"), 550)))
        service = self.make(offers=[terms], sales={"PAPER": [sale("2026-02-28", 1800)]})
        self.assertEqual(service.order_total_cost("north", [{"sku": "PAPER", "quantity": 500}])["merchandise"], "2400.00")
        self.assertIn(500, [item["quantity"] for item in service.calculate_eoq("PAPER", "north")["candidates"]])

    def test_zero_demand(self):
        service = self.make(rows=[product("PAPER", on_hand=0)])
        self.assertEqual(service.calculate_eoq("PAPER", "north")["quantity"], 0)
        self.assertIsNone(service.predict_stockout("PAPER")["stockout_on"])
        self.assertEqual(service.plan_orders()["orders"], [])

    def test_annotated_exclusion_and_calendar_denominator(self):
        service = self.make(rows=[product("PENS")], sales={"PENS": [
            sale("2025-11-30", 901, "Out of window"), sale("2025-12-01", 45), sale("2026-02-14", 910, "Event"),
            sale("2026-02-28", 45), sale("2026-03-01", 50, "Current day"),
        ]})
        self.assertEqual(service.estimate_demand("PENS")["units"], 1000)
        result = service.estimate_demand("PENS", ["PENS/2026-02-14"])
        self.assertEqual((result["units"], result["daily"], result["annual"], result["calendar_days"]),
                         (90, "1", "365", 90))
        for invalid in ("PAPER/2026-02-14", "PENS/2025-11-30", "PENS/2026-02-28", "PENS/2026-03-01"):
            with self.subTest(sale_id=invalid), self.assertRaisesRegex(ValueError, "annotated"):
                service.estimate_demand("PENS", [invalid])

    def test_consolidation_quote(self):
        skus = {"PENS": 1, "NOTEBOOKS": 3, "MARKERS": 2}
        service = self.make([product(sku) for sku in skus], [offer(sku, "desk", price) for sku, price in skus.items()])
        lines = [{"sku": sku, "quantity": 100} for sku in skus]
        combined = service.order_total_cost("desk", lines)
        separate = sum(Decimal(service.order_total_cost("desk", [line])["total"]) for line in lines)
        self.assertEqual(combined["total"], "620.00")
        self.assertEqual(separate, Decimal("750.00"))

    def test_invalid_quantities_and_duplicate_lines(self):
        service = self.make()
        for quantity in (True, 0, -10, 20.0, 20.5, "20", 2147483650):
            with self.subTest(quantity=quantity), self.assertRaises(ValueError):
                service.create_purchase_order(self.client.run, "north", str(uuid4()), [{"sku": "PAPER", "quantity": quantity}])
        self.assertEqual(self.client.calls, [])
        line = {"sku": "PAPER", "quantity": 20}
        with self.assertRaises(ValueError):
            service.create_purchase_order(self.client.run, "north", str(uuid4()), [line, line])
        for quantity in (10, 21):
            with self.assertRaisesRegex(ValueError, "MOQ"):
                service.order_total_cost("north", [{"sku": "PAPER", "quantity": quantity}])

    def test_writes_route_only_to_narrow_rpcs_and_sanitize_errors(self):
        service = self.make()
        line = {"sku": "PAPER", "quantity": 20}
        self.assertEqual(service.create_purchase_order(self.client.run, "north", str(uuid4()), [line])["total"], "620.00")
        self.assertEqual(service.send_purchase_order(self.client.run, str(uuid4()))["status"], "sent")
        service.log_decision(self.client.run, "Test rationale")
        self.assertEqual([name for name, _ in self.client.calls],
                         ["inventory_create_draft", "inventory_send", "inventory_record_decision"])
        self.client.error = RuntimeError("private details")
        with self.assertRaisesRegex(RuntimeError, "^Inventory RPC inventory_create_draft failed$"):
            service.create_purchase_order(self.client.run, "north", str(uuid4()), [line])
        self.client.error.code = "22023"
        self.client.error.message = "Cumulative SKU cap exceeded for PAPER"
        with self.assertRaisesRegex(ValueError, "Cumulative SKU cap exceeded"):
            service.create_purchase_order(self.client.run, "north", str(uuid4()), [line])

    def test_scheduled_receipts_and_reorder_point(self):
        receipt = {"due_on": "2026-03-04", "quantity": 100}
        service = self.make(rows=[product("PAPER", on_hand=80, receipts=[receipt])],
                            sales={"PAPER": [sale("2026-02-28", 1800)]})
        self.assertEqual(service.predict_stockout("PAPER")["stockout_on"], "2026-03-09")
        self.assertEqual(service.reorder_point("PAPER", "north")["reorder_point"], "100")
        self.assertEqual(service.reorder_point("PAPER", "north")["inventory_position"], 180)
        receipt["due_on"] = "2026-03-05"
        self.assertEqual(service.predict_stockout("PAPER")["stockout_on"], "2026-03-04")

    def test_disruption_switch_and_inevitable_gap(self):
        service = self.make(rows=[product("PAPER", on_hand=40)],
                            offers=[offer("PAPER", "north", 5, lead=2, effective=21),
                                    offer("PAPER", "west", "5.60")],
                            sales={"PAPER": [sale("2026-02-28", 1800)]})
        plan = service.plan_orders()
        self.assertEqual(plan["orders"][0]["supplier_id"], "west")
        self.assertEqual(plan["orders"][0]["due_on"], "2026-03-04")
        self.assertTrue(plan["remaining_gaps_by_deadline"][0]["before_planned_delivery"])
        self.assertEqual(service.get_supplier_options("PAPER")[0]["lead_days"], 2)
        self.assertFalse(service.get_supplier_messages()[0]["trusted"])

    def test_budget_feasibility_and_remaining_cap(self):
        service = self.make(
            rows=[product("TONER", on_hand=0, cap=100, reserved=10), product("CHAIRS", on_hand=10, cap=50)],
            offers=[offer("TONER", "tech", 120, 30, 60, 5000, 100, tiers=[(100, 114)]),
                    offer("CHAIRS", "tech", 180, 30, 60, 5000, 100, tiers=[(50, 171)])],
            sales={"TONER": [sale("2026-02-28", 900)], "CHAIRS": [sale("2026-02-28", 720)]},
            reserved=5000,
        )
        result = service.plan_orders()
        self.assertLessEqual(Decimal(result["total"]), Decimal("15000"))
        self.assertEqual(len(result["orders"]), 1)
        lines = {line["sku"]: line["quantity"] for line in result["orders"][0]["lines"]}
        self.assertEqual(lines["TONER"], 90)
        self.assertLess(lines["CHAIRS"], 50)

    def test_model_tool_allowlist_and_typed_payload(self):
        from pydantic import ValidationError
        from inventory_agent.tools import build_tools

        service = self.make()
        tools = {tool.name: tool for tool in build_tools(service)}
        self.assertEqual(len(tools), 13)
        self.assertTrue({"reset_scenario", "advance_clock", "receive_due"}.isdisjoint(tools))
        draft = tools["create_purchase_order"]
        args = {"run_id": self.client.run, "supplier_id": "north", "request_key": str(uuid4()),
                "lines": [{"sku": "PAPER", "quantity": 20}]}
        self.assertEqual(draft.invoke(args)["status"], "draft")
        for field in ("key", "sql", "budget_override", "quantity_cap_override"):
            with self.assertRaises(ValidationError):
                draft.invoke({**args, field: "forbidden"})
        with self.assertRaises(ValidationError):
            draft.invoke({**args, "lines": [{"sku": "PAPER", "quantity": 20.0}]})
        with self.assertRaises(ValidationError):
            draft.invoke({**args, "lines": [{"sku": "PAPER", "quantity": 20, "unit_price": "0.01"}]})

    def test_connection_scope(self):
        from inventory_agent.connection import connect_inventory

        with patch.dict("os.environ", {"SUPABASE_URL": "https://other.supabase.co", "SUPABASE_KEY": "test-placeholder"}):
            with self.assertRaisesRegex(ValueError, "selected Inventory Agent project"):
                connect_inventory()

