#!/usr/bin/env python3
"""Video preload indexer for Unraid.

Scans source roots recursively for video files and stores
head/tail segments on SSD cache plus metadata in SQLite.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import shutil
import sqlite3
import sys
import tempfile
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Iterator

VIDEO_EXTENSIONS = {
    ".mkv",
    ".mp4",
    ".avi",
    ".mov",
    ".m4v",
    ".ts",
    ".m2ts",
    ".wmv",
    ".flv",
    ".webm",
    ".mpg",
    ".mpeg",
    ".iso",
}

@dataclass(frozen=True)
class Settings:
    source_roots: tuple[Path, ...]
    cache_root: Path
    db_path: Path
    head_bytes: int
    tail_bytes: int
    include_extensions: set[str]


@dataclass(frozen=True)
class VideoFile:
    abs_path: Path
    rel_path: str
    size: int
    mtime_ns: int


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Build preload cache segments for video files")
    parser.add_argument(
        "--source-root",
        action="append",
        default=[],
        help="Root path to scan recursively. Can be set multiple times.",
    )
    parser.add_argument(
        "--cache-root",
        default="/mnt/disks/Video-Preload-Cache/preload-cache",
        help="Directory where segments and state are stored.",
    )
    parser.add_argument(
        "--db-path",
        default="",
        help="SQLite DB path. Default: <cache-root>/state/index.db",
    )
    parser.add_argument(
        "--head-mb",
        type=int,
        default=50,
        help="Bytes from file start to cache in MiB.",
    )
    parser.add_argument(
        "--tail-mb",
        type=int,
        default=1,
        help="Bytes from file end to cache in MiB.",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Show actions without writing segments. Scan catalog is still updated in DB.",
    )
    parser.add_argument(
        "--no-prune",
        action="store_true",
        help="Do not delete stale entries/files for removed videos.",
    )
    parser.add_argument(
        "--verbose",
        action="store_true",
        help="Print per-file details.",
    )
    return parser.parse_args()


def _expand_root_to_disk_paths(root: Path) -> tuple[Path, ...]:
    parts = root.parts
    if len(parts) < 4:
        return (root,)

    if parts[1] != "mnt" or parts[2] not in ("user", "user0"):
        return (root,)

    rel_after_user = Path(*parts[3:])
    disk_candidates = sorted(Path("/mnt").glob("disk[0-9]*"))
    expanded: list[Path] = []
    for disk_root in disk_candidates:
        if not disk_root.is_dir():
            continue
        candidate = disk_root / rel_after_user
        if candidate.exists():
            expanded.append(candidate.resolve())

    if not expanded:
        return (root,)
    return tuple(expanded)


def resolve_source_roots(source_roots: tuple[Path, ...]) -> tuple[Path, ...]:
    resolved: list[Path] = []
    seen: set[Path] = set()

    for root in source_roots:
        for candidate in _expand_root_to_disk_paths(root):
            if candidate in seen:
                continue
            seen.add(candidate)
            resolved.append(candidate)

    return tuple(resolved)


def build_settings(args: argparse.Namespace) -> Settings:
    if args.source_root:
        configured_roots = tuple(Path(p).resolve() for p in args.source_root)
    else:
        configured_roots = (
            Path("/mnt/user0/Share1/Multimedia/Filme").resolve(),
            Path("/mnt/user0/Share1/Multimedia/Serien").resolve(),
        )

    roots = resolve_source_roots(configured_roots)

    cache_root = Path(args.cache_root).resolve()
    db_path = Path(args.db_path).resolve() if args.db_path else (cache_root / "state" / "index.db")

    if args.head_mb <= 0 or args.tail_mb <= 0:
        raise ValueError("--head-mb and --tail-mb must be > 0")

    include_extensions = {ext.lower() for ext in VIDEO_EXTENSIONS}

    return Settings(
        source_roots=roots,
        cache_root=cache_root,
        db_path=db_path,
        head_bytes=args.head_mb * 1024 * 1024,
        tail_bytes=args.tail_mb * 1024 * 1024,
        include_extensions=include_extensions,
    )


def ensure_dirs(settings: Settings) -> None:
    (settings.cache_root / "segments").mkdir(parents=True, exist_ok=True)
    settings.db_path.parent.mkdir(parents=True, exist_ok=True)


def connect_db(db_path: Path) -> sqlite3.Connection:
    conn = sqlite3.connect(db_path)
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA synchronous=NORMAL")
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS files (
            rel_path TEXT PRIMARY KEY,
            abs_path TEXT NOT NULL,
            source_root TEXT NOT NULL,
            size INTEGER NOT NULL,
            mtime_ns INTEGER NOT NULL,
            ext TEXT NOT NULL,
            hash_key TEXT NOT NULL,
            head_path TEXT NOT NULL,
            head_size INTEGER NOT NULL,
            tail_path TEXT NOT NULL,
            tail_size INTEGER NOT NULL,
            cached INTEGER NOT NULL DEFAULT 0,
            last_seen_ts INTEGER NOT NULL DEFAULT 0,
            last_indexed_ts INTEGER NOT NULL
        )
        """
    )
    conn.execute("CREATE INDEX IF NOT EXISTS idx_files_hash ON files(hash_key)")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_files_source_root ON files(source_root)")
    return conn


