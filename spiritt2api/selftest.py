from pathlib import Path
import subprocess
import sys


def run():
    """Local mocked test suite; never spends upstream credits."""
    result = subprocess.run([sys.executable, "-m", "pytest", "-q", str(Path(__file__).resolve().parent.parent / "tests")])
    raise SystemExit(result.returncode)
