"""Behaviour contract for ``XiaomiDirectoryParser.scan_directory`` cancellation.

The cancel callback's exception must propagate out of the scan so the
Celery task sees the cancellation. (The former white-box pins —
``os.path.isdir`` invocation sets and the iteration index at which
``cancel_check`` runs — asserted on implementation internals and were
removed.)
"""

from __future__ import annotations

import pytest

from src.adapters.xiaomi_parser import XiaomiDirectoryParser


def test_scan_directory_cancel_check_still_raises(tmp_path) -> None:
    for day in range(1, 6):
        for hour in range(24):
            (tmp_path / f"202601{day:02d}{hour:02d}").mkdir()

    def cancel_check() -> None:
        raise RuntimeError("cancelled")

    parser = XiaomiDirectoryParser(str(tmp_path))
    with pytest.raises(RuntimeError, match="cancelled"):
        parser.scan_directory(cancel_check=cancel_check)
