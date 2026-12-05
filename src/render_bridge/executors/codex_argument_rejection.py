"""Recognize a native image call rejected by Code Mode before dispatch."""
from __future__ import annotations

import hashlib
import json
import re
from datetime import date, timedelta
from pathlib import Path

from render_bridge.image_options import CODEX_IMAGEGEN_FIELDS

REASON = "codex_image_tool_arguments_rejected"
_NATIVE_SIGNATURES = (set(CODEX_IMAGEGEN_FIELDS), {*CODEX_IMAGEGEN_FIELDS, "transparent_background"})
_MAX_ROLLOUT_BYTES = 1024 * 1024
_DIRECT_CALL = re.compile(
    r"\s*(?:const|let)\s+(?P<result>[a-zA-Z_]\w*)\s*=\s*await\s+tools\.image_gen__imagegen\s*"
    r"\(\s*\{(?P<arguments>.*?)\}\s*\)\s*;?\s*generatedImage\(\s*(?P=result)\s*\)\s*;?\s*",
    re.DOTALL | re.ASCII,
)
_STRING = r"""(?:"(?:[^"\\\r\n]|\\.)*"|\'(?:[^'\\\r\n]|\\.)*\')"""
_ARGUMENT = re.compile(
    rf"\s*(?P<key>[a-zA-Z_]\w*|\"[a-zA-Z_]\w*\")\s*:\s*(?:{_STRING}|true|false|null|\d+"
    rf"|\[\s*(?:{_STRING}(?:\s*,\s*{_STRING})*)?\s*\])\s*(?:,|\Z)",
    re.ASCII,
)
_REJECTION = re.compile(
    r"Script error:\nunknown field `(?P<field>[a-zA-Z_]\w*)`, expected one of "
    r"(?P<signature>`\w+`(?:, `\w+`)*) at line [1-9]\d* column [1-9]\d*",
    re.ASCII,
)


def _rejected_image_call(call: dict, response: dict) -> bool:
    call_id = call.get("call_id")
    if call.get("name") != "exec" or not isinstance(call_id, str) or not call_id or response.get("call_id") != call_id:
        return False
    script = call.get("input")
    match = _DIRECT_CALL.fullmatch(script) if isinstance(script, str) else None
    if match is None:
        return False
    # A single direct call with literal arguments precludes earlier calls or
    # user code that can manufacture the same error after an image dispatch.
    arguments = match["arguments"]
    keys = set()
    end = 0
    for argument in _ARGUMENT.finditer(arguments):
        key = argument["key"].strip('"')
        if argument.start() != end or key in keys:
            return False
        keys.add(key)
        end = argument.end()
    if arguments[end:].strip() or "prompt" not in keys:
        return False
    result = response.get("output")
    if (not isinstance(result, list) or len(result) != 2
            or any(not isinstance(part, dict) or part.get("type") != "input_text" for part in result)
            or result[0].get("text") != "Script failed\nWall time 0.0 seconds\nOutput:\n"):
        return False
    error = result[1].get("text")
    rejected = _REJECTION.fullmatch(error) if isinstance(error, str) else None
    if not rejected:
        return False
    signature = set(re.findall(r"`(\w+)`", rejected["signature"]))
    return signature in _NATIVE_SIGNATURES and rejected["field"] in keys - signature


def read_argument_rejection(home: Path, attempt: Path, thread: str, turn: str, image_activity) -> str | None:
    """Return the evidence digest only for the same completed, rejected attempt."""
    if not re.fullmatch(r"[a-zA-Z0-9_-]{1,128}", thread) or not (attempt / "started").is_file():
        return None
    try:
        thread_file = attempt / "codex-thread.json"
        turn_file = attempt / "codex-turn.json"
        if (json.loads(thread_file.read_text(encoding="utf-8")).get("thread_id") != thread
                or json.loads(turn_file.read_text(encoding="utf-8")) != {"thread_id": thread, "turn_id": turn}):
            return None
        day = date.fromtimestamp(turn_file.stat().st_mtime)
        sessions = (home / "sessions").resolve(strict=True)
        candidates = []
        for offset in (-1, 0, 1):
            local_day = day + timedelta(days=offset)
            candidate_dir = sessions / local_day.strftime("%Y/%m/%d")
            candidates.extend(candidate_dir.glob(f"rollout-*-{thread}.jsonl"))
        if len(candidates) != 1:
            return None
        path = candidates[0]
        resolved = path.resolve(strict=True)
        if path.is_symlink() or not resolved.is_relative_to(sessions):
            return None
        with resolved.open("rb") as stream:
            raw = stream.read(_MAX_ROLLOUT_BYTES + 1)
        if len(raw) > _MAX_ROLLOUT_BYTES or not raw.endswith(b"\n"):
            return None
        rows = [json.loads(line) for line in raw.splitlines()]
        if (len(rows) < 6 or any(not isinstance(row.get("payload"), dict) for row in rows)
                or rows[0].get("type") != "session_meta"):
            return None
        meta = rows[0]["payload"]
        if meta.get("id") != thread or Path(meta["cwd"]).resolve() != attempt.resolve():
            return None
        if any(row["payload"].get("turn_id") not in (None, turn)
               or row["payload"].get("thread_id") not in (None, thread)
               or image_activity(row["payload"]) for row in rows):
            return None
        started = [i for i, row in enumerate(rows)
                   if row.get("type") == "event_msg" and row["payload"].get("type") == "task_started"
                   and row["payload"].get("turn_id") == turn]
        contexts = [i for i, row in enumerate(rows) if row.get("type") == "turn_context"
                    and row["payload"].get("turn_id") == turn
                    and Path(row["payload"]["cwd"]).resolve() == attempt.resolve()]
        ended = [i for i, row in enumerate(rows) if row.get("type") == "event_msg"
                 and row["payload"].get("type") in {"task_complete", "turn_aborted"}]
        if (len(started) != 1 or len(contexts) != 1 or ended != [len(rows) - 1]
                or rows[-1]["payload"].get("type") != "task_complete" or rows[-1]["payload"].get("turn_id") != turn):
            return None
        tool_records = [(i, row["payload"]) for i, row in enumerate(rows)
                        if row.get("type") == "response_item"
                        and str(row["payload"].get("type", "")).endswith(("_call", "_call_output"))]
        if len(tool_records) != 2:
            return None
        (call_at, call), (reply_at, reply) = tool_records
        if (not started[0] < contexts[0] < call_at < reply_at < ended[0]
                or call.get("type") != "custom_tool_call" or reply.get("type") != "custom_tool_call_output"
                or not _rejected_image_call(call, reply)):
            return None
        return hashlib.sha256(raw).hexdigest()
    except (OSError, ValueError, TypeError, AttributeError, KeyError, RecursionError):
        return None
