"""One-shot cleanup of the legacy NAS merged cache (wave-6 todo 64).

Background: before wave-6 the merged playback cache was written to
``<VIDEO_ROOT_PATH>/session_merged`` (the NAS share). Wave-6 moved it to
``<PLAYBACK_CACHE_ROOT>/session_merged`` on local disk with TTL + LRU
(see ``src/services/session_video.py`` and the README 回放缓存 notes), so
whatever the old releases left on the NAS never expires and needs a single
controlled removal. ``python -m src.reset_pipeline_data`` also wipes the
directory, but only as part of a full pipeline reset; this script is the
standalone cleanup for deployments that must NOT reset the database.

The tool deletes EXACTLY ``<video-root>/session_merged`` and refuses
anything else. Safety guards (any violation aborts with exit code 2 and
deletes nothing):

* the video root must be an absolute path and must not be ``/``;
* after ``os.path.realpath`` resolution the target must be the directory
  named ``session_merged`` sitting directly inside the resolved video root
  — a ``session_merged`` symlink pointing elsewhere is refused;
* the target must sit strictly inside at least one allowed root
  (``--allowed-root``, repeatable; when omitted the resolved video root is
  the only allowed root);
* a same-named object that exists but is not a directory is refused.

``--dry-run`` semantics are the default: nothing is deleted unless ``--yes``
is passed explicitly. Example:

    # preview (also the default when neither flag is given)
    python3 -m scripts.cleanup_legacy_merged_cache
    # actually delete inside the backend container
    python3 -m scripts.cleanup_legacy_merged_cache --yes
    # explicit roots, e.g. ops runs it from outside the container
    python3 -m scripts.cleanup_legacy_merged_cache \
        --video-root /mnt/nas/videos --allowed-root /mnt/nas/videos --yes
"""

from __future__ import annotations

import argparse
import os
import shutil
import sys
from collections.abc import Sequence
from pathlib import Path

#: Directory name of the pre-wave-6 merged playback cache under VIDEO_ROOT_PATH.
LEGACY_MERGED_DIRNAME = "session_merged"

EXIT_OK = 0
EXIT_GUARD = 2


class CleanupGuardError(ValueError):
    """Raised when a safety guard refuses the requested cleanup."""


def _real_absolute_root(value: str | os.PathLike[str], label: str) -> Path:
    """Validate a root: absolute, expandable, and not the filesystem root."""
    path = Path(value).expanduser()
    if not path.is_absolute():
        raise CleanupGuardError(f"{label} must be an absolute path, got: {path}")
    real = Path(os.path.realpath(path))
    if str(real) == os.sep:
        raise CleanupGuardError(f"{label} must not be the filesystem root '/'")
    return real


def _is_strictly_under(child: Path, root: Path) -> bool:
    return root in child.parents


def resolve_legacy_merged_target(
    video_root: str | os.PathLike[str],
    allowed_roots: Sequence[str | os.PathLike[str]] = (),
) -> Path:
    """Return the legacy merged directory, only after every guard passes.

    ``allowed_roots`` empty means "the resolved video root is the only
    allowed root"; providing it narrows/widens the whitelist explicitly.
    """
    real_root = _real_absolute_root(video_root, "video root")
    target = real_root / LEGACY_MERGED_DIRNAME
    real_target = Path(os.path.realpath(target))
    if real_target.name != LEGACY_MERGED_DIRNAME or real_target.parent != real_root:
        raise CleanupGuardError(
            f"refusing: {target} resolves to {real_target}, which is not the "
            f"directory '{LEGACY_MERGED_DIRNAME}' directly inside {real_root} "
            "(possible symlink escape)"
        )
    allowed = (
        [_real_absolute_root(root, "allowed root") for root in allowed_roots]
        if allowed_roots
        else [real_root]
    )
    if not any(_is_strictly_under(real_target, root) for root in allowed):
        raise CleanupGuardError(f"refusing: {real_target} is not inside any allowed root {allowed}")
    if real_target.exists() and not real_target.is_dir():
        raise CleanupGuardError(f"refusing: {real_target} exists but is not a directory")
    return real_target


