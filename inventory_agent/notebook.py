"""Operator-only notebook utilities. These are never registered as model tools."""

from uuid import UUID

from .connection import secret


def _operate(query, parameters, database_url):
    import psycopg

    url = database_url if database_url is not None else secret("INVENTORY_OPERATOR_DATABASE_URL")
    try:
        with psycopg.connect(url) as connection:
            return connection.execute(query, parameters).fetchone()[0]
    except psycopg.Error:
        raise RuntimeError("Inventory operator RPC failed") from None


def reset_scenario(scenario, *, database_url=None):
    """Restore demo fixtures and return a new run UUID."""
    if scenario not in {"disruption", "anomaly", "consolidation", "budget", "injection"}:
        raise ValueError("Unknown scenario")
    return _operate("select inventory.reset_demo(%s)", (scenario,), database_url)


def advance_clock(run_id, days, *, database_url=None):
    """Advance the simulated date by whole days before receiving due orders."""
    if type(days) is not int or days <= 0:
        raise ValueError("Days must be a positive integer")
    return _operate("select inventory.advance_clock(%s,%s)", (UUID(str(run_id)), days), database_url)


def receive_due(run_id, *, database_url=None):
    """Receive sent orders that are due on the current simulated date."""
    return _operate("select inventory.receive_due(%s)", (UUID(str(run_id)),), database_url)