def iter_videos(settings: Settings) -> Iterator[VideoFile]:
    for root in settings.source_roots:
        if not root.exists():
            continue
        for dirpath, _dirnames, filenames in os.walk(root):
            for name in filenames:
                ext = Path(name).suffix.lower()
                if ext not in settings.include_extensions:
                    continue
                abs_path = Path(dirpath) / name
                try:
                    st = abs_path.stat()
                except FileNotFoundError:
                    continue
                rel_path = f"{root.name}/{abs_path.relative_to(root).as_posix()}"
                yield VideoFile(
                    abs_path=abs_path,
                    rel_path=rel_path,
                    size=st.st_size,
                    mtime_ns=st.st_mtime_ns,
                )


def file_hash_key(video: VideoFile) -> str:
    digest = hashlib.sha256(video.rel_path.encode("utf-8")).hexdigest()
    return digest


def segment_paths(settings: Settings, hash_key: str) -> tuple[Path, Path]:
    base_dir = settings.cache_root / "segments" / hash_key[:2] / hash_key
    return base_dir / "head.bin", base_dir / "tail.bin"


def atomic_write_bytes(target: Path, data: bytes) -> None:
    target.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=target.name + ".", dir=str(target.parent))
    tmp_path = Path(tmp)
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(data)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp_path, target)
    finally:
        if tmp_path.exists():
            tmp_path.unlink(missing_ok=True)


def read_head_tail(video: VideoFile, head_bytes: int, tail_bytes: int) -> tuple[bytes, bytes]:
    head_size = min(video.size, head_bytes)
    tail_size = min(video.size, tail_bytes)

    with video.abs_path.open("rb") as f:
        head = f.read(head_size)
        if tail_size == 0:
            return head, b""
        tail_offset = max(0, video.size - tail_size)
        f.seek(tail_offset)
        tail = f.read(tail_size)
    return head, tail


def existing_row(conn: sqlite3.Connection, rel_path: str) -> sqlite3.Row | None:
    conn.row_factory = sqlite3.Row
    cur = conn.execute("SELECT * FROM files WHERE rel_path = ?", (rel_path,))
    row = cur.fetchone()
    conn.row_factory = None
    return row


def upsert_row(
    conn: sqlite3.Connection,
    video: VideoFile,
    source_root: Path,
    hash_key: str,
    head_path: Path,
    tail_path: Path,
    head_size: int,
    tail_size: int,
    cached: bool,
) -> None:
    now_ts = int(time.time())
    indexed_ts = now_ts if cached else 0
    conn.execute(
        """
        INSERT INTO files (
            rel_path, abs_path, source_root, size, mtime_ns, ext,
            hash_key, head_path, head_size, tail_path, tail_size,
            cached, last_seen_ts, last_indexed_ts
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        ON CONFLICT(rel_path) DO UPDATE SET
            abs_path=excluded.abs_path,
            source_root=excluded.source_root,
            size=excluded.size,
            mtime_ns=excluded.mtime_ns,
            ext=excluded.ext,
            hash_key=excluded.hash_key,
            head_path=excluded.head_path,
            head_size=excluded.head_size,
            tail_path=excluded.tail_path,
            tail_size=excluded.tail_size,
            cached=excluded.cached,
            last_seen_ts=excluded.last_seen_ts,
            last_indexed_ts=excluded.last_indexed_ts
        """,
        (
            video.rel_path,
            str(video.abs_path),
            str(source_root),
            video.size,
            video.mtime_ns,
            video.abs_path.suffix.lower(),
            hash_key,
            str(head_path),
            head_size,
            str(tail_path),
            tail_size,
            int(cached),
            now_ts,
            indexed_ts,
        ),
    )


