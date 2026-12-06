"""Exercise the kernel bootstrap without invoking pip or needing Colab."""

import ast
import json
import sys
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

from inventory_agent import bootstrap

PINS = ["psycopg==3.3.9"]
ROOT = Path(__file__).resolve().parents[1]


class KernelBootstrapTests(unittest.TestCase):
    def test_rejects_python_313_before_pip(self):
        class Version(tuple):
            major, minor = 3, 13

        with (patch.object(sys, "version_info", Version((3, 13, 18))),
              patch.object(bootstrap.subprocess, "run") as pip):
            with self.assertRaisesRegex(RuntimeError, r"2026\.07"):
                bootstrap.prepare_kernel(PINS, report=Mock())
            pip.assert_not_called()

    def test_uses_active_interpreter_and_checks_import_after_pip(self):
        with (patch.object(bootstrap, "installed_pin_mismatches", side_effect=[{"psycopg": (None, "3.3.9")}, {}]),
              patch.object(bootstrap, "_loaded_affected_modules", return_value=[]),
              patch.object(bootstrap.subprocess, "run", return_value=SimpleNamespace(returncode=0)) as pip,
              patch.object(bootstrap, "_validate_kernel_imports") as imports):
            bootstrap.prepare_kernel(PINS, report=Mock())
        self.assertEqual(pip.call_args.args[0][:4], [sys.executable, "-m", "pip", "install"])
        self.assertEqual(pip.call_args.args[0][-1], PINS[0])
        imports.assert_called_once_with(PINS)

    def test_successful_subprocess_does_not_hide_missing_kernel_pin(self):
        mismatch = {"psycopg": (None, "3.3.9")}
        with (patch.object(bootstrap, "installed_pin_mismatches", return_value=mismatch),
              patch.object(bootstrap, "_loaded_affected_modules", return_value=[]),
              patch.object(bootstrap.subprocess, "run", return_value=SimpleNamespace(returncode=0)),
              patch.object(bootstrap, "_validate_kernel_imports") as imports):
            with self.assertRaisesRegex(RuntimeError, "active kernel cannot see the exact pins"):
                bootstrap.prepare_kernel(PINS, report=Mock())
            imports.assert_not_called()

    def test_requests_restart_after_replacing_loaded_library(self):
        with (patch.object(bootstrap, "installed_pin_mismatches", side_effect=[{"psycopg": ("3.2", "3.3.9")}, {}]),
              patch.object(bootstrap, "_loaded_affected_modules", return_value=["psycopg"]),
              patch.object(bootstrap.subprocess, "run", return_value=SimpleNamespace(returncode=0)),
              patch.object(bootstrap, "_validate_kernel_imports") as imports):
            with self.assertRaisesRegex(RuntimeError, "Restart session"):
                bootstrap.prepare_kernel(PINS, report=Mock())
            imports.assert_not_called()

    def test_exact_pins_skip_pip_but_import_errors_stop_bootstrap(self):
        def load(name):
            if name == "psycopg":
                raise ModuleNotFoundError("example private error")
            return SimpleNamespace()

        with (patch.object(bootstrap, "installed_pin_mismatches", return_value={}),
              patch.object(bootstrap.subprocess, "run") as pip,
              patch.object(bootstrap.importlib, "import_module", side_effect=load)):
            with self.assertRaisesRegex(RuntimeError, r"active kernel cannot import psycopg \(ModuleNotFoundError\)"):
                bootstrap.prepare_kernel(PINS, report=Mock())
            pip.assert_not_called()

    def test_saved_notebook_order_pins_and_cleared_outputs(self):
        notebook = json.loads((ROOT / "Inventory_Agent_Stage_3.ipynb").read_text(encoding="utf-8"))
        cells = [cell for cell in notebook["cells"] if cell["cell_type"] == "code"]
        ids = [cell["id"] for cell in cells]
        self.assertEqual(ids[:8], ["install", "calculations", "planning", "service", "tools", "agent", "session", "scenarios"])
        self.assertEqual(ids[8:], ["gradio_ui", "open", "restore", "reset", "run", "outcome", "followup",
                                   "receive", "launch-ui", "close"])
        for cell in cells:
            self.assertEqual(cell["outputs"], [])
            self.assertIsNone(cell["execution_count"])
            tree = ast.parse("".join(cell["source"]), filename=cell["id"])
            imports = [node for node in ast.walk(tree) if isinstance(node, (ast.Import, ast.ImportFrom))]
            for node in imports:
                for name in node.names:
                    self.assertFalse(name.name.startswith("inventory_agent"))
                if isinstance(node, ast.ImportFrom):
                    self.assertEqual(node.level, 0)
                    self.assertFalse((node.module or "").startswith("inventory_agent"))
        install = ast.parse("".join(cells[0]["source"]))
        assignment = next(node for node in install.body if isinstance(node, ast.Assign)
                          and isinstance(node.targets[0], ast.Name) and node.targets[0].id == "PINNED_PACKAGES")
        self.assertEqual(ast.literal_eval(assignment.value), [
            line
            for filename in ("requirements-stage3.txt", "requirements-ui.txt")
            for line in (ROOT / filename).read_text(encoding="utf-8-sig").splitlines()
            if line and not line.startswith(("#", "-r "))
        ])

