"""The code base type-checks cleanly (pyright, configuration in pyproject.toml).

This is what would have caught ``float.isoformat()`` in the MCP status tool: a field typed ``float`` that
was used as a ``datetime``. It runs the real checker, so it needs pyright in the dev environment.
"""

import json
import shutil
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
PYRIGHT = shutil.which("pyright", path=str(Path(ROOT / ".venv" / "bin")))


@pytest.mark.skipif(PYRIGHT is None, reason="pyright is not installed (uv sync installs the dev group)")
def test_pyright_reports_no_errors_in_src():
    result = subprocess.run(
        [PYRIGHT, "--outputjson"], cwd=ROOT, capture_output=True, text=True, timeout=600, check=False
    )
    report = json.loads(result.stdout)
    errors = [
        f"{Path(d['file']).relative_to(ROOT)}:{d['range']['start']['line'] + 1} {d.get('rule', '')} {d['message'].splitlines()[0]}"
        for d in report["generalDiagnostics"]
        if d["severity"] == "error"
    ]
    assert not errors, "type errors:\n" + "\n".join(errors)
    assert report["summary"]["filesAnalyzed"] > 50, "pyright analysed suspiciously few files: check [tool.pyright]"
