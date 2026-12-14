"""Verify Wave 1 lazy imports, deferred plugin discovery, and lazy action dispatchers."""

from __future__ import annotations

import ast
import os
import subprocess
import sys
from pathlib import Path

import pytest

PROJECT_ROOT = Path(__file__).resolve().parents[1]

HEAVY_MODULES = {
    "scipy",
    "matplotlib",
    "pandas",
    "sklearn",
    "hachoir",
    "exifread",
    "PIL",
    "pyqtgraph",
    "tablib",
    "pyreadr",
    "numpy",
}

STARTUP_LAZY_PROBE = r"""
import sys

HEAVY = {
    "scipy",
    "matplotlib",
    "pandas",
    "sklearn",
    "hachoir",
    "exifread",
    "PIL",
    "pyqtgraph",
    "tablib",
    "pyreadr",
    "numpy",
    "PySide6.QtMultimedia",
}

import boris.core

loaded_after_import = HEAVY & set(sys.modules)
assert not loaded_after_import, f"Heavy modules loaded by import boris.core: {sorted(loaded_after_import)}"
assert "boris.plugins" not in sys.modules, "boris.plugins should not be eagerly imported"

import boris.observation_operations
import boris.project_functions
import boris.utilities

loaded_after_core_helpers = HEAVY & set(sys.modules)
assert not loaded_after_core_helpers, (
    f"Heavy modules loaded by core helper imports: {sorted(loaded_after_core_helpers)}"
)

from PySide6.QtWidgets import QApplication

app = QApplication([])
win = boris.core.MainWindow("", no_first_launch_dialog=True)

loaded_after_window = HEAVY & set(sys.modules)
assert not loaded_after_window, f"Heavy modules loaded by MainWindow init: {sorted(loaded_after_window)}"
assert "boris.plugins" not in sys.modules, "boris.plugins should stay deferred until menu_plugins opens"
assert win._plugins_loaded is False

calls = []
from boris import plugins

orig_load = plugins.load_plugins
orig_add = plugins.add_plugins_to_menu


def tracked_load(owner):
    calls.append("load")
    return orig_load(owner)


def tracked_add(owner):
    calls.append("add")
    return orig_add(owner)


plugins.load_plugins = tracked_load
plugins.add_plugins_to_menu = tracked_add

win.menu_plugins.aboutToShow.emit()
assert win._plugins_loaded is True
assert calls == ["load", "add"], f"Expected single load+add on first menu open, got {calls}"

win.menu_plugins.aboutToShow.emit()
assert calls == ["load", "add"], f"Expected idempotent guard on second menu open, got {calls}"

win.deleteLater()
app.processEvents()
"""


def test_fresh_subprocess_startup_and_mainwindow_defer_heavy_imports_and_plugins(tmp_path):
    env = os.environ.copy()
    env["PYTHONPATH"] = str(PROJECT_ROOT)
    env["QT_QPA_PLATFORM"] = "offscreen"
    env["HOME"] = str(tmp_path)
    env["XDG_CONFIG_HOME"] = str(tmp_path)
    result = subprocess.run(
        [sys.executable, "-c", STARTUP_LAZY_PROBE],
        cwd=PROJECT_ROOT,
        capture_output=True,
        text=True,
        env=env,
        check=False,
    )
    assert result.returncode == 0, f"stdout:\n{result.stdout}\nstderr:\n{result.stderr}"


def test_connections_lazy_dispatchers_resolve_every_target():
    from boris import connections

    source = (PROJECT_ROOT / "boris" / "connections.py").read_text(encoding="utf-8")
    tree = ast.parse(source)
    targets: set[tuple[str, str]] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id == "_call":
            assert len(node.args) >= 2
            mod_name = ast.literal_eval(node.args[0])
            func_name = ast.literal_eval(node.args[1])
            targets.add((mod_name, func_name))

    assert targets, "Expected lazy _call sites in boris/connections.py"
    referenced_modules = {mod_name for mod_name, _ in targets}
    assert referenced_modules == set(connections._LAZY_MODULES)

    for mod_name, func_name in sorted(targets):
        mod = getattr(connections, mod_name)
        fn = getattr(mod, func_name)
        assert callable(fn), f"{mod_name}.{func_name} is not callable"

    with pytest.raises(AttributeError):
        _ = connections._nonexistent_lazy_module_for_test


def test_core_lazy_module_self_replaces_and_supports_monkeypatch(monkeypatch):
    from boris import core

    proxy = core._LazyModule(".version", "_test_lazy_version")
    monkeypatch.setitem(core.__dict__, "_test_lazy_version", proxy)

    assert proxy.__version__ == core.__version__
    assert core.__dict__["_test_lazy_version"] is core.version

    proxy2 = core._LazyModule(".version", "_test_lazy_version2")
    monkeypatch.setitem(core.__dict__, "_test_lazy_version2", proxy2)
    monkeypatch.setattr(proxy2, "_wave1_sentinel", "ok", raising=False)
    assert core.version._wave1_sentinel == "ok"
