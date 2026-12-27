"""Per-path generations. Only truncation and bounded reads share the file lock."""

from __future__ import annotations

import csv
from collections import deque
from threading import Lock
from pathlib import Path

from .planning import ApiError


class Entry:
    def __init__(self):
        self.truncation_lock = Lock()
        self.metadata_lock = Lock()
        self.generation = 0
        self.deleted = False
        self.committed_bytes = 0
        self.committed_rows = 0
        self.columns = []
        self.header = []
        self.tail = deque(maxlen=200)

    def reset(self, deleted=False):
        with self.metadata_lock:
            self.generation += 1
            self.deleted = deleted
            self.committed_bytes = self.committed_rows = 0
            self.columns = []
            self.header = []
            self.tail.clear()

    def opened(self, handle, columns=None):
        handle.flush()
        if columns is not None:
            with open(handle.name, "rb") as f:
                header = read_header(f)[0]
        size = handle.tell()
        with self.metadata_lock:
            if columns is not None:
                self.header = header
                self.columns = columns
            self.committed_bytes = size

    def append(self, handle, row=None):
        handle.flush()
        size = handle.tell()
        with self.metadata_lock:
            if row is not None:
                self.tail.append(
                    [str(x) if x is not None else "" for x in row]
                    if size - self.committed_bytes <= 65536
                    else {"truncated": True}
                )
            self.committed_bytes = size
            self.committed_rows += 1

    def snapshot(self, tail=None):
        with self.metadata_lock:
            result = {
                "generation": self.generation,
                "etag": f'"g{self.generation}"',
                "committed_rows": self.committed_rows,
                "committed_bytes": self.committed_bytes,
            }
            if tail is not None:
                if not self.columns:
                    raise ApiError("NOT_MEASUREMENT_DAT", "Expected a DAT with [Data] columns")
                result.update(
                    header_lines=self.header,
                    columns=self.columns,
                    tail=list(self.tail)[-tail:] if tail else [],
                )
            return result


class RunFileJournal:
    def __init__(self):
        self.entries = {}
        self.active = None
        self.current_paths = set()

    def entry(self, path: Path):
        self.current_paths.add(path)
        if path not in self.entries:
            self.entries[path] = Entry()
        return self.entries[path]

    def close(self):
        self.active = None
        for path in self.current_paths:
            entry = self.entries[path]
            with entry.truncation_lock, entry.metadata_lock:
                entry.tail.clear()
                entry.header = []
                entry.columns = []
        self.current_paths.clear()


def read_header(f):
    header = []
    while f.tell() < 1048576:
        line = f.readline(65537)
        if not line or len(line) > 65536:
            break
        text = line.decode("utf-8-sig").rstrip("\r\n")
        if text == "[Data]" and header and header[0] == "[Header]":
            raw = f.readline(65537)
            if len(raw) > 65536 or not raw.endswith(b"\n"):
                break
            return header, next(csv.reader([raw.decode("utf8")], strict=True))
        header.append(text)
    raise ApiError("NOT_MEASUREMENT_DAT", "Expected a DAT header and columns")


def historical_summary(f, tail):
    header, columns = read_header(f)
    rows = deque(maxlen=tail)
    count = 0

    # Count complete CSV records, including quoted values spanning several lines.
    def lines():
        nonlocal size
        while raw := f.readline(65537):
            if not raw.endswith(b"\n"):
                if len(raw) > 65536:
                    raise ApiError("ROW_TOO_LONG", "DAT record exceeds 64 KiB")
                return
            size += len(raw)
            if size > 65536:
                raise ApiError("ROW_TOO_LONG", "DAT record exceeds 64 KiB")
            yield raw.decode("utf8")

    size = 0
    for row in csv.reader(lines(), strict=True):
        rows.append(row)
        count += 1
        size = 0
    return dict(header_lines=header, columns=columns, committed_rows=count, tail=list(rows))
