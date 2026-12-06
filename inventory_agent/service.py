"""Credential-free service logic. The injected client owns authentication."""

from datetime import date, timedelta
from decimal import localcontext
from uuid import UUID

from .calculations import (
    DEMAND_WINDOW_DAYS, ZERO, basket, decimal, forecast, money, pack_candidates, project_stock, unit_price,
)


class InventoryService:
    def __init__(self, client):
        self._client = client

    def _rpc(self, name, params=None):
        try:
            return self._client.rpc(name, params or {}).execute().data
        except Exception as error:
            # Never leak connection strings, request headers, or arbitrary backend details.
            code = getattr(error, "code", "")
            reason = str(getattr(error, "message", ""))
            safe = ("Cumulative SKU cap exceeded", "Run budget exceeded", "Idempotency key already used",
                    "Stale or missing run_id", "Supplier minimum merchandise not met", "Invalid supplier, pack or MOQ",
                    "Unknown order in this run", "Only sent orders can be cancelled")
            rejection = next((label for label in safe if reason.startswith(label)), None)
            if code == "22023" and rejection:
                raise ValueError(rejection) from None
            raise RuntimeError(f"Inventory RPC {name} failed") from None

    def _snapshot(self):
        data = self._rpc("inventory_snapshot")
        if not data or "state" not in data:
            raise RuntimeError("Inventory snapshot is unavailable")
        if any("scheduled_receipts" not in product for product in data["products"]):
            raise RuntimeError("Stage 2 scheduled-receipt migration is required")
        return data

    @staticmethod
    def _product(snapshot, sku):
        for product in snapshot["products"]:
            if product["sku"] == sku:
                return product
        raise ValueError("Unknown or inactive SKU")

    @staticmethod
    def _offers(snapshot, sku):
        return [offer for offer in snapshot["offers"] if offer["sku"] == sku]

    def list_inventory(self):
        snapshot = self._snapshot()
        state = snapshot["state"]
        return {
            "state": {**state, "budget": money(decimal(state["budget"]))},
            "remaining_budget": money(max(ZERO, decimal(state["budget"]) - decimal(snapshot["reserved"]))),
            "products": [{**row, "inventory_position": row["on_hand"] + row["on_order"]} for row in snapshot["products"]],
            "orders": [self._order_result(order) for order in snapshot.get("orders", [])],
            "supplier_ids": sorted({offer["supplier_id"] for offer in snapshot["offers"]}),
        }

    def _sales(self, snapshot, sku):
        self._product(snapshot, sku)
        rows = self._rpc("inventory_sales", {"p_run_id": snapshot["state"]["run_id"], "p_sku": sku})
        return [{**row, "sale_id": f"{sku}/{row['sale_date']}"} for row in rows]

    def get_sales_history(self, sku):
        return self._sales(self._snapshot(), sku)

    def get_supplier_options(self, sku, lead_time_override=None):
        snapshot = self._snapshot()
        self._product(snapshot, sku)
        offers = self._offers(snapshot, sku)
        if lead_time_override is not None:
            offer = self._offer(snapshot, sku, lead_time_override["supplier_id"])
            evidence = {key: lead_time_override[key] for key in ("message_id", "reported_lead_days")}
            if offer.get("delay_evidence") != evidence:
                raise ValueError("Lead-time override must match the current delay evidence for this supplier and SKU")
        fields = ("unit_price", "order_fee", "shipping_fee", "free_shipping_at", "minimum_merchandise")
        return [
            {**offer, **{field: money(decimal(offer[field])) for field in fields},
             "price_breaks": [{**tier, "unit_price": money(decimal(tier["unit_price"]))} for tier in offer["price_breaks"]]}
            for offer in offers
        ]

    def get_supplier_messages(self):
        snapshot = self._snapshot()
        message = snapshot["supplier_message_untrusted"]
        if message and message.get("scenario") == "disruption":
            message = {**message, "message_id": "scenario:disruption", "sku": "PAPER",
                       "kind": "delay", "reported_lead_days": 21}
        messages = ([message] if message else []) + snapshot.get("supplier_events_untrusted", [])
        return [{**item, "trusted": False} for item in messages]

    def _demand(self, snapshot, sku, exclude_sale_ids=()):
        today = date.fromisoformat(snapshot["state"]["sim_date"])
        start = today - timedelta(days=90)
        rows = [row for row in self._sales(snapshot, sku)
                if start <= date.fromisoformat(row["sale_date"]) < today]
        eligible = {row["sale_id"] for row in rows if row["annotation"]}
        excluded = set(exclude_sale_ids)
        if not excluded <= eligible:
            raise ValueError("Exclusions must be annotated in-window sale IDs for this SKU")
        units = sum(row["units"] for row in rows if row["sale_id"] not in excluded)
        return units, start, today

    def estimate_demand(self, sku, exclude_sale_ids=()):
        units, start, today = self._demand(self._snapshot(), sku, exclude_sale_ids)
        with localcontext() as context:
            context.prec = 34
            return {"sku": sku, "from": start.isoformat(), "through": (today - timedelta(days=1)).isoformat(),
                    "units": units, "calendar_days": 90, "daily": str(decimal(units) / 90),
                    "annual": str(decimal(units * 365) / 90), "excluded_sale_ids": sorted(set(exclude_sale_ids))}

    def calculate_eoq(self, sku, supplier_id, holding_rate="0.20", exclude_sale_ids=()):
        snapshot = self._snapshot()
        product = self._product(snapshot, sku)
        offer = self._offer(snapshot, sku, supplier_id)
        units, _, _ = self._demand(snapshot, sku, exclude_sale_ids)
        basis = {"sku": sku, "supplier_id": supplier_id, "excluded_sale_ids": sorted(set(exclude_sale_ids))}
        if not units:
            return {**basis, "quantity": 0, "candidates": [], "annual_total": "0.00"}
        rate = decimal(holding_rate)
        if not rate:
            raise ValueError("Holding rate must be positive")
        remaining = product["cumulative_cap"] - product["reserved_units"]
        with localcontext() as context:
            context.prec = 34
            annual = decimal(units * 365) / 90
            choices = []
            for quantity in pack_candidates(offer, annual, rate, remaining):
                quote = basket([(offer, quantity)])
                price = unit_price(offer, quantity)
                fees = decimal(quote["order_fee"]) + decimal(quote["shipping_fee"])
                annual_total = annual * price + annual / quantity * fees + decimal(quantity) / 2 * price * rate
                choices.append((annual_total, quantity, quote))
            choices.sort(key=lambda item: (item[0], item[1]))
            if not choices:
                return {**basis, "quantity": None, "candidates": [], "reason": "No feasible pack within the cumulative cap"}
            total, quantity, quote = choices[0]
            return {**basis, "quantity": quantity, "annual_total": money(total), "order": quote,
                    "candidates": [{"quantity": q, "annual_total": money(t)} for t, q, _ in choices]}

    @staticmethod
    def _offer(snapshot, sku, supplier_id):
        for offer in snapshot["offers"]:
            if offer["sku"] == sku and offer["supplier_id"] == supplier_id:
                return offer
        raise ValueError("No offer for this SKU and supplier")

    def reorder_point(self, sku, supplier_id, exclude_sale_ids=()):
        snapshot = self._snapshot()
        row = self._product(snapshot, sku)
        offer = self._offer(snapshot, sku, supplier_id)
        units, _, today = self._demand(snapshot, sku, exclude_sale_ids)
        lead = offer["effective_lead_days"]
        receipts = row["scheduled_receipts"]
        days = list(project_stock(today, row["on_hand"], units, receipts, lead))
        safety = row["safety_stock"] * DEMAND_WINDOW_DAYS
        breach = next((day.day for day in days if day.closing <= safety), None)
        stockout = forecast(today, row["on_hand"], units, receipts)
        arrival = today + timedelta(days=lead)
        position = row["on_hand"] + sum(r["quantity"] for r in receipts if r["due_on"] == today.isoformat())
        return {
            "reorder_point": str(decimal(units * lead) / DEMAND_WINDOW_DAYS + row["safety_stock"]),
            "inventory_position": position,
            "lead_days": lead,
            "master_lead_days": offer["lead_days"],
            "earliest_replenishment_on": arrival.isoformat(),
            "minimum_on_hand_before_replenishment": str(decimal(min(day.closing for day in days)) / DEMAND_WINDOW_DAYS),
            "safety_threshold_reached_on": breach.isoformat() if breach else None,
            "projected_stockout_on": stockout.isoformat() if stockout else None,
            "at_or_below_reorder_point": breach is not None,
            "explanation": (
                f"Projected stock reaches or falls below the safety buffer on {breach}, before replenishment can arrive."
                if breach else "Projected stock stays above the safety buffer until replenishment can arrive."
            ),
        }

    def predict_stockout(self, sku, exclude_sale_ids=()):
        snapshot = self._snapshot()
        row = self._product(snapshot, sku)
        units, _, today = self._demand(snapshot, sku, exclude_sale_ids)
        stockout = forecast(today, row["on_hand"], units, row["scheduled_receipts"])
        return {"sku": sku, "stockout_on": stockout.isoformat() if stockout else None, "horizon_days": 366,
                "overdue_receipts": [receipt for receipt in row["scheduled_receipts"] if receipt["due_on"] < today.isoformat()]}

    def order_total_cost(self, supplier_id, lines):
        snapshot = self._snapshot()
        return basket([(self._offer(snapshot, line["sku"], supplier_id), line["quantity"]) for line in lines])

    def plan_orders(self, exclude_sale_ids=None):
        from .planning import plan

        snapshot = self._snapshot()
        exclusions = exclude_sale_ids or {}
        for sku in exclusions:
            self._product(snapshot, sku)
        demands = {row["sku"]: self._demand(snapshot, row["sku"], exclusions.get(row["sku"], ()))[0]
                   for row in snapshot["products"]}
        return plan(snapshot, demands)

    def create_purchase_order(self, run_id, supplier_id, request_key, lines):
        payload = []
        seen = set()
        for line in lines:
            sku, quantity = line["sku"], line["quantity"]
            if (set(line) != {"sku", "quantity"} or sku in seen or type(quantity) is not int
                    or not 1 <= quantity <= 2147483647):
                raise ValueError("Use unique SKU lines with positive integer quantities")
            seen.add(sku)
            payload.append({"sku": sku, "quantity": quantity})
        if not 1 <= len(payload) <= 12:
            raise ValueError("Expected 1 to 12 SKU lines")
        return self._order_result(self._rpc("inventory_create_draft", {
            "p_run_id": str(UUID(run_id)), "p_supplier_id": supplier_id,
            "p_request_key": str(UUID(request_key)), "p_lines": payload,
        }))

    def send_purchase_order(self, run_id, order_id):
        return self._order_result(self._rpc("inventory_send", {
            "p_run_id": str(UUID(run_id)), "p_order_id": str(UUID(order_id)),
        }))

    def cancel_purchase_order(self, run_id, order_id):
        try:
            run_id, order_id = str(UUID(run_id)), str(UUID(order_id))
        except (ValueError, TypeError, AttributeError):
            return {"outcome": "rejected", "reason": "Use valid run and purchase-order UUIDs"}
        try:
            result = self._rpc("inventory_cancel_order", {"p_run_id": run_id, "p_order_id": order_id})
        except ValueError as error:
            return {"run_id": run_id, "order_id": order_id, "outcome": "rejected", "reason": str(error)}
        if not isinstance(result, dict) or result.get("status") != "cancelled":
            raise RuntimeError("Unexpected purchase order cancellation result")
        return {**result, "released_budget": money(decimal(result["released_budget"]))}

    @staticmethod
    def _order_result(data):
        row = data[0] if isinstance(data, list) and len(data) == 1 else data
        if not isinstance(row, dict):
            raise RuntimeError("Unexpected purchase order result")
        return {**row, **{key: money(decimal(row[key]))
                         for key in ("merchandise", "order_fee", "shipping_fee", "total") if key in row}}

    def log_decision(self, run_id, rationale):
        if not 1 <= len(rationale) <= 4000:
            raise ValueError("Rationale must contain 1 to 4000 characters")
        return self._rpc("inventory_record_decision", {"p_run_id": str(UUID(run_id)), "p_rationale": rationale})

