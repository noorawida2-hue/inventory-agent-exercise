"""Browser controls for the existing inventory graph and simulation."""

from dataclasses import dataclass, field

from .agent import new_thread_id, run_turn, thread_config
from .scenarios import SCENARIOS, advance_and_receive, reset_with_new_thread


@dataclass
class InventoryView:
    thread_id: str | None
    messages: list = field(default_factory=list)
    scenario: str = ""
    sim_date: str = ""
    remaining_budget: str = ""
    orders: list = field(default_factory=list)
    status: str = ""


class InventoryUI:
    def __init__(self, service, graph, connection):
        self.service = service
        self.graph = graph
        self.connection = connection

    def _read_view(self, thread_id, status=""):
        view = InventoryView(thread_id, status=status)
        try:
            inventory = self.service.list_inventory()
            state = inventory["state"]
            view.scenario = state["scenario"]
            view.sim_date = str(state["sim_date"])
            view.remaining_budget = f"USD {inventory['remaining_budget']}"
            view.orders = [
                [str(order.get(key) or "") for key in ("order_id", "supplier_id", "status", "due_on", "total")]
                for order in inventory["orders"]
            ]
        except Exception:
            view.status = (status + " Inventory state could not be read. Refresh to try again.").strip()
            return view

        run_id = state["run_id"]
        if not thread_id:
            view.thread_id = new_thread_id(run_id)
            return view
        try:
            config = thread_config(thread_id, run_id)
        except (TypeError, ValueError):
            view.thread_id = new_thread_id(run_id)
            view.status = (status + " This conversation belongs to an earlier run or is invalid. "
                           "A new conversation is ready.").strip()
            return view

        try:
            saved = self.graph.get_state(config)
            for message in saved.values.get("messages", []):
                if message.type == "human":
                    view.messages.append({"role": "user", "content": message.text})
                elif message.type == "ai" and not message.tool_calls and message.text:
                    view.messages.append({"role": "assistant", "content": message.text})
            if saved.next and not status:
                view.status = "The last turn is unfinished. Check the current orders before resetting."
        except Exception:
            view.status = (status + " Conversation history could not be read. Refresh to try again.").strip()
        return view

    def load(self, thread_id):
        return self._read_view(thread_id)

    def send(self, thread_id, prompt, allow_orders):
        if not isinstance(prompt, str) or not prompt.strip():
            return self._read_view(thread_id, "Enter a manager request.")
        if not thread_id:
            return self._read_view(thread_id, "The conversation is ready. Submit your request again.")
        try:
            run_turn(self.graph, self.service, thread_id, prompt.strip(),
                     allow_orders=allow_orders is True, show=None)
        except Exception:
            return self._read_view(
                thread_id, "The agent could not confirm a reply. Check current orders before retrying.",
            )
        return self._read_view(thread_id)

    def reset(self, thread_id, scenario, message_seed):
        if not isinstance(scenario, str) or scenario not in SCENARIOS:
            return self._read_view(thread_id, "Choose a scenario to reset.")
        if (type(message_seed) not in (int, float) or not -(2**31) <= message_seed < 2**31
                or message_seed != int(message_seed)):
            return self._read_view(thread_id, "Enter a whole-number supplier message seed from −2147483648 to 2147483647.")
        try:
            thread_id = reset_with_new_thread(self.connection, scenario, message_seed=int(message_seed))
        except Exception:
            return self._read_view(thread_id, "Reset could not be confirmed. Check the active scenario before retrying.")
        return self._read_view(thread_id, "Scenario reset. A new conversation is ready.")

    def advance(self, thread_id, days, expected_date):
        if (type(days) not in (int, float) or not 0 < days <= 2_147_483_647 or days != int(days)):
            return self._read_view(thread_id, "Enter a positive whole number of days.")
        try:
            run_id = self.service.list_inventory()["state"]["run_id"]
            thread_config(thread_id, run_id)
        except Exception:
            return self._read_view(thread_id, "The active run could not be verified. Refresh before advancing.")
        try:
            advance_and_receive(self.connection, run_id, int(days), expected_date=expected_date)
        except Exception:
            return self._read_view(thread_id, "Clock advance could not be confirmed. Check the date and orders before retrying.")
        return self._read_view(thread_id, "Clock advanced. Daily sales and due orders processed.")


def build_gradio_app(service, graph, connection):
    import gradio as gr

    controller = InventoryUI(service, graph, connection)

    def values(view):
        return (view.thread_id, view.messages, view.scenario, view.sim_date,
                view.remaining_budget, view.orders, view.status)

    def submit(thread_id, prompt, allow_orders):
        return (*values(controller.send(thread_id, prompt, allow_orders)), "", False)

    with gr.Blocks(title="Inventory Agent", analytics_enabled=False) as app:
        browser_thread = gr.BrowserState()
        gr.Markdown("# Inventory Agent")
        with gr.Row():
            with gr.Column(scale=3):
                chat = gr.Chatbot(label="Manager conversation", render_markdown=False, sanitize_html=True,
                                  buttons=["copy", "copy_all"], feedback_options=None, allow_file_downloads=False)
                request = gr.Textbox(label="Manager request")
                allow_orders = gr.Checkbox(label="Allow simulated order changes for this request", value=False)
                send = gr.Button("Send request", variant="primary")
            with gr.Column(scale=2):
                scenario = gr.Textbox(label="Active scenario", interactive=False)
                with gr.Row():
                    sim_date = gr.Textbox(label="Simulated date", interactive=False)
                    budget = gr.Textbox(label="Remaining shared budget", interactive=False)
                choice = gr.Dropdown(list(SCENARIOS), value="budget", label="Scenario to reset")
                seed = gr.Number(value=0, label="Supplier message seed")
                reset = gr.Button("Reset scenario and start new conversation")
                with gr.Row():
                    days = gr.Number(value=1, label="Days to advance")
                    advance = gr.Button("Advance clock")
        status = gr.Textbox(label="Status", interactive=False)
        orders = gr.Dataframe(headers=["Order ID", "Supplier", "Status", "Due", "Total (USD)"],
                              datatype="str", label="Purchase orders", interactive=False)
        outputs = [browser_thread, chat, scenario, sim_date, budget, orders, status]
        # A single queue protects the shared simulation and the retained database session.
        event = dict(concurrency_id="inventory", concurrency_limit=1, api_visibility="private")
        app.load(lambda thread: values(controller.load(thread)), browser_thread, outputs, **event)
        gr.on([send.click, request.submit], submit, [browser_thread, request, allow_orders],
              [*outputs, request, allow_orders], **event)
        reset.click(lambda thread, selected, seed_value: values(controller.reset(thread, selected, seed_value)),
                    [browser_thread, choice, seed], outputs, **event)
        advance.click(lambda thread, count, today: values(controller.advance(thread, count, today)),
                      [browser_thread, days, sim_date], outputs, **event)
    return app.queue(max_size=16)


def launch_gradio_app(app, *, prevent_thread_lock=False):
    return app.launch(server_name="127.0.0.1", server_port=7860, share=False, inline=False,
                      show_error=False, enable_monitoring=False, footer_links=[],
                      mcp_server=False, prevent_thread_lock=prevent_thread_lock)
