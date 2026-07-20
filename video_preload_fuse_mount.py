#!/usr/bin/env python3
"""Read-only FUSE overlay for video preload head/tail cache."""

from __future__ import annotations

import argparse
import errno
import logging
import logging.handlers
import os
import sqlite3
import stat
import subprocess
import threading
from pathlib import Path, PurePosixPath
from typing import Any

from fuse import FUSE, FuseOSError, Operations  # type: ignore

class PreloadFuse(Operations):
    def __init__(self, source_roots: tuple[Path, ...], db_path: Path):
        self.source_roots = source_roots
        self.root_map = self._build_root_map(source_roots)
        self.db = sqlite3.connect(db_path, check_same_thread=False)
        self.db.row_factory = sqlite3.Row
        self.db_lock = threading.Lock()
        self.handles: dict[int, dict[str, Any]] = {}
        self.handle_lock = threading.Lock()
        self.next_handle = 1
        self.row_cache: dict[str, sqlite3.Row | None] = {}
        self.spinup_started_handles: set[int] = set()
        self.spinup_lock = threading.Lock()
        self.log = logging.getLogger("preload_fuse")

    @staticmethod
    def _build_root_map(source_roots: tuple[Path, ...]) -> dict[str, Path]:
        root_map: dict[str, Path] = {}
        for root in source_roots:
            key = root.name
            if key in root_map:
                raise ValueError(
                    f"Duplicate source root name '{key}'. Use roots with unique basename."
                )
            root_map[key] = root
        return root_map

    @staticmethod
    def _split_virtual_path(path: str) -> list[str]:
        parts = list(PurePosixPath(path).parts)
        if parts and parts[0] == "/":
            parts = parts[1:]
        if any(part in ("", ".", "..") for part in parts):
            raise FuseOSError(errno.ENOENT)
        return parts

    def _resolve_real_path(self, path: str) -> Path:
        if path == "/":
            raise FuseOSError(errno.EISDIR)

        parts = self._split_virtual_path(path)
        if not parts:
            raise FuseOSError(errno.EISDIR)

        root_name = parts[0]
        base = self.root_map.get(root_name)
        if base is None:
            raise FuseOSError(errno.ENOENT)

        return base.joinpath(*parts[1:])

    def _to_rel_path(self, path: str) -> str | None:
        if path == "/":
            return None
        parts = self._split_virtual_path(path)
        if len(parts) < 2:
            return None
        return f"{parts[0]}/{'/'.join(parts[1:])}"

    def _get_cached_row(self, rel_path: str | None) -> sqlite3.Row | None:
        if rel_path is None:
            return None
        if rel_path in self.row_cache:
            return self.row_cache[rel_path]

        with self.db_lock:
            row = self.db.execute(
                """
                SELECT size, cached, abs_path, head_path, head_size, tail_path, tail_size
                FROM files
                WHERE rel_path = ?
                """,
                (rel_path,),
            ).fetchone()

        self.row_cache[rel_path] = row
        return row

    @staticmethod
    def _disk_name_from_path(path: Path) -> str | None:
        parts = path.parts
        if len(parts) >= 3 and parts[0] == "/" and parts[1] == "mnt" and parts[2].startswith("disk"):
            return parts[2]
        return None

    def _spinup_probe(self, path: Path, offsets: tuple[int, ...]) -> None:
        disk_name = self._disk_name_from_path(path)
        if not disk_name:
            self.log.warning("spinup failed path=%s error=no-disk-name-from-path", path)
            return

        cmd = ["emcmd", f"cmdSpinup={disk_name}"]
        try:
            result = subprocess.run(
                cmd,
                capture_output=True,
                text=True,
                timeout=30,
                check=False,
            )
        except (OSError, subprocess.SubprocessError) as exc:
            self.log.warning("spinup failed path=%s disk=%s error=%s", path, disk_name, exc)
            return

        if result.returncode != 0:
            self.log.warning(
                "spinup failed path=%s disk=%s rc=%s stderr=%s",
                path,
                disk_name,
                result.returncode,
                result.stderr.strip(),
            )
            return

    def _start_spinup_probe(self, handle: int, path: str) -> None:
        with self.spinup_lock:
            if handle in self.spinup_started_handles:
                return
            self.spinup_started_handles.add(handle)

        rel_path = self._to_rel_path(path)
        row = self._get_cached_row(rel_path)
        real_path = self._resolve_real_path(path)
        if row is not None and row["abs_path"]:
            real_path = Path(row["abs_path"])

        probe_offsets: list[int] = [0]
        if row is not None:
            size = int(row["size"])
            if size > 0:
                middle = size // 2
                probe_offsets = [max(0, min(size - 1, middle))]

        # Keep order, remove duplicates.
        deduped_offsets = tuple(dict.fromkeys(probe_offsets))
        disk_name = self._disk_name_from_path(real_path)

        self.log.info("spinup trigger disk=%s path=%s handle=%s", disk_name or "unknown", path, handle)

        worker = threading.Thread(
            target=self._spinup_probe,
            args=(real_path, deduped_offsets),
            daemon=True,
        )
        worker.start()

    def _allocate_handle(self, path: str) -> int:
        with self.handle_lock:
            handle = self.next_handle
            self.next_handle += 1
            self.handles[handle] = {
                "path": path,
                "source_fd": None,
                "logged_head": False,
                "logged_main": False,
                "logged_tail": False,
            }
        return handle

    def _log_read_part_once(self, handle: int, path: str, part: str) -> None:
        key = f"logged_{part}"
        with self.handle_lock:
            state = self.handles.get(handle)
            if state is None:
                return
            if bool(state.get(key)):
                return
            state[key] = True

    def _get_handle_state(self, handle: int) -> dict[str, Any]:
        with self.handle_lock:
            state = self.handles.get(handle)
        if state is None:
            raise FuseOSError(errno.EBADF)
        return state

    def _ensure_source_fd(self, handle: int, real_override: Path | None = None) -> int:
        with self.handle_lock:
            state = self.handles.get(handle)
            if state is None:
                raise FuseOSError(errno.EBADF)
            source_fd = state["source_fd"]
            if source_fd is not None:
                return int(source_fd)
            path = str(state["path"])

        real = real_override if real_override is not None else self._resolve_real_path(path)
        try:
            opened_fd = os.open(real, os.O_RDONLY)
        except OSError as exc:
            raise FuseOSError(exc.errno) from exc

        with self.handle_lock:
            current = self.handles.get(handle)
            if current is None:
                os.close(opened_fd)
                raise FuseOSError(errno.EBADF)
            existing_fd = current["source_fd"]
            if existing_fd is not None:
                os.close(opened_fd)
                return int(existing_fd)
            current["source_fd"] = opened_fd

        return opened_fd

    @staticmethod
    def _read_file_chunk(path: Path, offset: int, size: int) -> bytes:
        with path.open("rb") as f:
            f.seek(offset)
            return f.read(size)

    # Filesystem methods
    def access(self, path: str, mode: int) -> int:
        if mode & os.W_OK:
            raise FuseOSError(errno.EROFS)

        if path == "/":
            return 0

        real = self._resolve_real_path(path)
        if not real.exists():
            raise FuseOSError(errno.ENOENT)
        return 0

    def getattr(self, path: str, fh: int | None = None) -> dict[str, Any]:
        if path == "/":
            now = int(os.path.getmtime("/"))
            return {
                "st_mode": stat.S_IFDIR | 0o755,
                "st_nlink": 2,
                "st_size": 0,
                "st_ctime": now,
                "st_mtime": now,
                "st_atime": now,
                "st_uid": os.getuid(),
                "st_gid": os.getgid(),
            }

        real = self._resolve_real_path(path)
        try:
            st = os.lstat(real)
        except FileNotFoundError as exc:
            raise FuseOSError(errno.ENOENT) from exc

        return {
            key: getattr(st, key)
            for key in (
                "st_atime",
                "st_ctime",
                "st_gid",
                "st_mode",
                "st_mtime",
                "st_nlink",
                "st_size",
                "st_uid",
            )
        }

    def readlink(self, path: str) -> str:
        real = self._resolve_real_path(path)
        target = os.readlink(real)
        if os.path.isabs(target):
            return target
        return os.path.normpath(os.path.join(os.path.dirname(path), target))

    def readdir(self, path: str, fh: int) -> list[str]:
        if path == "/":
            return [".", "..", *sorted(self.root_map.keys())]

        real = self._resolve_real_path(path)
        if not real.is_dir():
            raise FuseOSError(errno.ENOTDIR)

        entries = [".", ".."]
        entries.extend(os.listdir(real))
        return entries

    def statfs(self, path: str) -> dict[str, int]:
        # Mirror source fs stats to keep player checks sane.
        target = self.source_roots[0] if self.source_roots else Path("/")
        stv = os.statvfs(target)
        return {
            "f_bavail": stv.f_bavail,
            "f_bfree": stv.f_bfree,
            "f_blocks": stv.f_blocks,
            "f_bsize": stv.f_bsize,
            "f_favail": stv.f_favail,
            "f_ffree": stv.f_ffree,
            "f_files": stv.f_files,
            "f_flag": stv.f_flag,
            "f_frsize": stv.f_frsize,
            "f_namemax": stv.f_namemax,
        }

    # File methods
    def open(self, path: str, flags: int) -> int:
        if flags & (os.O_WRONLY | os.O_RDWR):
            raise FuseOSError(errno.EROFS)

        handle = self._allocate_handle(path)
        return handle

    def release(self, path: str, fh: int) -> int:
        with self.handle_lock:
            state = self.handles.pop(fh, None)
        with self.spinup_lock:
            self.spinup_started_handles.discard(fh)

        if state is not None:
            source_fd = state.get("source_fd")
            if isinstance(source_fd, int):
                os.close(source_fd)
        return 0

    def read(self, path: str, size: int, offset: int, fh: int) -> bytes:
        state = self._get_handle_state(fh)
        virtual_path = str(state.get("path", path))
        rel_path = self._to_rel_path(virtual_path)
        row = self._get_cached_row(rel_path)

        if row is None or int(row["cached"]) != 1:
            source_fd = self._ensure_source_fd(fh)
            self._log_read_part_once(fh, virtual_path, "main")
            return os.pread(source_fd, size, offset)

        file_size = int(row["size"])
        if offset >= file_size:
            return b""

        request_end = min(file_size, offset + size)
        if request_end <= offset:
            return b""

        head_path = Path(row["head_path"])
        tail_path = Path(row["tail_path"])
        head_size = int(row["head_size"])
        tail_size = int(row["tail_size"])
        tail_start = max(0, file_size - tail_size)
        source_path = Path(row["abs_path"]) if row["abs_path"] else self._resolve_real_path(virtual_path)

        parts: list[bytes] = []
        pos = offset
        source_fd: int | None = None

        while pos < request_end:
            if pos < head_size:
                if not head_path.exists() or head_size <= 0:
                    # Missing head cache: fall back to source for this range.
                    middle_end = min(request_end, head_size)
                    if middle_end <= pos:
                        middle_end = request_end
                    if source_fd is None:
                        source_fd = self._ensure_source_fd(fh, source_path)
                    chunk = os.pread(source_fd, middle_end - pos, pos)
                    parts.append(chunk)
                    self._log_read_part_once(fh, virtual_path, "main")
                    pos = middle_end
                    continue
                end = min(request_end, head_size)
                chunk = self._read_file_chunk(head_path, pos, end - pos)
                parts.append(chunk)
                self._log_read_part_once(fh, virtual_path, "head")
                # Spin up source disk after first cached segment has been served.
                self._start_spinup_probe(fh, virtual_path)
                pos = end
                continue

            if pos >= tail_start:
                if not tail_path.exists() or tail_size <= 0:
                    if source_fd is None:
                        source_fd = self._ensure_source_fd(fh, source_path)
                    chunk = os.pread(source_fd, request_end - pos, pos)
                    parts.append(chunk)
                    self._log_read_part_once(fh, virtual_path, "main")
                    pos = request_end
                    continue
                end = request_end
                tail_offset = pos - tail_start
                chunk = self._read_file_chunk(tail_path, tail_offset, end - pos)
                parts.append(chunk)
                self._log_read_part_once(fh, virtual_path, "tail")
                # Spin up source disk after first cached segment has been served.
                self._start_spinup_probe(fh, virtual_path)
                pos = end
                continue

            middle_end = min(request_end, tail_start if pos < tail_start else request_end)
            if middle_end <= pos:
                middle_end = request_end
            if source_fd is None:
                source_fd = self._ensure_source_fd(fh, source_path)
            chunk = os.pread(source_fd, middle_end - pos, pos)
            parts.append(chunk)
            self._log_read_part_once(fh, virtual_path, "main")
            pos = middle_end

        return b"".join(parts)

    # Disable writes
    def create(self, path: str, mode: int, fi: Any | None = None) -> int:
        raise FuseOSError(errno.EROFS)

    def mkdir(self, path: str, mode: int) -> int:
        raise FuseOSError(errno.EROFS)

    def write(self, path: str, data: bytes, offset: int, fh: int) -> int:
        raise FuseOSError(errno.EROFS)

    def unlink(self, path: str) -> int:
        raise FuseOSError(errno.EROFS)

    def rename(self, old: str, new: str) -> int:
        raise FuseOSError(errno.EROFS)

    def rmdir(self, path: str) -> int:
        raise FuseOSError(errno.EROFS)

    def truncate(self, path: str, length: int, fh: int | None = None) -> int:
        raise FuseOSError(errno.EROFS)

    def chmod(self, path: str, mode: int) -> int:
        raise FuseOSError(errno.EROFS)

    def chown(self, path: str, uid: int, gid: int) -> int:
        raise FuseOSError(errno.EROFS)

    def utimens(self, path: str, times: tuple[int, int] | None = None) -> int:
        raise FuseOSError(errno.EROFS)


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Mount preload cache overlay via FUSE")
    parser.add_argument(
        "--source-root",
        action="append",
        default=[],
        help="Source root path. Can be passed multiple times.",
    )
    parser.add_argument(
        "--cache-root",
        default="/mnt/disks/Video-Preload-Cache/preload-cache",
        help="Cache root path used to derive default DB location.",
    )
    parser.add_argument(
        "--db-path",
        default="",
        help="SQLite DB path. Default: <cache-root>/state/index.db",
    )
    parser.add_argument(
        "--mount-point",
        required=True,
        help="Mountpoint directory for FUSE view.",
    )
    parser.add_argument(
        "--log-level",
        default="INFO",
        choices=["DEBUG", "INFO", "WARNING", "ERROR"],
        help="Syslog level.",
    )
    return parser.parse_args()


