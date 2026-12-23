"""Compatibility checks for the domain-based package layout."""

from __future__ import annotations

import importlib
import os
import pickle
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]


@pytest.mark.parametrize(
    ("old_name", "new_name"),
    [
        ("toolregistry.tool", "toolregistry.tools.tool"),
        ("toolregistry.parameter_models", "toolregistry.tools.parameter_models"),
        ("toolregistry.schema_diff", "toolregistry.tools.schema_diff"),
        ("toolregistry.tool_wrapper", "toolregistry.tools.wrapper"),
        ("toolregistry.netpolicy", "toolregistry.transport.netpolicy"),
    ],
)
def test_compatibility_path_resolves_to_implementation(old_name, new_name):
    assert importlib.import_module(old_name) is importlib.import_module(new_name)


def test_tool_patch_through_old_path_affects_implementation(monkeypatch):
    old = importlib.import_module("toolregistry.tool")
    new = importlib.import_module("toolregistry.tools.tool")
    sentinel = object()
    monkeypatch.setattr(old, "_generate_parameters_model", sentinel)
    assert new._generate_parameters_model is sentinel


def test_netpolicy_patch_through_public_path_affects_implementation(monkeypatch):
    old = importlib.import_module("toolregistry.netpolicy")
    new = importlib.import_module("toolregistry.transport._netpolicy")
    sentinel = object()
    monkeypatch.setattr(old, "_resolve", sentinel)
    assert new._resolve is sentinel


def test_public_classes_keep_pickle_round_trip():
    tool_module = importlib.import_module("toolregistry.tool")
    wrapper_module = importlib.import_module("toolregistry.tool_wrapper")
    assert pickle.loads(pickle.dumps(tool_module.Tool)) is tool_module.Tool
    assert (
        pickle.loads(pickle.dumps(wrapper_module.BaseToolWrapper))
        is wrapper_module.BaseToolWrapper
    )


@pytest.mark.parametrize(
    "module_name",
    [
        "toolregistry.tool",
        "toolregistry.parameter_models",
        "toolregistry.schema_diff",
        "toolregistry.tool_wrapper",
        "toolregistry.netpolicy",
    ],
)
def test_deprecated_public_alias_warns_and_names_removal_release(module_name):
    code = f"import warnings\nwarnings.simplefilter('always')\nimport {module_name}\n"
    env = {**os.environ, "PYTHONPATH": str(ROOT / "src")}
    result = subprocess.run(
        [sys.executable, "-c", code],
        capture_output=True,
        text=True,
        env=env,
        check=False,
    )
    assert result.returncode == 0, result.stderr
    assert "deprecated" in result.stderr.lower()
    assert "0.23" in result.stderr
