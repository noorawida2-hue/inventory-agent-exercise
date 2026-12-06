"""Start the local, single-manager Gradio server."""

from .connection import secret
from .gradio_ui import build_gradio_app, launch_gradio_app
from .session import REQUIRED_SECRETS, open_inventory_session


def main():
    try:
        credentials = {name: secret(name) for name in REQUIRED_SECRETS}
    except RuntimeError as error:
        raise SystemExit(str(error)) from None
    try:
        with open_inventory_session(credentials, report=lambda _: None) as (service, graph, db):
            app = build_gradio_app(service, graph, db)
            launch_gradio_app(app)
    except Exception:
        raise SystemExit(
            "Inventory UI could not start. Check the server credentials, model access, "
            "database migrations and operator grants, and whether port 7860 is available."
        ) from None


if __name__ == "__main__":
    main()
