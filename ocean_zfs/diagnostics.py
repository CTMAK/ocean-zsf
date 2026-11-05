"""Bounded structured diagnostics: never serialize requests or exceptions."""
SERVICE = "ocean-zfs"
import contextvars
import datetime
import json
import logging
import re
import time

context = contextvars.ContextVar("ocean_log_context", default={})
_last = {}


def emit(event, *, level="INFO", duration=0, code="OK", repeat=None, **fields):
    if repeat:
        now = time.monotonic()
        if now - _last.get(repeat, -1e9) < 60:
            return
        _last[repeat] = now
    record = {"timestamp": datetime.datetime.now(datetime.timezone.utc).isoformat(),
              "level": level, "service": SERVICE, "event": event,
              "duration_ms": round(duration * 1000, 3), "code": code}
    allowed = {"trace_id", "operation_id", "project_id", "session_id", "grant_id",
               "epoch", "generation", "state", "writers_stopped", "durable",
               "outcome_known", "staging_preserved", "phase", "result"}
    for key, value in {**context.get(), **fields}.items():
        if key in allowed and (value is None or isinstance(value, (bool, int)) or
                isinstance(value, str) and re.fullmatch(r"[a-zA-Z0-9_.:-]{1,128}", value)):
            record[key] = value
    logging.getLogger("ocean").log(getattr(logging, level), json.dumps(record, separators=(",", ":")))


def configure():
    logging.basicConfig(level=logging.INFO, format="%(message)s", force=True)
