"""Counters that let a test observe what the mock saw (``GET /_mock/stats``).

The end-to-end check uses ``stream_disconnects`` to prove that a client
disconnecting from the gateway reaches the upstream (SPEC.md section 18.2), and
the credential counters to prove which provider credential the gateway sent.
Credentials are recorded only as a short hash, never as the key itself.
"""

from dataclasses import asdict, dataclass, field


@dataclass
class Stats:
    requests_total: int = 0
    streams_started: int = 0
    streams_completed: int = 0
    stream_disconnects: int = 0
    # Requests refused because the bearer key was missing or not accepted.
    unauthorized_total: int = 0
    # Accepted requests by credential fingerprint (see ``fingerprint``).
    credentials: dict[str, int] = field(default_factory=dict)

    def reset(self) -> None:
        self.requests_total = 0
        self.streams_started = 0
        self.streams_completed = 0
        self.stream_disconnects = 0
        self.unauthorized_total = 0
        self.credentials = {}

    def as_dict(self) -> dict[str, int]:
        """The counters, without the per-credential breakdown (``/_mock/credentials``)."""
        counters = asdict(self)
        counters.pop("credentials")
        return {name: int(value) for name, value in counters.items()}


STATS = Stats()
