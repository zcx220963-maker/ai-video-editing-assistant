"""Sidecar trace writer for project-internal evaluation events."""

from __future__ import annotations

import json
import os
import re
import tempfile
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Mapping


_SECRET_KEY = re.compile(
    r"(?:^|[_-])(?:api[_-]?key|authorization|password|secret|access[_-]?token|"
    r"bearer[_-]?token)(?:$|[_-])",
    re.I,
)
_SECRET_VALUE = re.compile(r"\bsk-[A-Za-z0-9_-]{12,}\b")


def _redact(value: Any, *, key: str = "") -> Any:
    if key and _SECRET_KEY.search(key):
        return "[REDACTED]"
    if isinstance(value, Mapping):
        return {
            str(item_key): _redact(item, key=str(item_key))
            for item_key, item in value.items()
        }
    if isinstance(value, (list, tuple)):
        return [_redact(item) for item in value]
    if isinstance(value, str):
        return _SECRET_VALUE.sub("[REDACTED]", value)
    return value


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


class SidecarTrace:
    def __init__(
        self,
        path: str | Path,
        *,
        case_id: str,
        run_id: str,
    ) -> None:
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.case_id = case_id
        self.run_id = run_id
        self._events = 0

    def add(self, event_type: str, **payload: Any) -> None:
        self._events += 1
        row = {
            "schema_version": 1,
            "case_id": self.case_id,
            "run_id": self.run_id,
            "span_id": f"project-{self._events}",
            "type": event_type,
            "timestamp": _utc_now(),
            **payload,
        }
        row = _redact(row)
        line = json.dumps(
            row, ensure_ascii=False, sort_keys=True, default=str)
        with self.path.open("a", encoding="utf-8", newline="\n") as stream:
            stream.write(line + "\n")
            stream.flush()
            os.fsync(stream.fileno())


def write_result_atomic(path: str | Path, payload: Mapping[str, Any]) -> None:
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    descriptor, temp_name = tempfile.mkstemp(
        prefix=f".{target.name}.",
        suffix=".tmp",
        dir=str(target.parent),
    )
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8", newline="\n") as stream:
            stream.write(json.dumps(
                payload, ensure_ascii=False, indent=2, sort_keys=True) + "\n")
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temp_name, target)
    finally:
        if os.path.exists(temp_name):
            os.unlink(temp_name)
