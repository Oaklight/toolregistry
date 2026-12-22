"""Tests for the PtcTool (PTC meta-tool)."""

import threading

import pytest

from toolregistry import (
    PermissionPolicy,
    PermissionResult,
    ToolMetadata,
    ToolRegistry,
    ToolTag,
)
from toolregistry.runtimes import PTC_TOOL_NAME, PtcTool


@pytest.fixture
def registry():
    """Registry with a couple of tools registered."""
    reg = ToolRegistry()

    def add(a: int, b: int) -> int:
        """Add two numbers."""
        return a + b

    def multiply(a: int, b: int) -> int:
        """Multiply two numbers."""
        return a * b

    reg.register(add)
    reg.register(multiply)
    return reg


class TestPtcTool:
    def test_basic_execution(self, registry):
        executor = PtcTool(registry)
        result = executor.execute("print(1 + 2)")
        assert result.strip() == "3"

    def test_math_import(self, registry):
        executor = PtcTool(registry)
        result = executor.execute("import math; print(math.pi)")
        assert "3.14" in result

    def test_error_returns_stderr(self, registry):
        executor = PtcTool(registry)
        result = executor.execute("1 / 0")
        assert "Error:" in result
        assert "ZeroDivisionError" in result

    def test_dangerous_code_rejected(self, registry):
        executor = PtcTool(registry)
        with pytest.raises(ValueError, match="Import not allowed"):
            executor.execute("import os; os.system('ls')")

    def test_call_tool_in_namespace(self, registry):
        """Tools are directly callable in the code namespace."""
        executor = PtcTool(registry)
        result = executor.execute("print(add(a=3, b=4))")
        assert result.strip() == "7"

    def test_call_multiple_tools(self, registry):
        """Multi-tool orchestration in a single code block."""
        executor = PtcTool(registry)
        code = (
            "s = add(a=10, b=20)\n"
            "p = multiply(a=s, b=3)\n"
            "print(f'sum={s}, product={p}')"
        )
        result = executor.execute(code)
        assert "sum=30" in result
        assert "product=90" in result

    def test_namespace_excludes_self(self, registry):
        """code_execution tool should not be in its own namespace."""
        registry.ptc.enable()
        tool = registry.get_tool(PTC_TOOL_NAME)
        result = tool.run({"code": f"print('{PTC_TOOL_NAME}' in dir())"})
        assert result.strip() == "False"

    def test_tool_doc_accessible(self, registry):
        """Tool docstring accessible via __doc__ (for help())."""
        executor = PtcTool(registry)
        result = executor.execute("print(add.__doc__)")
        assert "Add two numbers" in result

    def test_multiline_computation(self, registry):
        executor = PtcTool(registry)
        code = (
            "results = []\n"
            "for i in range(5):\n"
            "    results.append(add(a=i, b=i*10))\n"
            "print(results)"
        )
        result = executor.execute(code)
        assert "[0, 11, 22, 33, 44]" in result

    def test_syntax_error_rejected(self, registry):
        executor = PtcTool(registry)
        with pytest.raises(SyntaxError):
            executor.execute("def")


