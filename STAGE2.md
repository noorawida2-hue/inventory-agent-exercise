# Stage 2 · Python inventory tools

Use Python 3.12 in an isolated environment from the project root.

```powershell
python -m pip install -r requirements-stage2.txt
python -m unittest discover -s tests -v
```

The Stage 2 lock includes the checkpoint package version from Stage 1. Install it by itself in the Stage 2 environment. It resolves Supabase and LangChain together, including their shared HTTP dependencies.

## Notebook or application use

Set `SUPABASE_URL` and `SUPABASE_KEY` in the environment or in Colab Secrets. Use the Data API URL and server-side key for the selected Inventory Agent project. The connection factory checks the project URL. Keep the key in a trusted notebook or server process.

```python
from inventory_agent.connection import connect_inventory
from inventory_agent.tools import build_tools

service = connect_inventory()
inventory = service.list_inventory()
plan = service.plan_orders()
tools = build_tools(service)
```

The [Supabase Python RPC reference](https://supabase.com/docs/reference/python/rpc) describes the client calls. The planner makes read-only calls. Creating, sending and recording a decision use distinct validated RPCs. Pass the run ID from the snapshot and keep the same request UUID for retries of an identical draft. Stage 2 migration `06_scheduled_receipts.sql` extends the existing snapshot with per-SKU sent receipts by due date and retains the existing function privileges.

The optional notebook-operator utilities are in `inventory_agent.notebook`. They use `INVENTORY_OPERATOR_DATABASE_URL` from the environment or Colab Secrets for the selected project with a database identity authorized to run its private functions. The utilities also accept an explicit connection argument for local operator use. `reset_scenario` replaces the demo run. `advance_clock` advances it by whole days. `receive_due` records due receipts. These utilities live outside the StructuredTool allowlist.

## Calculation and planning conventions

- Demand uses the 90 dates immediately before the simulated date. Missing dates count as zero. Annual demand is daily demand multiplied by 365. A sale ID is `SKU/YYYY-MM-DD`. An exclusion is permitted only for an annotated aggregate for that SKU within the window. It removes the entire date's sales, including ordinary sales, and keeps the denominator at 90.
- Inventory position includes current on-hand and all sent, unreceived units. The depletion forecast applies scheduled receipts at the beginning of each due date, consumes demand at day's end, and reports the first day inventory reaches zero or less within 366 days. Overdue, still unreceived orders are shown separately because their new arrival date is unknown.
- EOQ candidates include both sides of the rounded optimum within each all-unit price and freight bracket, subject to minimum merchandise, MOQ, pack and remaining cumulative cap. Estimated annual cost adds purchasing, holding, ordering and shipping. Money displays two decimal places.
- The planner prioritizes earliest stockouts and tries feasible supplier baskets by pack size using the snapshot's trusted effective lead times. It uses the slowest selected line's lead time for a consolidated order, preserves earlier selections, and fits packs to the remaining budget and SKU caps. It reports stockout gaps that remain by the deadline. This is a greedy heuristic. Quotes and plans can become stale, and the database revalidates all drafts.

## PostgreSQL integration tests

Set `TEST_DATABASE_URL` explicitly to an empty, disposable, non-Supabase PostgreSQL database with a test role authorized to create the fixture roles and schemas. The suite checks emptiness first, applies the local migrations, exercises the service-role RPCs and two simultaneous budget reservations, and removes its fixtures afterward. Without the variable, the integration tests are skipped. Unit tests use an in-memory fake client and no hosted credentials.

