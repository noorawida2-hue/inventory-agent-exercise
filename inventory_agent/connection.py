"""Application wiring for environment variables and optional Colab Secrets."""

import os

from .service import InventoryService


def secret(name):
    value = os.environ.get(name)
    if value:
        return value
    try:
        from google.colab import userdata

        value = userdata.get(name)
    except Exception:
        value = None
    if not value:
        raise RuntimeError(f"Configure {name} in the environment or Colab Secrets")
    return value


def connect_inventory():
    from supabase import create_client

    url = secret("SUPABASE_URL")
    key = secret("SUPABASE_KEY")
    if url.rstrip("/") != "https://sbsojfeiotuajuzrwzdu.supabase.co":
        raise ValueError("SUPABASE_URL must target the selected Inventory Agent project")
    try:
        client = create_client(url, key)
    except Exception:
        raise RuntimeError("Could not initialize the Supabase client") from None
    return InventoryService(client)
