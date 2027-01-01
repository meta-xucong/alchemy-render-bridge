"""Resume only unstarted shared-pool inputs, never an executor invocation."""
from __future__ import annotations

import hashlib
import os
import re
import time

from render_bridge.domain import MAX_INPUT_BYTES
from .maintenance import _owned_file


def _matches(path, meta):
    return (path.is_file() and path.stat().st_size == meta["size"]
            and hashlib.sha256(path.read_bytes()).hexdigest() == meta["etag"][1:-1])


def download_input(client, journal, record, index, input_id, path):
    """The file length is a checkpoint, not proof of identity or completeness."""
    key = str(index)
    meta = record["downloads"].get(key)
    if meta and meta["input_id"] != input_id:
        raise ValueError("Input binding changed")
    path = _owned_file(journal.root, path)
    part = _owned_file(journal.root, path.with_suffix(".part"))
    args = record["task_id"], input_id, record["claim_id"]
    if path.exists():
        if meta and _matches(path, meta):
            client.input_progress(*args, meta["size"])
            return
        if meta:
            raise ValueError("Attempt input changed")
        # An older agent may have finished this file without journaling it.
        # Do not overwrite it. Compare the downloaded original before reuse.

    offset = part.stat().st_size if meta and part.is_file() else 0
    if meta and offset >= meta["size"]:
        if _matches(part, meta):
            return _finish(client, args, path, part, meta)
        offset = 0
    with client.stream_input(*args, offset, meta["etag"] if offset else None) as response:
        response.raise_for_status()
        etag = response.headers.get("etag", "")
        if not re.fullmatch(r'"[0-9a-f]{64}"', etag):
            raise ValueError("Missing input validator")
        if response.status_code == 206 and offset:
            size = meta["size"]
            if (etag != meta["etag"]
                    or response.headers.get("content-range") != f"bytes {offset}-{size-1}/{size}"):
                raise ValueError("Wrong input range")
            # A short transfer can break before its first periodic report.
            # Report the validated resume point. The server ignores repeats.
            client.input_progress(*args, offset)
        elif response.status_code == 200:
            offset = 0
            size = int(response.headers.get("content-length", "0"))
            if not 0 < size <= MAX_INPUT_BYTES or (meta and meta["etag"] != etag):
                raise ValueError("Invalid input size or identity")
            meta = dict(input_id=input_id, etag=etag, size=size)
            record["downloads"][key] = meta
            journal.save(record)
        else:
            raise ValueError("Unexpected input response")
        last = time.monotonic()
        with part.open("ab" if offset else "wb") as out:
            for chunk in response.iter_bytes():
                if out.tell() + len(chunk) > size:
                    raise ValueError("Oversized input")
                out.write(chunk)
                if time.monotonic() - last >= 10 and out.tell() < size:
                    out.flush()
                    os.fsync(out.fileno())
                    client.input_progress(*args, out.tell())
                    last = time.monotonic()
            out.flush()
            os.fsync(out.fileno())
    if part.stat().st_size != size:
        raise ValueError("Truncated input")
    if not _matches(part, meta):
        part.unlink()
        raise ValueError("Corrupt input")
    _finish(client, args, path, part, meta)


def _finish(client, args, path, part, meta):
    if path.exists():
        if not _matches(path, meta):
            raise ValueError("Attempt input changed")
        part.unlink()
    else:
        part.rename(path)
    client.input_progress(*args, meta["size"])
