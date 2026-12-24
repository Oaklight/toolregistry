"""The vendored MCP client must not mutate ``sys.path`` on import."""

import subprocess
import sys
import textwrap


def test_importing_the_vendored_mcp_client_leaves_sys_path_alone():
    code = textwrap.dedent(
        """
        import sys
        before = list(sys.path)
        import toolregistry.integrations.mcp.client  # noqa: F401
        assert sys.path == before, [p for p in sys.path if p not in before]
        """
    )
    result = subprocess.run(
        [sys.executable, "-c", code], capture_output=True, text=True
    )
    assert result.returncode == 0, result.stderr
