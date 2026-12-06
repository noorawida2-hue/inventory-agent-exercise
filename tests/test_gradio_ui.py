from contextlib import nullcontext
from datetime import date, timedelta
from types import SimpleNamespace
from uuid import UUID, uuid4

import pytest
from langchain_core.messages import AIMessage
from langgraph.checkpoint.memory import InMemorySaver

from inventory_agent.agent import build_graph, order_key
from inventory_agent.gradio_ui import InventoryUI, build_gradio_app
from inventory_agent.service import InventoryService


class Simulation:
    def __init__(self):
        self.operator_calls = []
        self.reset("disruption")

    def reset(self, scenario):
        self.state = {"run_id": str(uuid4()), "scenario": scenario, "sim_date": "2026-03-01", "budget": 20000}
        self.orders = []
        return self.state["run_id"]

    def rpc(self, name, args):
        if name == "inventory_snapshot":
            data = {"state": self.state, "products": [{"sku": "PAPER", "on_hand": 160, "on_order": 0,
                                                      "scheduled_receipts": []}],
                    "offers": [{"supplier_id": "west"}], "orders": self.orders,
                    "reserved": sum(order["total"] for order in self.orders)}
        else:
            assert name == "inventory_create_draft"
            data = {"order_id": str(uuid4()), "supplier_id": "west", "status": "draft", "total": 100,
                    "request_key": args["p_request_key"]}
            self.orders.append(data)
        return SimpleNamespace(execute=lambda: SimpleNamespace(data=data))

    def transaction(self):
        return nullcontext()

    def execute(self, sql, params):
        self.operator_calls.append((sql, params))
        if sql == "select inventory.reset_demo(%s) as run_id":
            result = {"run_id": self.reset(params[0])}
        elif sql == "select inventory.advance_clock(%s, %s) as clock":
            assert params[0] == UUID(self.state["run_id"])
            clock = date.fromisoformat(self.state["sim_date"]) + timedelta(days=params[1])
            self.state["sim_date"] = clock.isoformat()
            result = {"clock": clock}
        else:
            assert sql == "select inventory.receive_due(%s) as orders"
            assert params == (UUID(self.state["run_id"]),)
            for order in self.orders:
                if order["status"] == "sent":
                    order["status"] = "received"
            result = {"orders": []}
        return SimpleNamespace(fetchone=lambda: result)


class Model:
    def __init__(self):
        self.responses = []

    def bind_tools(self, tools):
        self.tool_names = {tool.name for tool in tools}
        return self

    def invoke(self, _messages):
        response = self.responses.pop(0)
        if isinstance(response, Exception):
            raise response
        return response


@pytest.fixture
def setup_ui():
    db = Simulation()
    model = Model()
    service = InventoryService(db)
    saver = InMemorySaver()
    return InventoryUI(service, build_graph(service, model, saver), db), db, model, saver


def test_chat_refresh_restores_checkpoint_and_reads_updated_orders(setup_ui):
    ui, db, model, saver = setup_ui
    initial = ui.load(None)
    run_id = db.state["run_id"]
    model.responses = [
        AIMessage(content="", tool_calls=[{
            "id": "draft", "name": "create_purchase_order",
            "args": {"run_id": run_id, "supplier_id": "west", "lines": [{"sku": "PAPER", "quantity": 100}],
                     "request_key": order_key(run_id, "disruption", "west")},
        }]),
        AIMessage(content="Created a simulated draft."),
    ]
    result = ui.send(initial.thread_id, "Draft 100 boxes of paper.", True)
    assert result.messages == [{"role": "user", "content": "Draft 100 boxes of paper."},
                               {"role": "assistant", "content": "Created a simulated draft."}]
    assert result.remaining_budget == "USD 19900.00"
    assert result.orders[0][1:3] == ["west", "draft"]
    restarted_graph = build_graph(ui.service, model, saver)
    assert InventoryUI(ui.service, restarted_graph, db).load(initial.thread_id) == result
    assert not db.operator_calls


def test_reset_rotates_run_and_thread_and_refreshes_view(setup_ui):
    ui, db, model, _ = setup_ui
    initial = ui.load(None)
    model.responses = [AIMessage(content="Ready.")]
    assert ui.send(initial.thread_id, "Hello", False).messages
    updated = ui.reset(initial.thread_id, "budget")
    assert updated.thread_id != initial.thread_id
    assert db.state["run_id"] in updated.thread_id
    assert updated.scenario == "budget"
    assert updated.messages == updated.orders == []
    assert updated.sim_date == "2026-03-01"
    assert updated.remaining_budget == "USD 20000.00"
    assert ui.load(initial.thread_id).messages == []
    assert db.operator_calls == [("select inventory.reset_demo(%s) as run_id", ("budget",))]


def test_clock_verifies_run_and_refreshes_date_and_order_status(setup_ui):
    ui, db, _, _ = setup_ui
    thread = ui.load(None).thread_id
    db.orders.append({"order_id": "test-order", "supplier_id": "west", "status": "sent", "total": 100})
    assert "positive whole" in ui.advance(thread, 1.25).status
    assert not db.operator_calls
    updated = ui.advance(thread, 3.0)
    assert updated.thread_id == thread
    assert updated.sim_date == "2026-03-04"
    assert updated.orders[0][2] == "received"
    db.reset("budget")
    assert "could not be verified" in ui.advance(thread, 1).status
    assert len(db.operator_calls) == 2


def test_tool_isolation_read_only_default_and_safe_errors(setup_ui):
    ui, db, model, _ = setup_ui
    assert model.tool_names == {
        "list_inventory", "get_sales_history", "get_supplier_options", "get_supplier_messages",
        "estimate_demand", "calculate_eoq", "reorder_point", "predict_stockout", "order_total_cost",
        "plan_orders", "create_purchase_order", "send_purchase_order", "log_decision",
    }
    thread = ui.load(None).thread_id
    model.responses = [
        AIMessage(content="", tool_calls=[{"id": "send", "name": "send_purchase_order", "args": {}}]),
        AIMessage(content="Analysis complete."),
    ]
    assert ui.send(thread, "Analyze inventory", False).messages[-1]["content"] == "Analysis complete."
    assert not db.orders and not db.operator_calls
    model.responses = [RuntimeError("synthetic confidential diagnostic")]
    result = ui.send(thread, "Follow up", False)
    assert "Check current orders" in result.status
    assert "synthetic confidential diagnostic" not in repr(result)


def test_gradio_wires_private_serial_callbacks(setup_ui):
    ui, db, _, _ = setup_ui
    app = build_gradio_app(ui.service, ui.graph, db)
    assert len(app.fns) == 4
    assert {event.concurrency_id for event in app.fns.values()} == {"inventory"}
    assert {event.api_visibility for event in app.fns.values()} == {"private"}
    load = app.fns[0].fn
    assert load(None)[3:5] == ("2026-03-01", "USD 20000.00")