def summarize_merged_tree(target: Path) -> tuple[int, int, int]:
    """Return ``(files, dirs, total_bytes)`` for the subtree at target."""
    files = 0
    dirs = 0
    total_bytes = 0
    for item in target.rglob("*"):
        if item.is_symlink():
            files += 1
        elif item.is_dir():
            dirs += 1
        else:
            files += 1
            try:
                total_bytes += item.stat().st_size
            except OSError:
                continue
    return files, dirs, total_bytes


def _human_bytes(size: int) -> str:
    value = float(size)
    for unit in ("B", "KiB", "MiB", "GiB", "TiB"):
        if value < 1024.0 or unit == "TiB":
            return f"{value:.1f} {unit}" if unit != "B" else f"{int(value)} B"
        value /= 1024.0
    return f"{value:.1f} TiB"  # pragma: no cover - loop always returns earlier


def cleanup_legacy_merged_cache(
    video_root: str | os.PathLike[str],
    allowed_roots: Sequence[str | os.PathLike[str]] = (),
    dry_run: bool = True,
) -> dict[str, object]:
    """Delete ``<video_root>/session_merged`` (guarded); dry-run by default.

    Returns a stats dict: ``target`` / ``action`` (``nothing_to_delete`` |
    ``would_delete`` | ``deleted``) / ``dry_run`` / ``files`` / ``dirs`` /
    ``bytes``. Raises :class:`CleanupGuardError` on any guard violation.
    """
    target = resolve_legacy_merged_target(video_root, allowed_roots)
    stats: dict[str, object] = {"target": str(target), "dry_run": dry_run}
    if not target.exists():
        stats.update({"action": "nothing_to_delete", "files": 0, "dirs": 0, "bytes": 0})
        return stats

    files, dirs, total_bytes = summarize_merged_tree(target)
    if dry_run:
        stats.update({"action": "would_delete", "files": files, "dirs": dirs, "bytes": total_bytes})
    else:
        shutil.rmtree(target)
        stats.update({"action": "deleted", "files": files, "dirs": dirs, "bytes": total_bytes})
    return stats


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="cleanup_legacy_merged_cache",
        description=(
            "One-shot removal of the legacy merged playback cache at "
            "<video-root>/session_merged (the only path this tool ever deletes). "
            "Dry-run unless --yes is given."
        ),
    )
    parser.add_argument(
        "--video-root",
        default=None,
        help="video root whose legacy session_merged cache to remove "
        "(default: settings.VIDEO_ROOT_PATH)",
    )
    parser.add_argument(
        "--allowed-root",
        action="append",
        default=[],
        dest="allowed_roots",
        metavar="PATH",
        help="whitelist root the target must live inside (repeatable); "
        "omit to allow only the resolved video root",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="report what would be deleted and exit without deleting (the default)",
    )
    parser.add_argument(
        "--yes",
        action="store_true",
        help="actually delete; required because dry-run is the default",
    )
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    args = build_parser().parse_args(list(argv) if argv is not None else None)
    if args.dry_run and args.yes:
        print("guard: --dry-run and --yes are mutually exclusive", file=sys.stderr)
        return EXIT_GUARD
    dry_run = not args.yes

    video_root = args.video_root
    if video_root is None:
        try:
            from src.core.config import settings
        except ImportError as exc:  # pragma: no cover - depends on deployment layout
            print(f"guard: cannot resolve VIDEO_ROOT_PATH ({exc})", file=sys.stderr)
            return EXIT_GUARD
        video_root = settings.VIDEO_ROOT_PATH

    try:
        stats = cleanup_legacy_merged_cache(video_root, args.allowed_roots, dry_run=dry_run)
    except CleanupGuardError as exc:
        print(f"guard: {exc}", file=sys.stderr)
        return EXIT_GUARD

    print(f"target: {stats['target']}")
    print("mode: " + ("dry-run (pass --yes to delete)" if stats["dry_run"] else "DELETE (--yes)"))
    size = _human_bytes(int(stats["bytes"]))
    print(f"contents: files={stats['files']} dirs={stats['dirs']} size={size}")
    print(f"action: {stats['action']}")
    return EXIT_OK


if __name__ == "__main__":
    raise SystemExit(main())
