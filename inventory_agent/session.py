"""Colab secrets, provider probe, and long-lived checkpoint session."""

from contextlib import ExitStack, contextmanager
from uuid import UUID

import httpx
import psycopg
from langchain_core.messages import HumanMessage
from langchain_openai import ChatOpenAI
from langgraph.checkpoint.postgres import PostgresSaver
from psycopg.conninfo import conninfo_to_dict
from psycopg.rows import dict_row
from supabase import create_client
from supabase.lib.client_options import SyncClientOptions

from .agent import build_graph, thread_config
from .service import InventoryService
from .tools import build_tools

PROJECT_REF = "sbsojfeiotuajuzrwzdu"
CHECKPOINT_VERSIONS = tuple(range(10))
REQUIRED_SECRETS = ("OPENAI_API_KEY", "OPENAI_MODEL", "SUPABASE_URL", "SUPABASE_KEY", "SUPABASE_DB_URI")
CHECKPOINT_TABLE_PROBES = (
    "select thread_id, checkpoint_ns, checkpoint_id, parent_checkpoint_id, type, checkpoint, metadata from checkpoints limit 0",
    "select thread_id, checkpoint_ns, channel, version, type, blob from checkpoint_blobs limit 0",
    "select thread_id, checkpoint_ns, checkpoint_id, task_id, idx, channel, type, blob, task_path from checkpoint_writes limit 0",
)


def colab_secret(name):
    try:
        from google.colab import userdata

        value = userdata.get(name)
    except Exception:
        raise RuntimeError(f"Grant this Colab notebook access to the {name} secret.") from None
    if not value or not value.strip():
        raise RuntimeError(f"Set the {name} secret in Colab.")
    return value


def read_colab_secrets():
    values = {}
    missing = []
    for name in REQUIRED_SECRETS:
        try:
            values[name] = colab_secret(name)
        except RuntimeError:
            missing.append(name)
    if missing:
        raise RuntimeError("Set and enable Notebook access for these Colab Secrets: " + ", ".join(missing))
    return values


def session_pooler_options(uri):
    try:
        options = conninfo_to_dict(uri)
    except (ValueError, psycopg.Error):
        raise ValueError("SUPABASE_DB_URI is not a valid PostgreSQL URI.") from None
    host = options.get("host", "").lower()
    if (not host.endswith(".pooler.supabase.com") or "," in host
            or options.get("port") != "5432" or not options.get("user", "").endswith(f".{PROJECT_REF}")
            or "hostaddr" in options or "service" in options):
        raise ValueError("Use the selected project's Supabase session pooler URI on port 5432.")
    mode = options.get("sslmode", "require")
    if mode not in {"require", "verify-ca", "verify-full"}:
        raise ValueError("The session pooler URI must require SSL.")
    options.pop("options", None)
    return {**options, "sslmode": mode, "gssencmode": "disable"}


@contextmanager
def checkpoint_session(connection_info, *, require_ssl=False):
    """Verify the pre-applied schema, then retain this session for every checkpoint."""
    try:
        connection = psycopg.connect(
            connection_info, autocommit=True, row_factory=dict_row,
            prepare_threshold=None, connect_timeout=10,
        )
    except psycopg.Error:
        raise RuntimeError("Could not connect to the checkpoint database. Verify the session pooler URI and SSL.") from None
    try:
        if require_ssl and not connection.pgconn.ssl_in_use:
            raise RuntimeError("The session-pooler connection did not negotiate SSL.")
        try:
            connection.execute("set statement_timeout = '20s'")
            connection.execute("set search_path to inventory_checkpoints")
            with connection.transaction():
                connection.execute("set transaction read only")
                result = connection.execute("select current_schema() as schema").fetchone()
                if result["schema"] != "inventory_checkpoints":
                    raise RuntimeError("The pre-applied inventory_checkpoints schema is unavailable.")
                versions = tuple(row["v"] for row in connection.execute(
                    "select v from inventory_checkpoints.checkpoint_migrations order by v"
                ))
                if versions != CHECKPOINT_VERSIONS:
                    raise RuntimeError("Checkpoint migration versions differ from the pinned saver. "
                                       "Have the database owner review the pre-applied migration.")
                for statement in CHECKPOINT_TABLE_PROBES:
                    connection.execute(statement)
        except psycopg.Error:
            raise RuntimeError("Could not read the pre-applied checkpoint ledger and tables.") from None
        yield connection, PostgresSaver(connection)
    finally:
        connection.close()


def validate_model(model, service):
    """Make one small provider request that can only request a harmless tool."""
    probe_tool = next(tool for tool in build_tools(service) if tool.name == "list_inventory")
    try:
        response = model.bind_tools([probe_tool], tool_choice="list_inventory").invoke(
            [HumanMessage(content="Call list_inventory with no arguments. This is a tool compatibility check.")]
        )
    except Exception:
        raise RuntimeError(
            "The configured OPENAI_MODEL could not complete the required tool-call probe. "
            "Verify model access, API key, quota and tool-call support."
        ) from None
    if (not hasattr(response, "tool_calls") or response.invalid_tool_calls or len(response.tool_calls) != 1
            or response.tool_calls[0]["name"] != "list_inventory" or response.tool_calls[0]["args"] != {}):
        raise RuntimeError("The configured OPENAI_MODEL did not return a valid list_inventory tool call.")


