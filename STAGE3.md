# Stage 3 · Run the inventory agent in Google Colab

## 1. Open the notebook and select Python 3.12

Open `Inventory_Agent_Stage_3.ipynb` in Google Colab. It contains the whole application. The setup cell installs the pinned third-party packages. No repository files are needed by the running notebook.

In Colab, choose **Runtime → Change runtime type → Runtime Version → 2026.07**, then save and reconnect. Google lists that runtime as **Python 3.12.13**. If that version is no longer offered, select an available runtime that Google lists as Python 3.12. Python 3.13 and changing the shell's `python3` command do not meet the assignment's kernel requirement. [Google Colab runtime versions](https://research.google.com/colaboratory/runtime-version-faq.html)

Run the dependency setup cell. It prints the kernel Python version and executable, installs through that interpreter when necessary, and checks the exact pins and required imports in the running kernel. Look for both **PASS Python 3.12** and **PASS … required imports in this kernel**.

- If setup reports Python 3.13, reselect the 3.12 runtime and reconnect.
- If setup reports replaced libraries or a stale import, choose **Runtime → Restart session**. Keep the same runtime, then rerun the dependency cell. Deleting the runtime discards the installed packages.
- If setup reports that pip succeeded but the pins are still missing, restart once and rerun setup. Use the kernel path and the first safe error message to diagnose any remaining issue.

Once setup passes, choose **Runtime → Run all** or run through the application cells in order. **Run all** prints the dependency results and explains why each optional cell was skipped in the submitted notebook. Leave the optional flags at their defaults for this initial run.

## 2. Enable Secrets and run the read-only live preflight

Open Colab's **Secrets** panel and enable **Notebook access** for each existing entry.

| Secret | Expected value |
| --- | --- |
| `OPENAI_API_KEY` | An API key for the OpenAI project authorized to use the model |
| `OPENAI_MODEL` | The exact name of a tool-capable model available to that project |
| `SUPABASE_URL` | The Data API URL for `inventory-agent-exercise` |
| `SUPABASE_KEY` | A server-side key authorized for the inventory RPCs |
| `SUPABASE_DB_URI` | The selected project's SSL session-pooler URI, explicit port `5432`, for a database role with access to the checkpoint tables and demo state |

Keep the values in the Secrets panel. The PostgreSQL URI comes from **Connect → Session pooler** in the selected Supabase project. Use an SSL mode of `require`, `verify-ca`, or `verify-full`. When the URI omits `sslmode`, the notebook requires SSL automatically. To run operator cells later, the database role must also be authorized for the respective operator functions. [Supabase database connection guide](https://supabase.com/docs/guides/database/connecting-to-postgres)

In **Run the live preflight and open a graph session**, change `RUN_LIVE_PREFLIGHT` to `True` and run only that cell. It reports these checks in order.

1. All five Secrets are accessible. Output shows names only when one needs attention.
2. A Supabase Data API GET reads the current inventory snapshot using the configured key.
3. An SSL connection on port 5432 checks the matching simulation run and the pre-applied checkpoint schema and versions 0–9 in a read-only transaction.
4. An independent SSL connection repeats those reads. If you supply `PREFLIGHT_THREAD_ID` for an existing conversation in the current run, it also verifies that both connections return the same saved checkpoint and message count. Leave it blank on the first run. Existing-conversation recovery then shows **PENDING** because there is nothing to restore.
5. The configured OpenAI model returns one valid tool call. The probe does not execute the tool. This request may use API credits.

A completed preflight leaves the second database connection open for the graph. Preflight does not create checkpoints, run scenarios, reset fixtures, or write orders. Any failed check stops the flow and identifies the next setting to inspect.

## 3. Run one scenario deliberately

For a new run, set the scenario name and enable **Reset a scenario**, then save the thread ID it prints. Reset replaces the exercise's demo data. Enable and run the **Scenario** cell, then enable **Outcome checks** to review persisted results. Disruption and consolidation may create and send simulated orders. The other scenario prompts ask for analysis only. Follow-up, clock advancement and receipt, and connection closing have separate cells. After each action, put its flag back to `False` before using **Run all** again.

The clock cell needs [migration 07](migrations/07_daily_sales.sql). It records fulfilled sales and unmet demand for each elapsed day, with deliveries available before that day's sales. The new simulated date has yet to sell. The Gradio clock uses the same database operation.

After [migration 08](migrations/08_supplier_events.sql), set `SUPPLIER_MESSAGE_SEED` in the reset cell for repeatable supplier notices. Resetting the same scenario with the same seed and advancing to the same date reproduces the notices. Both interfaces generate them through the shared clock transaction.

After [migration 09](migrations/09_cancel_purchase_orders.sql), the agent has 14 tools. For a cancellation, enter the manager request in the follow-up cell and set `ALLOW_ORDER_CHANGES = True` for that turn. Use the database-confirmed status to verify the result and disable the flag before later analysis-only turns. The [integrated run](scenarios.md) records a seed-50 delay and cancellation.

To resume after a runtime restart, keep reset disabled. Rerun setup and application cells. In live preflight, optionally enter your saved current-run thread ID to verify conversation recovery. Then enter that same ID in **Restore a thread**. A scenario reset creates a new run and requires a new thread ID. If a turn stops mid-write, inspect the saved orders and checkpoint history before retrying.

## Local development and verification

Use Python 3.12 and `requirements-stage3.txt`.

```powershell
python -m pip install -r requirements-stage3.txt
python scripts/build_stage3_notebook.py
python scripts/build_stage3_notebook.py --check
python -m unittest discover -s tests -v
```

Run `scripts/test_stage3_inline.py` from outside the repository using its absolute path and with the exact pinned dependencies available. The runner refuses to import the repository package. Set `TEST_DATABASE_URL` explicitly to a disposable, empty loopback PostgreSQL database to enable the PostgreSQL tests.

Local verification exercises the generated notebook, mocks the provider and Data API for preflight, and tests checkpoint recovery using local PostgreSQL. The actual Colab kernel, hosted Supabase Data API and SSL pooler, OpenAI model probe, and five hosted scenarios still require a run in Colab with your Secrets.

