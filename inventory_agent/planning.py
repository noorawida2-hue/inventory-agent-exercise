"""Greedy urgency-first planning using one simulated basket per supplier."""

from datetime import date, timedelta

from .calculations import ZERO, basket, decimal, forecast, money, round_pack


def plan(snapshot, demands):
    state = snapshot["state"]
    today = date.fromisoformat(state["sim_date"])
    deadline = date.fromisoformat(state["deadline"])
    budget = max(ZERO, decimal(state["budget"]) - decimal(snapshot["reserved"]))
    outstanding = {}
    products = {}
    urgency = []
    for row in snapshot["products"]:
        sku = row["sku"]
        products[sku] = row
        receipts = row["scheduled_receipts"]
        first = forecast(today, row["on_hand"], demands[sku], receipts)
        outstanding[sku] = first
        if demands[sku]:
            urgency.append((first or date.max, sku))
    groups = {}
    quotes = {}
    lead_times = {}
    explanations = []
    total = ZERO

    for first, sku in sorted(urgency):
        row = products[sku]
        demand = decimal(demands[sku]) / 90
        options = [offer for offer in snapshot["offers"] if offer["sku"] == sku]
        in_window = sum(receipt["quantity"] for receipt in row["scheduled_receipts"]
                        if today.isoformat() <= receipt["due_on"] <= deadline.isoformat())
        days = max(0, (deadline - today).days + 1)
        need = max(ZERO, demand * days + row["safety_stock"] - row["on_hand"] - in_window)
        choices = []
        considered = []
        for offer in options:
            supplier = offer["supplier_id"]
            prior = groups.get(supplier, [])
            lead = max(offer["effective_lead_days"], lead_times.get(supplier, 0))
            due = today + timedelta(days=lead)
            evidence = {"supplier_id": supplier, "master_lead_days": offer["lead_days"],
                        "effective_lead_days": offer["effective_lead_days"], "basket_due_on": due.isoformat()}
            considered.append(evidence)
            if due > deadline:
                evidence["assessment"] = "Arrival after deadline"
                continue
            # Adding a slower line may not postpone a previously selected urgent line.
            if prior and lead > lead_times[supplier]:
                evidence["assessment"] = "Would delay a previously selected line"
                continue
            position = row["on_hand"] + row["on_order"]
            if first > deadline and position > demand * lead + row["safety_stock"]:
                evidence["assessment"] = "Stock above reorder point with no deadline stockout"
                continue
            pack = offer["pack"]
            cap = row["cumulative_cap"] - row["reserved_units"]
            target = max(offer["moq"], round_pack(need, pack))
            previous_cost = decimal(quotes[supplier]["total"]) if prior else ZERO
            evidence["assessment"] = "No feasible quantity under pack, minimum, cap and budget"
            for quantity in range(offer["moq"], cap + 1, pack):
                try:
                    quote = basket([*prior, (offer, quantity)])
                except ValueError:
                    continue
                change = decimal(quote["total"]) - previous_cost
                if total + change > budget:
                    continue
                evidence["assessment"] = "Feasible quantities evaluated"
                late_days = max(0, (due - first).days) if first != date.max else 0
                # First avoid missed days, then minimize unfilled need and excess units.
                rank = (late_days, max(0, target - quantity), max(0, quantity - target),
                        change, due, supplier)
                choices.append((rank, supplier, offer, quantity, quote, change, lead))
        if not choices:
            if first <= deadline or need:
                explanations.append({"sku": sku, "reason": "No eligible basket added",
                                     "supplier_options": considered})
            continue
        _, supplier, offer, quantity, quote, change, lead = min(choices, key=lambda choice: choice[0])
        groups.setdefault(supplier, []).append((offer, quantity))
        quotes[supplier] = quote
        lead_times[supplier] = lead
        total += change
        explanations.append({"sku": sku, "supplier_id": supplier, "quantity": quantity,
                             "master_lead_days": offer["lead_days"],
                             "effective_lead_days": offer["effective_lead_days"],
                             "lead_evidence": offer.get("delay_evidence") or (
                                 "Scenario override in the inventory snapshot"
                                 if offer["lead_days"] != offer["effective_lead_days"] else "Supplier master lead time"
                             ),
                             "supplier_options": considered})

    planned_receipts = {}
    orders = []
    for supplier, quote in sorted(quotes.items()):
        due = (today + timedelta(days=lead_times[supplier])).isoformat()
        orders.append({**quote, "due_on": due})
        for line in quote["lines"]:
            planned_receipts[line["sku"]] = {"due_on": due, "quantity": line["quantity"]}

    gaps = []
    for _, sku in sorted(urgency):
        row = products[sku]
        receipt = planned_receipts.get(sku)
        receipts = row["scheduled_receipts"] + ([receipt] if receipt else [])
        unfilled = forecast(today, row["on_hand"], demands[sku], receipts)
        if unfilled and unfilled <= deadline:
            gaps.append({"sku": sku, "stockout_on": unfilled.isoformat(),
                         "planned_delivery": receipt["due_on"] if receipt else None,
                         "before_planned_delivery": bool(receipt and unfilled.isoformat() < receipt["due_on"])})

    return {"run_id": state["run_id"], "deadline": deadline.isoformat(), "orders": orders, "total": money(total),
            "available_budget": money(budget), "remaining_budget": money(budget - total),
            "baseline_stockouts": {sku: day.isoformat() if day else None for sku, day in outstanding.items()},
            "remaining_gaps_by_deadline": gaps, "explanations": explanations,
            "method": "Urgency-first greedy heuristic; no global optimality guarantee"}

