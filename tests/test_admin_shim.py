"""The admin panel moved to toolregistry-server; core keeps a lazy shim."""

from __future__ import annotations

import sys
import types
import warnings

import pytest
import toolregistry
from toolregistry import ToolRegistry


def test_admin_names_are_no_longer_eager_exports():
    for name in (
        "AdminServer",
        "AdminInfo",
        "AdminExtension",
        "ADMIN_EXTENSION_API",
        "TokenAuth",
    ):
        assert name not in toolregistry.__all__


def test_admin_name_forwards_to_server_with_deprecation_warning(monkeypatch):
    sentinel = object()
    server = types.ModuleType("toolregistry_server")
    admin = types.ModuleType("toolregistry_server.admin")
    admin.AdminServer = sentinel  # type: ignore[attr-defined]
    server.admin = admin  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "toolregistry_server", server)
    monkeypatch.setitem(sys.modules, "toolregistry_server.admin", admin)

    with pytest.warns(DeprecationWarning, match="toolregistry_server.admin"):
        assert toolregistry.AdminServer is sentinel  # type: ignore[attr-defined]


def test_admin_name_without_server_raises_a_clear_import_error(monkeypatch):
    monkeypatch.setitem(sys.modules, "toolregistry_server", None)
    with pytest.raises(ImportError, match="pip install toolregistry-server"):
        toolregistry.AdminServer  # type: ignore[attr-defined]


def test_unknown_attribute_still_raises_attribute_error():
    with pytest.raises(AttributeError):
        toolregistry.DoesNotExist  # type: ignore[attr-defined]


def test_enable_admin_without_server_says_where_it_went(monkeypatch):
    monkeypatch.setitem(sys.modules, "toolregistry_server", None)
    with pytest.raises(ImportError, match="moved to toolregistry-server"):
        ToolRegistry().enable_admin(port=0)


def test_execution_log_lives_in_its_own_module():
    from toolregistry.executor.execution_log import (
        ExecutionLog,
        ExecutionLogEntry,
        ExecutionStatus,
        warning_collector,
    )
    from toolregistry import ExecutionLog as TopExecutionLog

    assert ExecutionLog is TopExecutionLog
    assert ExecutionLogEntry is not None
    assert ExecutionStatus is not None
    assert callable(warning_collector)
    assert warnings