def read_checkpoint_baseline(connection, saver, run_id=None, config=None):
    """Read the current run and an optional saved conversation without invoking the graph."""
    try:
        with connection.transaction():
            connection.execute("set transaction read only")
            if run_id is not None:
                row = connection.execute("select run_id from inventory.demo_state where singleton").fetchone()
                if not row or str(row["run_id"]) != run_id:
                    raise RuntimeError("The Data API and database sessions did not report the same active run. "
                                       "Check the project settings and retry after any scenario reset finishes.")
            if not config:
                return None
            saved = saver.get_tuple(config)
            if not saved:
                raise RuntimeError("No saved checkpoint exists for the supplied thread ID.")
            messages = saved.checkpoint.get("channel_values", {}).get("messages", [])
            if not messages:
                raise RuntimeError("The supplied checkpoint does not yet contain a conversation.")
            return saved.checkpoint["id"], len(messages)
    except psycopg.Error:
        raise RuntimeError("Could not read the current run or saved checkpoint. Check the database role's permissions.") from None


@contextmanager
def open_colab_session(saved_thread_id=None, *, report=print):
    """Run a read-only live preflight and keep the second database connection for the graph."""
    secrets = read_colab_secrets()
    report("PASS All five Colab Secrets are accessible. Values hidden.")
    with open_inventory_session(secrets, saved_thread_id, report=report) as session:
        yield session


@contextmanager
def open_inventory_session(secrets, saved_thread_id=None, *, report=print):
    """Open the existing inventory graph with server-side credentials."""
    url = secrets["SUPABASE_URL"].strip().rstrip("/")
    pooler = session_pooler_options(secrets["SUPABASE_DB_URI"])
    if url != f"https://{PROJECT_REF}.supabase.co":
        raise ValueError("SUPABASE_URL must match the selected Inventory Agent project.")
    connection_info = psycopg.conninfo.make_conninfo(**pooler)

    with ExitStack() as resources:
        data_http = resources.enter_context(httpx.Client(timeout=httpx.Timeout(20, connect=8)))
        model_http = resources.enter_context(httpx.Client(timeout=httpx.Timeout(45, connect=10)))
        try:
            client = create_client(url, secrets["SUPABASE_KEY"], options=SyncClientOptions(
                httpx_client=data_http, auto_refresh_token=False, persist_session=False,
                postgrest_client_retry=False,
            ))
            snapshot = client.rpc("inventory_snapshot", {}, get=True).execute().data
            run_id = str(UUID(snapshot["state"]["run_id"]))
            products = snapshot["products"]
            if not products or any("scheduled_receipts" not in item for item in products):
                raise ValueError
        except Exception:
            raise RuntimeError("Supabase Data API read failed. Check SUPABASE_URL, the server-side SUPABASE_KEY, "
                               "and the Stage 2 snapshot migration.") from None
        report(f"PASS Supabase Data API authenticated and read {len(products)} active SKUs.")
        service = InventoryService(client)
        config = thread_config(saved_thread_id, run_id) if saved_thread_id else None
        with checkpoint_session(connection_info, require_ssl=True) as (first, first_saver):
            saved_before = read_checkpoint_baseline(first, first_saver, run_id, config)
        report("PASS PostgreSQL session-pooler SSL on port 5432, matching run, and checkpoint versions 0–9.")
        connection, saver = resources.enter_context(checkpoint_session(connection_info, require_ssl=True))
        saved_after = read_checkpoint_baseline(connection, saver, run_id, config)
        report("PASS Reconnected and reverified the checkpoint schema.")
        if config:
            if saved_before != saved_after:
                raise RuntimeError("The saved conversation changed during reconnection. Stop other turns and retry.")
            report(f"PASS Reconnected to the same existing checkpoint ({saved_after[1]} saved messages).")
        else:
            report("PENDING Existing conversation restore. Supply a saved current-run thread ID when you have one.")
        report("Checking the configured OpenAI model with one tool-call probe. This request may incur API usage.")
        try:
            model = ChatOpenAI(model=secrets["OPENAI_MODEL"].strip(), api_key=secrets["OPENAI_API_KEY"],
                               http_client=model_http, timeout=45, max_retries=1)
        except Exception:
            raise RuntimeError("Could not initialize the OpenAI client. Verify the model and API key settings.") from None
        validate_model(model, service)
        report("PASS OpenAI returned a valid tool call. The probe did not execute that tool.")
        yield service, build_graph(service, model, saver), connection


def require_notebook_session(namespace, *, needs_thread=False):
    if namespace.get("active_session") is None:
        raise RuntimeError("Run the Live preflight cell successfully before this cell.")
    if needs_thread and not namespace.get("thread_id"):
        raise RuntimeError("Choose Restore a thread or Reset a scenario before this cell.")

