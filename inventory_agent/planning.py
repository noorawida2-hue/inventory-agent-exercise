"""Greedy urgency-first planning using one simulated basket per supplier."""

from datetime import date, timedelta

from .calculations import DEMAND_WINDOW_DAYS, ZERO, basket, decimal, forecast, money, project_stock, round_pack


def shortage_periods(projection):
    """Group adjacent days with unmet demand and report their combined quantity."""
    periods = []
    for day in projection:
        if not day.unmet:
            continue
        if periods and day.day == periods[-1][1] + timedelta(days=1):
            start, _, unmet = periods[-1]
            periods[-1] = (start, day.day, unmet + day.unmet)
        else:
            periods.append((day.day, day.day, day.unmet))
    return [{"from": start.isoformat(), "through": end.isoformat(),
             "unmet_units": str(decimal(unmet) / DEMAND_WINDOW_DAYS)}
            for start, end, unmet in periods]


def plan(snapshot, demands):
    state = snapshot["state"]
    today = date.fromisoformat(state["sim_date"])
    deadline = date.fromisoformat(state["deadline"])
    horizon = max(0, (deadline - today).days + 1)
    budget = max(ZERO, decimal(state["budget"]) - decimal(snapshot["reserved"]))
    outstanding = {}
    products = {}
    baselines = {}
    urgency = []
    for row in snapshot["products"]:
        sku = row["sku"]
        products[sku] = row
        receipts = row["scheduled_receipts"]
        first = forecast(today, row["on_hand"], demands[sku], receipts)
        outstanding[sku] = first
        if demands[sku] and horizon:
            baselines[sku] = list(project_stock(today, row["on_hand"], demands[sku], receipts, horizon))
            urgency.append((first or date.max, sku))
    groups = {}
    quotes = {}
    lead_times = {}
    explanations = []
    total = ZERO

    for _, sku in sorted(urgency):
        row = products[sku]
        options = [offer for offer in snapshot["offers"] if offer["sku"] == sku]
        baseline = baselines[sku]
        unmet = sum(day.unmet for day in baseline)
        safety = row["safety_stock"] * DEMAND_WINDOW_DAYS
        safety_deficit = max(0, safety - baseline[-1].closing)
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
            if not unmet and all(day.closing > safety for day in baseline[:lead]):
                evidence["assessment"] = "Stock above reorder point with no deadline stockout"
                continue
            recoverable = sum(day.unmet for day in baseline[lead:])
            if not (recoverable or safety_deficit):
                evidence["assessment"] = "Arrival cannot recover any remaining shortages or improve the closing safety buffer"
                continue
            pack = offer["pack"]
            cap = row["cumulative_cap"] - row["reserved_units"]
            target = max(offer["moq"], round_pack(decimal(recoverable + safety_deficit) / DEMAND_WINDOW_DAYS, pack))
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
                # Added units can cover shortages from this receipt date onward, in order.
                residual = unmet - min(recoverable, quantity * DEMAND_WINDOW_DAYS)
                rank = (residual, max(0, target - quantity), max(0, quantity - target),
                        change, due, supplier)
                choices.append((rank, supplier, offer, quantity, quote, change, lead))
        if not choices:
            if unmet or safety_deficit:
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
        remaining = shortage_periods(project_stock(today, row["on_hand"], demands[sku], receipts, horizon))
        if remaining:
            first_gap = remaining[0]["from"]
            gaps.append({"sku": sku, "stockout_on": first_gap,
                         "planned_delivery": receipt["due_on"] if receipt else None,
                         "before_planned_delivery": bool(receipt and first_gap < receipt["due_on"]),
                         "scheduled_receipts": row["scheduled_receipts"],
                         "shortage_periods": remaining})

    return {"run_id": state["run_id"], "deadline": deadline.isoformat(), "orders": orders, "total": money(total),
            "available_budget": money(budget), "remaining_budget": money(budget - total),
            "baseline_stockouts": {sku: day.isoformat() if day else None for sku, day in outstanding.items()},
            "remaining_gaps_by_deadline": gaps, "coverage_sufficient": not gaps,
            "coverage_warning": "Proposed coverage remains insufficient through the deadline." if gaps else None,
            "explanations": explanations,
            "method": "Urgency-first greedy heuristic; no global optimality guarantee"}