class TestRegistryIntegration:
    def test_enable_ptc(self, registry):
        registry.ptc.enable()
        assert PTC_TOOL_NAME in registry
        assert registry.ptc.enabled

    def test_enable_twice_raises(self, registry):
        registry.ptc.enable()
        with pytest.raises(ValueError, match="already enabled"):
            registry.ptc.enable()

    def test_re_enable_after_disable(self, registry):
        registry.ptc.enable(timeout=10)
        registry.ptc.disable()
        registry.ptc.enable(timeout=60)  # should work
        assert registry.ptc.enabled

    def test_disable_ptc_tool(self, registry):
        registry.ptc.enable()
        assert PTC_TOOL_NAME in registry
        registry.ptc.disable()
        assert PTC_TOOL_NAME not in registry

    def test_disable_noop_when_not_enabled(self, registry):
        registry.ptc.disable()  # should not raise

    def test_last_invocation_id_preserved_after_disable(self, registry):
        registry.ptc.enable()
        tool = registry.get_tool(PTC_TOOL_NAME)
        tool.run({"code": "print(add(a=1, b=2))"})
        inv_id = registry.ptc.last_invocation_id
        assert inv_id is not None

        registry.ptc.disable()
        assert registry.ptc.last_invocation_id == inv_id

    def test_ptc_tool_tool_schema(self, registry):
        registry.ptc.enable()
        tool = registry.get_tool(PTC_TOOL_NAME)
        assert tool is not None
        assert "code" in tool.parameters.get("properties", {})

    def test_execute_via_registry(self, registry):
        registry.ptc.enable()
        tool = registry.get_tool(PTC_TOOL_NAME)
        result = tool.run({"code": "print(42)"})
        assert "42" in result

    def test_execute_tool_call_via_registry(self, registry):
        """Full end-to-end: LLM tool call → code execution → tool invocation."""
        registry.ptc.enable()
        tool = registry.get_tool(PTC_TOOL_NAME)
        result = tool.run({"code": "print(add(a=100, b=200))"})
        assert "300" in result


class TestNamespaceAliases:
    """Tool names that are not Python identifiers are exposed as aliases."""

    @pytest.fixture
    def namespaced(self):
        reg = ToolRegistry()

        def grep(pattern: str) -> str:
            """Search."""
            return f"grep:{pattern}"

        def read(path: str) -> str:
            """Read."""
            return f"read:{path}"

        reg.register(grep, namespace="fs/file_search")
        reg.register(read, namespace="reader")
        return reg

    def test_separators_become_underscores(self, namespaced):
        result = PtcTool(namespaced).execute(
            "print(fs_file_search_grep(pattern='x'), reader_read(path='p'))"
        )
        assert "grep:x" in result
        assert "read:p" in result

    def test_alias_collision_gets_numeric_suffix(self):
        reg = ToolRegistry()

        def a() -> str:
            return "plain"

        def b() -> str:
            return "namespaced"

        reg.register(a, name="x_y")
        # Registration normalizes "-" to "_", but keeps "/", so the two
        # registered names stay distinct until the alias mapping collides.
        reg.register(b, name="x/y")
        ns = PtcTool(reg)._build_namespace("tr_ptc_test")
        # The valid identifier keeps its spelling; the other tool is aliased.
        assert ns["x_y"]() == "plain"
        assert ns["x_y_2"]() == "namespaced"

    def test_keyword_and_leading_digit(self):
        from toolregistry.runtimes._ptc_tool import _python_alias

        assert _python_alias("class", set()) == "class_"
        assert _python_alias("1-tool", set()) == "_1_tool"
        assert _python_alias("a-b", {"a_b"}) == "a_b_2"


class TestCodecell04Features:
    """PTC behaviour under codecell 0.4 admission limits."""

    def test_batch_of_more_ptc_calls_runs_without_admission_errors(self, registry):
        from toolregistry.llm.tool_calls import ToolCall, ToolCallResult

        registry.ptc.enable(timeout=20)
        assert registry.get_tool(PTC_TOOL_NAME).metadata.is_concurrency_safe is False
        calls = [
            ToolCall(
                id=f"call_{i}",
                name=PTC_TOOL_NAME,
                arguments='{"code": "print(add(a=1, b=2))"}',
            )
            for i in range(5)
        ]
        results = registry.execute_tool_calls(calls)
        assert all(isinstance(result, ToolCallResult) for result in results)
        assert [result.result.strip() for result in results] == ["3"] * 5


