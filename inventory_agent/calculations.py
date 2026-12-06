"""Pure inventory arithmetic shared by the service and its tests."""

from collections import defaultdict
from dataclasses import dataclass
from datetime import date, timedelta
from decimal import Decimal, InvalidOperation, ROUND_CEILING, ROUND_HALF_UP

CENT = Decimal("0.01")
ZERO = Decimal(0)
DEMAND_WINDOW_DAYS = 90


def decimal(value):
    try:
        result = Decimal(str(value))
    except InvalidOperation:
        raise ValueError("Expected a finite nonnegative number") from None
    if not result.is_finite() or result < 0:
        raise ValueError("Expected a finite nonnegative number")
    return result


def money(value):
    return format(value.quantize(CENT, rounding=ROUND_HALF_UP), ".2f")


def eoq(annual_demand, order_fee, holding_cost):
    demand, fee, holding = map(decimal, (annual_demand, order_fee, holding_cost))
    if not demand:
        return ZERO
    if not holding:
        raise ValueError("Positive demand requires a positive holding cost")
    return (2 * demand * fee / holding).sqrt()


def ceil_int(value):
    return int(value.to_integral_value(rounding=ROUND_CEILING))


def round_pack(value, pack):
    return ceil_int(decimal(value) / pack) * pack


def validate_quantity(quantity, offer):
    if type(quantity) is not int or quantity < offer["moq"] or quantity % offer["pack"]:
        raise ValueError("Quantity must be a positive integer satisfying MOQ and pack size")


def unit_price(offer, quantity):
    eligible = [tier for tier in offer["price_breaks"] if tier["min_quantity"] <= quantity]
    if eligible:
        return decimal(max(eligible, key=lambda tier: tier["min_quantity"])["unit_price"])
    return decimal(offer["unit_price"])


def basket(offer_lines):
    if not offer_lines:
        raise ValueError("An order requires at least one line")
    first = offer_lines[0][0]
    priced_lines = []
    seen = set()
    for offer, quantity in offer_lines:
        if offer["supplier_id"] != first["supplier_id"] or offer["sku"] in seen:
            raise ValueError("Use one supplier and unique SKU lines per basket")
        seen.add(offer["sku"])
        validate_quantity(quantity, offer)
        price = unit_price(offer, quantity)
        priced_lines.append((offer["sku"], quantity, price))
    merchandise = sum((quantity * price for _, quantity, price in priced_lines), ZERO)
    if merchandise < decimal(first["minimum_merchandise"]):
        raise ValueError("Supplier minimum merchandise not met")
    shipping = decimal(first["shipping_fee"]) if merchandise < decimal(first["free_shipping_at"]) else ZERO
    fee = decimal(first["order_fee"])
    return {
        "supplier_id": first["supplier_id"],
        "lines": [{"sku": sku, "quantity": quantity, "unit_price": money(price)}
                  for sku, quantity, price in priced_lines],
        "merchandise": money(merchandise),
        "order_fee": money(fee),
        "shipping_fee": money(shipping),
        "total": money(merchandise + fee + shipping),
    }


def pack_candidates(offer, annual, holding_rate, remaining):
    """Evaluate each price bracket on both sides of its constraints."""
    pack = offer["pack"]
    tiers = sorted(offer["price_breaks"], key=lambda tier: tier["min_quantity"])
    starts = [offer["moq"], *(tier["min_quantity"] for tier in tiers if tier["min_quantity"] > offer["moq"])]
    candidates = set()
    for index, start in enumerate(starts):
        low = round_pack(start, pack)
        next_start = starts[index + 1] - 1 if index + 1 < len(starts) else remaining
        high = min(next_start, remaining) // pack * pack
        if low > high:
            continue
        price = unit_price(offer, low)
        minimum = round_pack(decimal(offer["minimum_merchandise"]) / price, pack)
        free = round_pack(decimal(offer["free_shipping_at"]) / price, pack)
        for left, right, shipping in (
            (max(low, minimum), min(high, free - pack), decimal(offer["shipping_fee"])),
            (max(low, minimum, free), high, ZERO),
        ):
            if left > right:
                continue
            target = eoq(annual, decimal(offer["order_fee"]) + shipping, price * holding_rate)
            upper = round_pack(target, pack)
            lower = upper if target == upper else upper - pack
            candidates.update((left, right, max(left, min(right, lower)), max(left, min(right, upper))))
    return sorted(candidates)


@dataclass(frozen=True)
class ProjectedDay:
    day: date
    closing: int
    unmet: int


def project_stock(today, on_hand, demand_in_90_days, receipts, horizon):
    """Yield closing and unmet quantities scaled by 90. Receipts arrive before sales."""
    scheduled = defaultdict(int)
    for receipt in receipts:
        due = date.fromisoformat(receipt["due_on"])
        scheduled[due] += receipt["quantity"]
    balance = on_hand * DEMAND_WINDOW_DAYS
    for offset in range(horizon):
        current = today + timedelta(days=offset)
        balance += scheduled[current] * DEMAND_WINDOW_DAYS - demand_in_90_days
        yield ProjectedDay(current, max(0, balance), max(0, -balance))
        balance = max(0, balance)


def forecast(today, on_hand, demand_in_90_days, receipts, horizon=366):
    """Return the first day with unmet demand, including partial shortages."""
    return next((day.day for day in project_stock(today, on_hand, demand_in_90_days, receipts, horizon)
                 if day.unmet), None)

