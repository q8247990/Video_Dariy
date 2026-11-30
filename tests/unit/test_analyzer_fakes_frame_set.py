"""Hermetic-import pin for ``tests.fakes.bootstrap_fakes``.

Importing the fakes in a fresh interpreter must not load any
``src.infrastructure`` module — the fake stays hermetic to the backend's
external-system adapters.
"""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parents[2]


def test_bootstrap_fakes_import_does_not_load_infrastructure() -> None:
    """Module load of the fakes must not pull in src.infrastructure.

    The check runs in a fresh interpreter and prints its result; the
    test session's own imports cannot mask it.
    """

    code = (
        "import sys\n"
        "import tests.fakes.bootstrap_fakes\n"
        "loaded = [m for m in sys.modules if m.startswith('src.infrastructure')]\n"
        "print(','.join(sorted(loaded)) or 'NOT_LOADED')\n"
    )
    result = subprocess.run(
        [sys.executable, "-c", code],
        cwd=PROJECT_ROOT,
        capture_output=True,
        text=True,
    )

    assert result.returncode == 0, f"fresh import of bootstrap_fakes failed:\n{result.stderr}"
    assert result.stdout.strip() == "NOT_LOADED", (
        f"infrastructure modules loaded at import: {result.stdout.strip()!r}"
    )
