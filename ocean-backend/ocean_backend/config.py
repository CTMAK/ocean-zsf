import json
import os
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import urlsplit

from .core import Secrets


def endpoint(value):
    parsed = urlsplit(value)
    port = parsed.port
    if (parsed.scheme != "https" or not parsed.hostname or parsed.username or parsed.password
            or port == 0 or parsed.path not in ("", "/") or parsed.query or parsed.fragment):
        raise ValueError("Expected an HTTPS origin")
    return value.rstrip("/")


@dataclass(frozen=True)
class Timing:
    storage_timeout: float = 25
    node_timeout: float = 45
    ttl: int = 1800
    renew_before: int = 600
    reserve: int = 120
    attempts: int = 3
    observe_interval: int = 30

    def __post_init__(self):
        if (not 0 < self.storage_timeout <= 180 or not 0 < self.node_timeout <= 240
                or not 1 <= self.attempts <= 5 or not 1 <= self.ttl <= 3600
                or not 1 <= self.observe_interval <= 300 or self.reserve <= 0):
            raise ValueError("Invalid timeout, retry or lease settings")
        cost = ((self.storage_timeout + self.node_timeout) * self.attempts
                + 2 * sum(2 ** attempt for attempt in range(1, self.attempts))
                + 3 * (self.storage_timeout + self.node_timeout))
        if not cost + self.reserve + self.observe_interval < self.renew_before < self.ttl:
            raise ValueError("Lease window does not cover renewal and checkpoint budget")

    @property
    def observation_max_age(self):
        return self.observe_interval + self.storage_timeout + self.node_timeout + 10


@dataclass(frozen=True)
class Settings:
    dsn: str
    secrets: Secrets
    issuer: str
    origins: tuple[str, ...]
    audience: str | None
    tls: dict
    quotas: dict
    timing: Timing

    @classmethod
    def load(cls):
        raw = json.loads(Path(os.environ["OCEAN_CONFIG"]).read_text(encoding="utf-8"))
        origins = tuple(raw["clerk"]["origins"])
        if not origins:
            raise ValueError("At least one authorized Clerk origin is required")
        quotas = raw["quotas"]
        for quota in quotas.values():
            if (quota.keys() != {"live", "total", "state"}
                    or not all(type(value) is int and 2**20 <= value <= 2**50 for value in quota.values())
                    or quota["total"] < quota["live"]):
                raise ValueError("Invalid Storage quota policy")
        return cls(os.environ["OCEAN_DATABASE_URL"],
                   Secrets(Path(os.environ["OCEAN_SECRET_KEY_FILE"]).read_bytes()),
                   endpoint(raw["clerk"]["issuer"]), origins, raw["clerk"].get("audience"),
                   raw["tls"], quotas, Timing(**raw.get("timing", {})))
