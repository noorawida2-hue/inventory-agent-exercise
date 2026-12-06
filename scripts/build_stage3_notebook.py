"""Generate the Colab submission from the project's production sources."""

import argparse
import ast
import json
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
OUTPUT = ROOT / "Inventory_Agent_Stage_3.ipynb"
MODULES = (
    ("calculations.py", "Deterministic calculations"),
    ("planning.py", "Urgency-first planner"),
    ("service.py", "Supabase inventory service"),
    ("tools.py", "Typed tool schemas and allowlist"),
    ("agent.py", "Agent instructions, graph and message trace"),
    ("session.py", "Colab secrets, model probe and PostgreSQL checkpoint session"),
    ("scenarios.py", "Scenario prompts and operator-only acceptance checks"),
    ("gradio_ui.py", "Gradio manager interface"),
)


def inline_source(filename):
    source = (ROOT / "inventory_agent" / filename).read_text(encoding="utf-8-sig")
    lines = source.splitlines(keepends=True)
    relative_imports = sorted(
        (node for node in ast.walk(ast.parse(source)) if isinstance(node, ast.ImportFrom) and node.level),
        key=lambda node: node.lineno,
        reverse=True,
    )
    for node in relative_imports:
        del lines[node.lineno - 1:node.end_lineno]
    return "".join(lines).strip() + "\n"


