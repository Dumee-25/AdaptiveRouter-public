"""Counters that let a test observe what the mock saw (``GET /_mock/stats``).

The end-to-end check uses ``stream_disconnects`` to prove that a client
disconnecting from the gateway reaches the upstream (SPEC.md section 18.2).
"""

from dataclasses import asdict, dataclass


@dataclass
class Stats:
    requests_total: int = 0
    streams_started: int = 0
    streams_completed: int = 0
    stream_disconnects: int = 0

    def reset(self) -> None:
        self.requests_total = 0
        self.streams_started = 0
        self.streams_completed = 0
        self.stream_disconnects = 0

    def as_dict(self) -> dict[str, int]:
        return asdict(self)


STATS = Stats()