class TestRunErrors:
    def test_rejected_code_returns_reason(self, registry):
        registry.ptc.enable()
        tool = registry.get_tool(PTC_TOOL_NAME)
        result = tool.run({"code": "import os"})
        assert result.startswith("Error: code rejected")
        assert "Import not allowed" in result

    def test_syntax_error_returns_reason(self, registry):
        registry.ptc.enable()
        tool = registry.get_tool(PTC_TOOL_NAME)
        result = tool.run({"code": "def"})
        assert result.startswith("Error: code rejected")

    def test_execute_still_raises(self, registry):
        with pytest.raises(ValueError):
            PtcTool(registry).execute("import os")

    def test_description_documents_naming_and_errors(self):
        from toolregistry.runtimes import PTC_TOOL_DESCRIPTION

        assert "underscore" in PTC_TOOL_DESCRIPTION
        assert "RuntimeError" in PTC_TOOL_DESCRIPTION


class TestCodecell03Features:
    """PTC behaviour from codecell 0.3.0: partial output, limits, ToolError."""

    @pytest.fixture
    def blocking_registry(self):
        reg = ToolRegistry()
        release = threading.Event()

        def wait_tool() -> str:
            """Block until released."""
            release.wait(30)
            return "late"

        reg.register(wait_tool)
        yield reg, release
        release.set()

    def test_timeout_names_inflight_tool_and_keeps_partial_output(
        self, blocking_registry
    ):
        reg, _ = blocking_registry
        result = PtcTool(reg).execute(
            "print('before')\nwait_tool()",
            timeout=2,
        )
        assert result.startswith("Error: execution timed out")
        assert "wait_tool" in result
        assert "before" in result

    def test_tool_timeout_surfaces_tool_error_in_code(self, blocking_registry):
        reg, _ = blocking_registry
        code = (
            "try:\n"
            "    wait_tool()\n"
            "except ToolError as exc:\n"
            "    print(type(exc).__name__, exc.tool, exc.error_type)\n"
        )
        result = PtcTool(reg, tool_timeout=0.5).execute(code)
        assert "ToolError wait_tool ToolTimeout" in result

    def test_max_tool_calls_rejects_extra_calls(self, registry):
        code = (
            "print(add(a=1, b=2))\n"
            "try:\n"
            "    multiply(a=2, b=3)\n"
            "except ToolError as exc:\n"
            "    print(exc.error_type)\n"
        )
        result = PtcTool(registry, max_tool_calls=1).execute(code)
        assert "3" in result
        assert "ToolCallLimit" in result

    def test_tool_error_exposes_tool_and_message(self):
        reg = ToolRegistry()

        def boom() -> str:
            """Always fails."""
            raise ValueError("bad input")

        reg.register(boom)
        code = (
            "try:\n"
            "    boom()\n"
            "except ToolError as exc:\n"
            "    print(exc.tool, exc.error_type, exc.message)\n"
        )
        result = PtcTool(reg).execute(code)
        assert "boom ValueError bad input" in result

    def test_failure_keeps_partial_stdout(self, registry):
        result = PtcTool(registry).execute("print('partial')\n1 / 0")
        assert "ZeroDivisionError" in result
        assert "partial" in result

    def test_permission_denied_tool_raises_and_does_not_run(self):
        reg = ToolRegistry()
        calls: list[str] = []

        def danger() -> str:
            """Do the dangerous thing."""
            calls.append("ran")
            return "done"

        reg.register(danger, metadata=ToolMetadata(tags={ToolTag.DESTRUCTIVE}))
        reg.set_permission_policy(
            PermissionPolicy(rules=[], fallback=PermissionResult.DENY)
        )
        code = (
            "try:\n"
            "    danger()\n"
            "except RuntimeError as exc:\n"
            "    print(type(exc).__name__, exc)\n"
        )
        result = PtcTool(reg).execute(code)
        assert "PermissionError" in result
        assert "denied" in result
        assert calls == []

    def test_invalid_limits_rejected_early(self, registry):
        with pytest.raises(ValueError, match="tool_timeout"):
            PtcTool(registry, tool_timeout=0)
        with pytest.raises(ValueError, match="max_tool_calls"):
            PtcTool(registry, max_tool_calls=-1)

    def test_enable_passes_limits(self, registry):
        registry.ptc.enable(tool_timeout=5, max_tool_calls=3)
        assert registry.ptc.enabled
        assert PTC_TOOL_NAME in registry
        registry.ptc.disable()
