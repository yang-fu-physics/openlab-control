"""Serve only managed run DATs and rawdata, with an immutable byte boundary per response."""

from __future__ import annotations

import logging
import os
import re
from contextlib import nullcontext
from pathlib import Path

from .policy import checked, relative, run_dat
from .planning import ApiError
from .files import open_read
from .journal import historical_summary


def byte_range(value, size, active):
    start, end = 0, size
    if value is not None:
        match = re.fullmatch(r"bytes=(\d*)-(\d*)", value)
        if not match or not any(match.groups()):
            raise ApiError("INVALID_RANGE", "Expected one byte range", 416)
        first, last = match.groups()
        if first:
            start = int(first)
            if last:
                end = min(end, int(last) + 1)
        else:
            start = max(0, size - int(last))
        if start >= end:
            raise ApiError("INVALID_RANGE", "Range outside committed data", 416)
    if active:
        end = min(end, start + 1048576)
    return start, end


def allowed(path):
    return run_dat(path) or (
        len(path.parts) == 2
        and path.parts[0].casefold() == "rawdata"
        and path.suffix.lower() == ".rawdata"
    )


class Runs:
    def __init__(self, config, journal):
        self.root = config.resolve_project_path(config.logging.directory)
        self.journal = journal

    def directory(self, key):
        if not re.fullmatch(r"\d{8}_\d{6}_.+", key) or len(relative(key).parts) != 1:
            raise ApiError("RUN_NOT_FOUND", "Invalid run ID", 404)
        path = checked(self.root, self.root / key)
        if not path.is_dir() or not (path / "sequence.seq").is_file():
            raise ApiError("RUN_NOT_FOUND", key, 404)
        return path

    def listing(self, limit, cursor, *, exclude=(), skip_errors=False):
        if not self.root.exists():
            return {"runs": [], "next_cursor": None}
        keys = []
        for p in self.root.iterdir():
            if (
                not re.fullmatch(r"\d{8}_\d{6}_.+", p.name)
                or (cursor and p.name >= cursor)
                or p.name in exclude
            ):
                continue
            try:
                valid = p.is_dir() and (p / "sequence.seq").is_file()
            except OSError as exc:
                if not skip_errors:
                    raise
                logging.warning("Cannot inspect run %s: %s", p.name, exc)
                continue
            if valid:
                keys.append(p.name)
        keys.sort(reverse=True)
        runs = []
        for key in keys[:limit]:
            if not skip_errors:
                runs.append(self.info(key))
                continue
            try:
                runs.append(self.info(key))
            except (OSError, ValueError, ApiError) as exc:
                logging.warning("Cannot list run %s: %s", key, exc)
        return {
            "runs": runs,
            "next_cursor": keys[limit - 1] if len(keys) > limit else None,
        }

    def info(self, key):
        directory = self.directory(key)
        files = []
        for parent, dirs, names in os.walk(directory):
            dirs[:] = [
                d
                for d in dirs
                if (Path(parent) != directory or d.casefold() not in ("configuration", "module_settings"))
                and checked(directory, Path(parent) / d)
            ]
            for name in sorted(names):
                path = Path(parent) / name
                rel = path.relative_to(directory)
                if not allowed(rel):
                    continue
                try:
                    meta = self.read(key, rel.as_posix(), {}, metadata=True)
                except FileNotFoundError:
                    continue  # A raw sidecar was removed while enumerating.
                files.append({"path": rel.as_posix(), **meta})
        return {"run_id": key, "local_directory": str(directory), "files": files}

    def read(self, key, name, headers, *, metadata=False, tail=None, send=None):
        directory = self.directory(key)
        rel = relative(name)
        if not allowed(rel) or (tail is not None and rel.suffix.lower() != ".dat"):
            raise ApiError("FILE_FORBIDDEN", "File is outside the download policy", 403)
        path = directory / rel
        entry = self.journal.entries.get(path)
        active = directory == self.journal.active
        if active and not entry:
            raise FileNotFoundError(name)
        with entry.truncation_lock if active else nullcontext():
            if entry and entry.deleted:
                raise FileNotFoundError(name)
            etag = f'"g{entry.generation if entry else 1}"'
            for field in ("If-Range", "If-Match"):
                if field in headers and headers[field] != etag:
                    raise ApiError("STALE_GENERATION", "File has been replaced", 412)
            if active and directory == self.journal.active and tail is not None:
                return entry.snapshot(tail)
            with open_read(self.root, path) as f:
                meta = (
                    entry.snapshot()
                    if entry
                    else {
                        "generation": 1,
                        "etag": etag,
                        "committed_bytes": os.fstat(f.fileno()).st_size,
                        "committed_rows": None,
                    }
                )
                if metadata:
                    return meta
                if tail is not None:
                    return {**meta, **historical_summary(f, tail)}
                size = meta["committed_bytes"]
                start, end = byte_range(headers.get("Range"), size, active)
                f.seek(start)
                response = {
                    "ETag": meta["etag"],
                    "Accept-Ranges": "bytes",
                    "X-File-Generation": str(meta["generation"]),
                    "X-Committed-Bytes": str(size),
                    "Content-Length": str(end - start),
                    "Content-Type": "application/octet-stream",
                }
                if "Range" in headers or end < size:
                    response["Content-Range"] = f"bytes {start}-{end-1}/{size}"
                if end < size:
                    response["X-Next-Offset"] = str(end)
                if not active:
                    send(response, f)
                    return
                data = f.read(end - start)
                if len(data) != end - start:
                    raise ApiError("FILE_CHANGED", "Incomplete committed slice", 409)
        send(response, data)
