"""Redact secrets and tokens before anything is written to disk."""
import json, re
from . import config

TOKEN_KEYS = re.compile(r"(token|secret|api[_-]?key|authorization|password|bearer)", re.I)


def redact(obj):
    if isinstance(obj, dict):
        return {k: ("<redacted>" if TOKEN_KEYS.search(str(k)) and v else redact(v)) for k, v in obj.items()}
    if isinstance(obj, list):
        return [redact(v) for v in obj]
    if isinstance(obj, str):
        for s in config.SECRETS + _extra:
            if s and s in obj:
                obj = obj.replace(s, "<redacted>")
        return re.sub(r"(?i)bearer\s+[A-Za-z0-9._~+/=-]{8,}", "Bearer <redacted>", obj)
    return obj


_extra: list[str] = []


def add_secret(s: str):
    """Register a runtime secret (e.g. world tokens) so it is scrubbed from logs."""
    if s and len(s) >= 12 and s not in _extra:   # short test tokens ("a") must never be treated as secrets
        _extra.append(s)


def jsonl(path, record: dict):
    with open(path, "a") as f:
        f.write(json.dumps(redact(record), default=str) + "\n")
