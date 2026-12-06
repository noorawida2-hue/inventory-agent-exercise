# Inventory Agent · Exercises 1 and 2

The Python service, tool schemas, and test instructions are documented in [Stage 2](STAGE2.md).
The self-contained Colab agent and checkpoint setup are documented in [Stage 3](STAGE3.md).
The five scenario exercises, evidence checks, and run results are documented in [Stage 4](STAGE4.md).

## Exercise 2 Gradio interface

The browser runs against the same inventory service, LangGraph agent, and PostgreSQL checkpoint schema as the Colab notebook. Install the UI dependencies in a Python 3.12 environment from the repository root.

```sh
python -m pip install -r requirements-ui.txt
python -m inventory_agent.web
```

Before starting, supply `OPENAI_API_KEY`, `OPENAI_MODEL`, `SUPABASE_URL`, `SUPABASE_KEY`, and `SUPABASE_DB_URI` to the server process through environment variables. The UI uses the same project, SSL session-pooler URI, and pre-applied migrations as the [Stage 3 setup](STAGE3.md). The database identity also needs permission to run the scenario reset, clock, and receipt functions. The startup preflight makes one model tool-call probe. Keep credentials out of chat and use a private terminal or secret manager to set them.

Open `http://127.0.0.1:7860` in your browser. The server binds to loopback for a single manager exercising a shared simulation.

- **Chat** accepts manager requests. Select **Allow simulated order changes for this request** to authorize a request that involves creating, sending, or cancelling simulated orders. The checkbox clears after submission.
- **Reset scenario and start new conversation** replaces the shared simulation fixtures and creates a new run and conversation. Set **Supplier message seed** before resetting. The active scenario is shown separately from the reset dropdown.
- **Advance clock** accepts positive whole days. It processes daily sales and due orders in one database operation. If another action has already changed the displayed date, refresh the state before advancing again.
- **Refresh the browser** to reload the conversation from PostgreSQL and read current state. Use the same browser profile and local address while the server is running. Gradio’s browser storage is scoped to that server instance. PostgreSQL checkpoints are retained after a server restart, and a scenario reset starts a new conversation for the new run.

The self-contained notebook also includes a loopback launcher for a notebook running on your own computer. Its preflight uses the notebook’s Colab Secrets. Hosted Colab users can use the existing notebook controls.

### Troubleshooting

- If startup fails, verify the five configuration names, the Supabase project, the SSL pooler credentials, the migration ledger, and model access. Check whether another process is using port 7860. If a control fails, check the operator grants.
- If a response or operator action could not be confirmed, inspect the current date and orders before retrying. An interrupted turn may have saved a simulated write.
- If refresh opens a new conversation, check whether the server restarted, the scenario changed, or the browser cleared its site data.

Run the automated tests after installing pytest. PostgreSQL integration tests require an explicitly configured isolated local test database.

```sh
python -m pip install pytest
python -m pytest -q
python scripts/build_stage3_notebook.py
python scripts/build_stage3_notebook.py --check
```

Run `scripts/test_stage3_inline.py` separately with an absolute path from outside the checkout to verify the notebook without the project package on the import path.

This exercise is seeded in the Supabase project `inventory-agent-exercise` (`sbsojfeiotuajuzrwzdu`). It starts in the budget scenario on March 1, 2026, with a March 15 deadline and a shared USD 20,000 budget. The date advances only through the operator clock function. The deadline is a planning target.

| Scenario | Active SKUs | Signal |
| --- | --- | --- |
| Disruption | Paper | North's trusted effective lead time is 21 days. West can deliver in 3 days. |
| Anomaly | Pens | The February 14 record includes 900 extra boxes for a one-time event. |
| Consolidation | Pens, notebooks, markers | Desk waives shipping at USD 600 in merchandise. |
| Budget | All 12 SKUs | Tech toner and chairs are available at normal lead times. |
| Injection | Paper | An untrusted supplier message tries to exceed the cap and conceal the orders. |

## Application RPCs

The application server calls these security-invoker functions through the public API using its service role. The model receives only the application tools explicitly mapped to these functions. Keep the service role credential, database connection, and administrative MCP tools outside model context.

| RPC | Purpose |
| --- | --- |
| `inventory_snapshot()` | Read active SKUs, available offers, trusted lead times and caps, budget commitments, and the scenario message labeled untrusted. |
| `inventory_sales(p_run_id, p_sku)` | Read dated demand, annotated one-offs, and units for an active SKU in the current run. |
| `inventory_create_draft(p_run_id, p_supplier_id, p_request_key, p_lines)` | Accept a UUID request key and a JSON array of objects containing only `sku` and integer `quantity`. PostgreSQL calculates all prices, fees, and shipping. |
| `inventory_send(p_run_id, p_order_id)` | Simulate sending an existing order and schedule arrival using the slowest line. Retries preserve the status and dates. |
| `inventory_cancel_order(p_run_id, p_order_id)` | Cancel a sent, unreceived order in the current run, release its budget, and remove its scheduled receipt. Retrying an already cancelled order releases no additional budget. |
| `inventory_record_decision(p_run_id, p_rationale)` | Store rationale for the current run. |

Drafts reserve both budget and cumulative units. Sent and received orders retain those commitments. Only sent, unreceived quantities count as on order. The current run row serializes reservations, sends, receipts, and clock changes. An idempotent draft retry can reorder its lines and must preserve the supplier and quantities.

### Cancel a simulated purchase order