def same_state(row: sqlite3.Row, video: VideoFile, head_path: Path, tail_path: Path) -> bool:
    return (
        int(row["cached"]) == 1
        and int(row["size"]) == video.size
        and int(row["mtime_ns"]) == video.mtime_ns
        and row["head_path"] == str(head_path)
        and row["tail_path"] == str(tail_path)
        and head_path.exists()
        and tail_path.exists()
    )


def prune_removed(
    conn: sqlite3.Connection,
    seen_rel_paths: set[str],
    dry_run: bool,
    verbose: bool,
) -> tuple[int, int]:
    cur = conn.execute("SELECT rel_path, head_path, tail_path FROM files")
    rows = cur.fetchall()
    removed_rows = 0
    removed_files = 0

    for rel_path, head_path, tail_path in rows:
        if rel_path in seen_rel_paths:
            continue

        if verbose:
            print(f"PRUNE {rel_path}")

        for p in (Path(head_path), Path(tail_path)):
            if p.exists():
                removed_files += 1
                if not dry_run:
                    p.unlink(missing_ok=True)

        removed_rows += 1
        if not dry_run:
            conn.execute("DELETE FROM files WHERE rel_path = ?", (rel_path,))

    return removed_rows, removed_files


def estimate_cache_plan(
    *,
    scanned: int,
    settings: Settings,
    total_source_bytes: int,
) -> dict:
    reserve_percent = 25.0
    usage = shutil.disk_usage(settings.cache_root)
    reserve_bytes = int(usage.total * (reserve_percent / 100.0))
    usable_budget_bytes = max(0, usage.free - reserve_bytes)

    if scanned <= 0:
        return {
            "files_found": 0,
            "total_source_gib": round(total_source_bytes / (1024**3), 3),
            "disk_total_gib": round(usage.total / (1024**3), 3),
            "disk_free_gib": round(usage.free / (1024**3), 3),
            "reserve_percent": reserve_percent,
            "usable_budget_gib": round(usable_budget_bytes / (1024**3), 3),
            "message": "Keine Videodateien gefunden.",
        }

    recommended_total_per_file_bytes = usable_budget_bytes // scanned
    recommended_head_bytes = max(0, recommended_total_per_file_bytes - settings.tail_bytes)

    current_per_file_bytes = settings.head_bytes + settings.tail_bytes
    current_required = scanned * current_per_file_bytes
    remaining_for_growth = max(0, usable_budget_bytes - current_required)
    growth_capacity_at_current = (
        remaining_for_growth // current_per_file_bytes if current_per_file_bytes > 0 else 0
    )

    return {
        "files_found": scanned,
        "total_source_gib": round(total_source_bytes / (1024**3), 3),
        "disk_total_gib": round(usage.total / (1024**3), 3),
        "disk_free_gib": round(usage.free / (1024**3), 3),
        "reserve_percent": reserve_percent,
        "reserve_gib": round(reserve_bytes / (1024**3), 3),
        "usable_budget_gib": round(usable_budget_bytes / (1024**3), 3),
        "configured_head_mb": int(settings.head_bytes // (1024 * 1024)),
        "configured_tail_mb": int(settings.tail_bytes // (1024 * 1024)),
        "configured_total_per_file_mib": round(current_per_file_bytes / (1024 * 1024), 2),
        "configured_required_gib": round(current_required / (1024**3), 3),
        "configured_fits_budget": current_required <= usable_budget_bytes,
        "recommended_total_cache_per_file_mib": round(
            recommended_total_per_file_bytes / (1024 * 1024), 2
        ),
        "recommended_head_mib_for_current_tail": round(recommended_head_bytes / (1024 * 1024), 2),
        "growth_capacity_files_at_current_config": int(growth_capacity_at_current),
    }


def cleanup_empty_segment_dirs(cache_root: Path, dry_run: bool) -> int:
    root = cache_root / "segments"
    if not root.exists():
        return 0

    removed_dirs = 0
    for current, dirs, files in os.walk(root, topdown=False):
        if files:
            continue
        if dirs:
            continue
        path = Path(current)
        if path == root:
            continue
        removed_dirs += 1
        if not dry_run:
            path.rmdir()
    return removed_dirs


def resolve_source_root(settings: Settings, abs_path: Path) -> Path:
    for root in settings.source_roots:
        try:
            abs_path.relative_to(root)
            return root
        except ValueError:
            continue
    raise RuntimeError(f"No source root for path {abs_path}")


def run(settings: Settings, dry_run: bool, no_prune: bool, verbose: bool) -> int:
    ensure_dirs(settings)
    conn = connect_db(settings.db_path)

    scanned = 0
    total_source_bytes = 0
    updated = 0
    skipped = 0
    errors = 0
    seen_rel_paths: set[str] = set()

    try:
        for video in iter_videos(settings):
            scanned += 1
            seen_rel_paths.add(video.rel_path)
            total_source_bytes += video.size
            source_root = resolve_source_root(settings, video.abs_path)
            hash_key = file_hash_key(video)
            head_path, tail_path = segment_paths(settings, hash_key)

            row = existing_row(conn, video.rel_path)
            if row is not None and same_state(row, video, head_path, tail_path):
                skipped += 1
                if verbose:
                    print(f"SKIP {video.rel_path}")
                continue

            if dry_run:
                head_size = min(video.size, settings.head_bytes)
                tail_size = min(video.size, settings.tail_bytes)
                upsert_row(
                    conn,
                    video,
                    source_root,
                    hash_key,
                    head_path,
                    tail_path,
                    head_size,
                    tail_size,
                    cached=False,
                )
                updated += 1
                if verbose:
                    print(f"PLAN {video.rel_path} head={head_size} tail={tail_size}")
                continue

            try:
                head, tail = read_head_tail(video, settings.head_bytes, settings.tail_bytes)
            except OSError as exc:
                errors += 1
                print(f"ERROR reading {video.abs_path}: {exc}", file=sys.stderr)
                continue

            atomic_write_bytes(head_path, head)
            atomic_write_bytes(tail_path, tail)
            upsert_row(
                conn,
                video,
                source_root,
                hash_key,
                head_path,
                tail_path,
                len(head),
                len(tail),
                cached=True,
            )

            updated += 1
            if verbose:
                print(f"WRITE {video.rel_path} head={len(head)} tail={len(tail)}")

        pruned_rows = 0
        pruned_files = 0
        if not no_prune:
            pruned_rows, pruned_files = prune_removed(conn, seen_rel_paths, dry_run, verbose)

        removed_dirs = cleanup_empty_segment_dirs(settings.cache_root, dry_run)

        recommendations = estimate_cache_plan(
            scanned=scanned,
            settings=settings,
            total_source_bytes=total_source_bytes,
        )

        conn.commit()

        summary = {
            "source_roots": [str(p) for p in settings.source_roots],
            "cache_root": str(settings.cache_root),
            "db_path": str(settings.db_path),
            "scanned": scanned,
            "updated": updated,
            "skipped": skipped,
            "errors": errors,
            "pruned_rows": pruned_rows,
            "pruned_segment_files": pruned_files,
            "single_table_mode": True,
            "removed_empty_dirs": removed_dirs,
            "dry_run": dry_run,
            "recommendations": recommendations,
        }
        print(json.dumps(summary, indent=2))

        return 1 if errors else 0
    finally:
        conn.close()


def main() -> int:
    args = parse_args()
    try:
        settings = build_settings(args)
    except Exception as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 2

    return run(
        settings,
        dry_run=args.dry_run,
        no_prune=args.no_prune,
        verbose=args.verbose,
    )


if __name__ == "__main__":
    raise SystemExit(main())