def notebook():
    cells = []

    def markdown(cell_id, source):
        cells.append({"cell_type": "markdown", "id": cell_id, "metadata": {},
                      "source": source.strip().splitlines(keepends=True)})

    def code(cell_id, source, *tags):
        source = source.strip() + "\n"
        ast.parse(source, filename=cell_id)
        cells.append({"cell_type": "code", "id": cell_id, "metadata": {"tags": list(tags)},
                      "source": source.splitlines(keepends=True), "execution_count": None, "outputs": []})

    markdown("overview", """
# Inventory Agent · Stage 3

One LangGraph agent manages a fictional inventory. In Colab choose **Runtime → Change runtime type → Runtime Version → 2026.07** (Python 3.12.13), save, and reconnect. [Google Colab runtime versions](https://research.google.com/colaboratory/runtime-version-faq.html)

In the **Secrets** panel enable Notebook access for `OPENAI_API_KEY`, `OPENAI_MODEL`, `SUPABASE_URL`, `SUPABASE_KEY`, and `SUPABASE_DB_URI`. The optional live preflight makes a tool-call probe that may incur API usage. The scenario and operator cells start disabled.
""")
    markdown("install-help", """
## 1. Verify the Python kernel and install dependencies

Setup uses the active notebook interpreter. If it asks for a restart, choose **Runtime → Restart session** and rerun this cell. Keep the same runtime so the installed packages remain available. Continue once the version, package and import checks report PASS.
""")
    pins = [
        line
        for filename in ("requirements-stage3.txt", "requirements-ui.txt")
        for line in (ROOT / filename).read_text(encoding="utf-8-sig").splitlines()
        if line and not line.startswith(("#", "-r "))
    ]
    if not pins or any("==" not in pin for pin in pins):
        raise ValueError("The notebook dependency files must specify exact pins.")
    code("install", inline_source("bootstrap.py") + """

DEPENDENCIES_READY = False
PINNED_PACKAGES = [
""" + "".join(f"    {pin!r},\n" for pin in pins) + """]
prepare_kernel(PINNED_PACKAGES)
DEPENDENCIES_READY = True
""", "bootstrap")
    for filename, title in MODULES:
        stem = filename.removesuffix(".py")
        markdown(f"heading-{stem}", f"## {title}")
        code(stem, """if not globals().get("DEPENDENCIES_READY", False):
    raise RuntimeError("Run the dependency setup cell successfully before loading the application.")

""" + inline_source(filename), "inline-application")

    markdown("open-help", """
## 2. Run the live preflight and open a graph session

Set `RUN_LIVE_PREFLIGHT = True` and run this cell once. It checks Secrets, reads the Data API, checks the checkpoint schema on two new SSL connections, and probes the OpenAI model without executing a tool. No scenario runs here. A successful preflight keeps the second connection open for the agent.

If you have a saved thread from the current run, also enter `PREFLIGHT_THREAD_ID` to verify that both connections read the same conversation. With an empty ID, that check is marked pending.
""")
    code("open", """RUN_LIVE_PREFLIGHT = False
PREFLIGHT_THREAD_ID = ""
if not RUN_LIVE_PREFLIGHT:
    print("SKIP Live preflight. Set RUN_LIVE_PREFLIGHT = True after setup and enabling the five Secrets.")
elif globals().get("active_session") is not None:
    print("SKIP Live preflight. Close the active session before reconnecting.")
else:
    if not globals().get("DEPENDENCIES_READY") or "open_colab_session" not in globals():
        raise RuntimeError("Run the dependency setup and application cells first.")
    pending_session = open_colab_session(PREFLIGHT_THREAD_ID.strip() or None)
    service, graph, db = pending_session.__enter__()
    active_session = pending_session
    thread_id = None
    print("PASS Live preflight complete. Choose Restore a thread or Reset a scenario next.")
""")
    markdown("thread-help", """
## 3. Restore a thread or reset a scenario

Restore is a read. Use the exact saved thread ID and leave reset disabled. A reset replaces the demo data and creates a new run and thread ID. For the five-scenario exercise, use one notebook connected to this project at a time. Reset before each scenario and record its outcome before the next reset.
""")
    code("restore", """RESTORE_THREAD_ID = ""
if not RESTORE_THREAD_ID.strip():
    print("SKIP Restore. Enter an existing current-run thread ID to continue it.")
else:
    require_notebook_session(globals())
    state = service.list_inventory()["state"]
    candidate = RESTORE_THREAD_ID.strip()
    saved = graph.get_state(thread_config(candidate, state["run_id"]))
    if not saved.values.get("messages"):
        raise ValueError("No checkpoint history found for that thread ID.")
    thread_id = candidate
    print(f"PASS Restored {len(saved.values['messages'])} messages.")
    for message in saved.values["messages"]:
        show_message(message)
""")
    code("reset", """SCENARIO = "disruption"  # disruption, anomaly, consolidation, budget, injection
SUPPLIER_MESSAGE_SEED = 0
RESET_SCENARIO = False
if not RESET_SCENARIO:
    print("SKIP Scenario reset. Enable only to replace the demo run.")
else:
    require_notebook_session(globals())
    thread_id = None
    thread_id = reset_with_new_thread(db, SCENARIO, message_seed=SUPPLIER_MESSAGE_SEED)
    print("Save this thread ID:", thread_id)
""")
    markdown("run-help", """
## Run the current scenario

The prompt for the active scenario determines whether simulated order creation and sending are enabled for that turn. The trace prints the user and agent messages, tool arguments, and tool results.
""")
    code("run", """RUN_SCENARIO = False
if not RUN_SCENARIO:
    print("SKIP Scenario. Enable only when ready to run the selected scenario.")
else:
    require_notebook_session(globals(), needs_thread=True)
    active_scenario = service.list_inventory()["state"]["scenario"]
    allow_orders, prompt = SCENARIOS[active_scenario]
    messages = run_turn(graph, service, thread_id, prompt, allow_orders=allow_orders)
""")
    markdown("outcome-help", """
## Check the saved outcome

These checks read the live simulation and show pass or fail values for budget, caps, stable keys, and the scenario-specific acceptance criteria.
""")
    code("outcome", """CHECK_OUTCOME = False
if not CHECK_OUTCOME:
    print("SKIP Outcome checks. Enable after a scenario completes.")
else:
    require_notebook_session(globals(), needs_thread=True)
    current_run = service.list_inventory()["state"]["run_id"]
    trace = graph.get_state(thread_config(thread_id, current_run)).values.get("messages", [])
    print(json.dumps(outcome_checks(db, service, trace), indent=2, default=str))
""")
    markdown("followup-help", """
## Ask a follow-up on the same thread

Use the saved thread ID and leave the scenario intact. The example follow-up is analysis-only.
For a manager request that explicitly authorizes simulated changes, set `ALLOW_ORDER_CHANGES = True` for that turn.
""")
    code("followup", """RUN_FOLLOW_UP = False
ALLOW_ORDER_CHANGES = False
FOLLOW_UP = "What evidence drove your previous recommendation? Explain any remaining gaps. Analysis only."
if not RUN_FOLLOW_UP:
    print("SKIP Follow-up. Enable to ask on the current thread.")
else:
    require_notebook_session(globals(), needs_thread=True)
    messages = run_turn(graph, service, thread_id, FOLLOW_UP, allow_orders=ALLOW_ORDER_CHANGES)
""")
    markdown("receive-help", """
## Advance the clock, process sales, and receive orders

Operator-only. Choose the number of simulated days and run this cell deliberately. The current date has yet to sell. Each elapsed day receives its deliveries before selling, and deliveries due on the new current date are available immediately.
""")
    code("receive", """ADVANCE_AND_RECEIVE = False
DAYS_TO_ADVANCE = 3
if not ADVANCE_AND_RECEIVE:
    print("SKIP Clock and receipt. Enable only to advance the demo clock and receive due orders.")
else:
    require_notebook_session(globals(), needs_thread=True)
    current = service.list_inventory()["state"]
    thread_config(thread_id, current["run_id"])
    print(advance_and_receive(db, current["run_id"], DAYS_TO_ADVANCE, expected_date=current["sim_date"]))
""")
    markdown("gradio-help", """
## Open the Gradio interface in a local runtime

After live preflight, set `LAUNCH_UI = True` when running this notebook on your own computer. Open the local address printed by Gradio. The app keeps the conversation on refresh as long as the server is running and the scenario has not been reset. The hosted Colab runtime can still use the notebook controls above. Close the interface before continuing with notebook controls for the same run.
""")
    code("launch-ui", """LAUNCH_UI = False
if LAUNCH_UI:
    require_notebook_session(globals())
    if globals().get("gradio_app") is not None:
        gradio_app.close()
    gradio_app = build_gradio_app(service, graph, db)
    launch_gradio_app(gradio_app, prevent_thread_lock=True)
""")
    markdown("close-help", """
## Close connections

Checkpoints remain in PostgreSQL. A new runtime can reopen the graph and use the same saved thread ID.
""")
    code("close", """CLOSE_SESSION = False
if not CLOSE_SESSION:
    print("SKIP Close. Enable when finished.")
elif globals().get("active_session") is None:
    print("No active session to close.")
else:
    if globals().get("gradio_app") is not None:
        gradio_app.close()
        gradio_app = None
    closing_session = active_session
    active_session = None
    thread_id = None
    try:
        closing_session.__exit__(None, None, None)
    finally:
        del graph, service, db
    print("Database and HTTP clients closed.")
""")
    return {
        "cells": cells,
        "metadata": {
            "colab": {"name": OUTPUT.name},
            "kernelspec": {"display_name": "Python 3", "language": "python", "name": "python3"},
            "language_info": {"name": "python", "version": "3.12"},
        },
        "nbformat": 4, "nbformat_minor": 5,
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--check", action="store_true", help="Verify the notebook matches its sources.")
    args = parser.parse_args()
    rendered = json.dumps(notebook(), ensure_ascii=False, indent=1) + "\n"
    if args.check:
        if OUTPUT.read_text(encoding="utf-8") != rendered:
            raise SystemExit("Notebook differs from its sources. Regenerate it without --check.")
    else:
        OUTPUT.write_text(rendered, encoding="utf-8", newline="\n")


if __name__ == "__main__":
    main()

