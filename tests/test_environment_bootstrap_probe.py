"""Exercise the V0 framing probe on each supported CI interpreter."""

import subprocess
import sys
from pathlib import Path


def test_isolated_python_round_trip():
    probe = Path(__file__).resolve().parents[1] / "design" / "v0" / "probe.py"
    output = subprocess.check_output(
        [sys.executable, str(probe), sys.executable], text=True, timeout=20
    )
    assert output.split()[:2] == [sys.version.split()[0]] * 2
    assert output.split()[-1] == "42"