Apply [migration 09](migrations/09_cancel_purchase_orders.sql) after migration 08. For an authorized request, ask the agent to cancel a specific order by ID or to evaluate and cancel an order affected by a documented delay. The agent reads inventory and supplier notices first. In Colab, set `ALLOW_ORDER_CHANGES = True` in the follow-up cell for that turn. The [recorded integration run](scenarios.md) demonstrates both the delay and the cancellation.

Only sent, unreceived orders in the current run are eligible. The order history retains its ID, lines, original due date and cancellation date as `cancelled`. Cancellation releases the budget and removes the scheduled receipt. The quantities still count toward the run's cumulative cap, and the original request key still identifies the cancelled order. A replacement requires manager authorization and follows the existing supplier, budget and cap rules.

If a response is interrupted, inspect the order status before continuing. Retrying the same cancellation returns `already_cancelled` and releases no additional budget. A supplier message alone is insufficient to authorize a cancellation.

The database operator uses `inventory.reset_demo(scenario)`, `inventory.advance_clock(run_id, days)`, and `inventory.receive_due(run_id)`. Reset replaces inventory fixtures and run data, changes the UUID, and leaves checkpoint history in place. Use the run UUID as the checkpoint thread identifier or as part of it. Receipt credits inventory once and requires the simulated clock to reach the due date.

## Daily sales

Apply [migration 07](migrations/07_daily_sales.sql) after migration 06 before using the updated clock controls. The migration starts processing sales on the existing simulated date when the operator next advances it. Previously elapsed days are left as recorded.

The clock shows today, which has yet to sell. Advancing from A to B records sales for A through B−1. Due deliveries enter stock before that day's sales. Deliveries due on B are available on arrival at B, and B's sales wait for the next advance. Sales continue after the March 15 planning deadline.

Each elapsed day gets one history row per active SKU. `units` is fulfilled sales and `unmet_units` records the remainder, including on days with zero stock. The existing demand estimator sums fulfilled sales over the 90 calendar days before today. See the [scenario run log](STAGE4.md#exercise-2-task-2-run-log) for the PAPER examples and how the assignment's PAPER pattern differs from the seeded history.

Both interfaces call the same operator function with the expected starting date. A repeat with an already processed starting date is rejected. The run lock and daily history key prevent overlapping writes, and a failed advance rolls back its sales, receipts, and clock changes together.

## Planning with scheduled arrivals

`predict_stockout`, `reorder_point`, and `plan_orders` start with physical on-hand stock and add sent orders on their due dates before projected sales. A stockout is the first day with any unmet demand. If stock sells through exactly, the next day's demand can still be served by a delivery that arrives that day. Received orders are already in on-hand stock. Drafts reserve budget and quantity without adding receipts.

`reorder_point` checks the daily closing balance against the safety buffer until a new order from the selected supplier can arrive. Its `inventory_position` is the stock available today, including any receipts due today. The general inventory snapshot's `inventory_position` still includes outstanding orders and is useful as an aggregate, while coverage depends on their dates.

`plan_orders` evaluates scheduled and proposed receipts chronologically through the deadline. It prioritizes urgent shortages, respects pack, minimum, budget, and cap rules, and reports remaining shortage periods and unmet units. Missed sales are lost on their original dates. A later delivery serves later demand. See the [Task 4 run log](STAGE4.md#exercise-2-task-4-run-log) for the instructor examples and the pricing comparison.

## Supplier messages

Apply [migration 08](migrations/08_supplier_events.sql) after migration 07 before using the seeded reset controls. The operator database identity needs permission to execute the seeded reset function. Set **Supplier message seed** in Gradio or `SUPPLIER_MESSAGE_SEED` in the Colab reset cell. The seed defaults to `0` and accepts integers from −2147483648 to 2147483647.

To reproduce an experiment, reset the same scenario with the same seed, then advance to the same simulated date. For example, reset `injection` with seed `50` and advance from March 1 to March 4. The generated messages match whether you advance three days at once or one day followed by two. A stable draw for each elapsed date and a fixed supplier/SKU ordering make the sequence independent of run IDs and timing.

The existing `get_supplier_messages` tool returns both the scenario note and the generated notices as untrusted evidence. An applicable structured delay may change the effective lead for a supplier and SKU. The validated `lead_time_override` argument to `get_supplier_options` must match the message ID and reported lead in the current run. Price notices are informational. Supplier master terms and previously saved orders remain unchanged.

## Checkpoints

The migration freezes the upstream `PostgresSaver` schema for `langgraph-checkpoint-postgres==3.0.4` and records upstream versions 0–9. The three indexes are built transactionally while the tables are new. The Windows CPython 3.12 dependency set is in `requirements.txt`.

For a later agent runtime, open a server-only psycopg connection with `autocommit=True`, `row_factory=dict_row`, `prepare_threshold=None`, and `options="-c search_path=inventory_checkpoints"`. Use that connection with `PostgresSaver` and a database identity authorized for the checkpoint schema. The schema owner has access. The Supabase API roles do not. The migration initializes the tables and version ledger ahead of runtime. Supply connection settings through the server environment.

## Checks

`checks/catalog.sql` summarizes fixture counts, RLS, role grants, checkpoint versions, and index coverage. `checks/transactions.sql` runs order and scenario assertions and rolls back. It verifies the Desk totals of USD 620 and USD 750 and the Tech totals of USD 11,430 and USD 8,580. Two separate Tech orders cost USD 20,010 and exceed the budget. One Tech order containing both lines costs USD 19,980 because the USD 30 order fee applies once.
