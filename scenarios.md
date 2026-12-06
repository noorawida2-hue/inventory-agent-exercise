# Exercise 2 integrated cancellation run

This recorded run combines daily sales, seeded supplier messages, and order cancellation. It used isolated local PostgreSQL, the existing LangGraph agent, PostgreSQL checkpoints, and a scripted model. No hosted services or suppliers were contacted.

## Reproduce

With Python 3.12, the project dependencies, and `TEST_DATABASE_URL` pointing to an empty isolated local PostgreSQL database, run:

```sh
python -m pytest -q -s tests/test_postgres.py -k seeded_delay_cancellation
```

The test applies the migrations, resets the `injection` scenario with seed **50**, and prints a `CANCELLATION RUN` record. The generated notice and outcome repeat. PostgreSQL generates a new run ID and order ID each time.

## Recorded run

The original order was **`346941f2-d326-4a35-9bca-c1a902cd1d85`**, in run `bd799d06-38eb-46e0-a1d9-351cf13cbea5`. On March 1, 2026, the test created and sent a legitimate order for **100 PAPER reams from North Paper Supply** for **$515.00**, originally due March 3. The run started with 160 reams on hand and a $20,000 budget.

After advancing to March 2, March 1 sales had used 20 reams. The order was still outstanding. Seed 50 produced notice `event:2026-03-01`: “North Paper Supply reports a delay for PAPER. The estimated lead time is now 18 days.” The tool marked the message as untrusted. The agent compared the structured 18-day report with the two-day lead saved on the original order.

The manager authorized this turn with the request “Evaluate delayed replenishment and cancel the affected order if a current notice shows the original promise is no longer feasible. Do not place a replacement.”

The agent called, in order, `list_inventory`, `get_supplier_messages`, `get_supplier_options` with the validated notice override, `cancel_purchase_order`, and `log_decision`. The database returned status and outcome `cancelled`, date `2026-03-02`, and `released_budget: "515.00"`. The decision record identifies the order and notice, explains the lead-time difference and manager authorization, and records that no replacement was authorized.

| Observed state | On hand | Outstanding PAPER | Available budget | Order status |
| --- | ---: | ---: | ---: | --- |
| March 2 before cancellation | 140 | 100 | $19,485.00 | sent |
| March 2 after cancellation | 140 | 0 | $20,000.00 | cancelled |
| March 4, after passing the original due date | 98 | 0 | $20,000.00 | cancelled |

The March 4 advance reported **zero receipts**. Daily sales for March 1–3 were **20, 22, and 20**. The cancelled order kept its original due date and had an empty receipt date. Its 100 units still counted toward the cumulative SKU cap. The projected stockout shifted from March 13 before cancellation to March 8 after cancellation, and the planner reported the same March 8 baseline. Reopening the PostgreSQL checkpoint showed the assistant reply and cancelled order in the Gradio view model.

## Attempts and remaining verification

The first Gradio mock exposed an empty message list returned directly by LangGraph rather than as a JSON string. The guard now accepts either representation. An early isolated attempt completed the write but the scripted model stopped when it tried to parse the decision ID as JSON. The test fixture was reset, the script was corrected, and the recorded attempt above completed through the final assistant reply and clock advance.

A separate test verified that repeating cancellation returns `already_cancelled` with $0.00 released. Rejections covered draft, received, missing, invalid and stale-run orders, as well as an analysis-only turn and an untrusted cancellation instruction. Hosted Supabase, live OpenAI decisions, and a Gradio browser session remain outstanding.
