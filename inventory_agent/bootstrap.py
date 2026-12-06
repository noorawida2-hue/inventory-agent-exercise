"""Install pinned dependencies into the notebook kernel and verify that kernel can import them."""

import importlib
import subprocess
import sys
from importlib import metadata

KERNEL_IMPORTS = (
    "psycopg", "psycopg_binary", "langgraph.graph", "langgraph.prebuilt",
    "langgraph.checkpoint.postgres", "langchain_openai", "langchain_core.tools",
    "supabase", "httpx", "pydantic",
)


def installed_pin_mismatches(pins):
    mismatches = {}
    for pin in pins:
        name, expected = pin.split("==", 1)
        try:
            actual = metadata.version(name)
        except metadata.PackageNotFoundError:
            actual = None
        if actual != expected:
            mismatches[name] = (actual, expected)
    return mismatches


def _distribution_name(name):
    return name.lower().replace("_", "-").replace(".", "-")


def _loaded_affected_modules(mismatches):
    changed = {_distribution_name(name) for name in mismatches}
    return sorted(name for name, distributions in metadata.packages_distributions().items()
                  if name in sys.modules and any(_distribution_name(dist) in changed for dist in distributions))


def _validate_kernel_imports(pins):
    expected_versions = {_distribution_name(name): version for name, version in
                         (pin.split("==", 1) for pin in pins)}
    importlib.invalidate_caches()
    for module_name in KERNEL_IMPORTS:
        try:
            module = importlib.import_module(module_name)
        except Exception as error:
            raise RuntimeError(
                f"The active kernel cannot import {module_name} ({type(error).__name__}). "
                "Restart the Colab session, then run the dependency setup again."
            ) from None
        expected = expected_versions.get(_distribution_name(module_name))
        actual = getattr(module, "__version__", None)
        if expected and isinstance(actual, str) and actual != expected:
            raise RuntimeError(f"The kernel still has an older copy of {module_name} loaded. "
                               "Restart the Colab session and rerun setup.")


def prepare_kernel(pins, *, report=print):
    """Return only when the same Python 3.12 kernel can import the exact pinned environment."""
    if not sys.executable or sys.version_info[:2] != (3, 12):
        raise RuntimeError(
            f"The notebook kernel is Python {sys.version_info.major}.{sys.version_info.minor}; Python 3.12 is required. "
            "In Colab choose Runtime > Change runtime type > Runtime Version > 2026.07, reconnect, and rerun setup."
        )
    report(f"PASS Python {sys.version.split()[0]} · active kernel {sys.executable}")
    before = installed_pin_mismatches(pins)
    if before:
        affected = _loaded_affected_modules(before)
        report(f"Installing pinned packages with this kernel ({len(before)} missing or different).")
        command = [sys.executable, "-m", "pip", "install", "--disable-pip-version-check", "--quiet", *pins]
        try:
            result = subprocess.run(command, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                                    check=False, timeout=300)
        except (OSError, subprocess.TimeoutExpired):
            raise RuntimeError("The active-kernel pip process could not finish. Check the Colab connection and rerun setup.") from None
        if result.returncode:
            raise RuntimeError(f"Package installation exited with code {result.returncode}. "
                               "Confirm the Python 3.12 runtime is connected to PyPI and rerun setup.")
        if installed_pin_mismatches(pins):
            raise RuntimeError("pip completed, but the active kernel cannot see the exact pins. "
                               "Restart the Colab session, then rerun the dependency setup.")
        if affected:
            report("PASS Exact package versions installed on disk.")
            raise RuntimeError("Colab already loaded libraries replaced by pip. Choose Runtime > Restart session, "
                               "then rerun setup. Keep the same runtime so the installed packages are retained.")
    _validate_kernel_imports(pins)
    report(f"PASS {len(pins)} exact package pins and all {len(KERNEL_IMPORTS)} required imports in this kernel.")