def configure_logging(log_level: str) -> None:
    level = getattr(logging, log_level.upper(), logging.INFO)
    logger = logging.getLogger()
    logger.setLevel(level)
    logger.handlers.clear()

    syslog_path = "/dev/log"
    if not Path(syslog_path).exists():
        syslog_path = "/var/run/syslog"

    handler = logging.handlers.SysLogHandler(address=syslog_path)
    handler.setFormatter(logging.Formatter("unraid-video-preload-fuse: %(levelname)s %(message)s"))
    logger.addHandler(handler)




def main() -> int:
    args = parse_args()
    configure_logging(args.log_level)

    source_roots = (
        tuple(Path(p).resolve() for p in args.source_root)
        if args.source_root
        else (
            Path("/mnt/user/Share1/Multimedia/Filme").resolve(),
            Path("/mnt/user/Share1/Multimedia/Serien").resolve(),
        )
    )

    mount_point = Path(args.mount_point).resolve()
    if not mount_point.exists() or not mount_point.is_dir():
        print(f"ERROR: mount point is missing or not a directory: {mount_point}")
        return 2

    db_path = Path(args.db_path).resolve() if args.db_path else Path(args.cache_root).resolve() / "state" / "index.db"
    if not db_path.exists():
        print(f"ERROR: DB not found: {db_path}")
        return 2

    try:
        fs = PreloadFuse(source_roots, db_path)
    except Exception as exc:
        print(f"ERROR: {exc}")
        return 2

    options = {
        "ro": True,
        "fsname": "unraid-video-preload",
        "default_permissions": True,
        "allow_other": True,
    }

    FUSE(
        fs,
        str(mount_point),
        nothreads=False,
        **options,
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
