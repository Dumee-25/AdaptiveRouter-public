"""Fixture workloads: versioned, synthetic request mixes that benchmarks run (ADR 0030).

A workload is a JSON file in ``app/lab/workloads`` named ``<name>.v<version>.json``.
It ships with the code, is labelled synthetic, and is identified by its name, version
and SHA-256 digest, which every report records. Changing a workload means a new
version; a run names the version it used, so an old report can always be rerun.

Routing sees only a case's features (task class, input length, roles, max_tokens,
streaming). A live run also sends the case's messages, and scores the answer when the
case has an expected answer.
"""

import hashlib
import json
from dataclasses import dataclass
from functools import cache
from pathlib import Path
from typing import Any, Literal

from adaptive_router.snapshots import canonical
from adaptive_router.types import RoutingRequest
from pydantic import BaseModel, ConfigDict, Field

WORKLOAD_DIR = Path(__file__).parent / "workloads"
MAX_SAMPLES = 2000

ScoringMethod = Literal["exact_match", "field_match", "schema_validity"]


class _Model(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class WorkloadMessage(_Model):
    role: Literal["system", "developer", "user", "assistant"]
    content: str = Field(min_length=1, max_length=65_536)


class WorkloadCase(_Model):
    id: str = Field(pattern=r"^[a-z0-9][a-z0-9_-]{0,63}$")
    task_class: str = Field(pattern=r"^[a-z0-9][a-z0-9_-]{0,31}$")
    count: int = Field(default=1, ge=1, le=100)
    max_tokens: int | None = Field(default=None, ge=1, le=32_768)
    stream: bool = False
    messages: list[WorkloadMessage] = Field(min_length=1, max_length=50)
    expected: Any = None
    scoring_method: ScoringMethod | None = None

    def features(self) -> dict[str, Any]:
        """What routing sees, and nothing else: never the messages themselves."""
        return {
            "case_id": self.id,
            "task_class": self.task_class,
            "input_chars": sum(len(message.content) for message in self.messages),
            "roles": sorted({message.role for message in self.messages}),
            "max_tokens": self.max_tokens,
            "streaming": self.stream,
        }


class Workload(_Model):
    note: str | None = Field(default=None, alias="_note")
    name: str = Field(pattern=r"^[a-z0-9][a-z0-9-]{0,62}$")
    version: int = Field(ge=1)
    synthetic: bool
    description: str = Field(max_length=500)
    cases: list[WorkloadCase] = Field(min_length=1, max_length=200)

    def digest(self) -> str:
        payload = self.model_dump(mode="json", by_alias=True)
        return hashlib.sha256(canonical(payload).encode("utf-8")).hexdigest()

    def task_classes(self) -> list[str]:
        return sorted({case.task_class for case in self.cases})

    def samples_per_repetition(self) -> int:
        return sum(case.count for case in self.cases)

    def case(self, case_id: str) -> WorkloadCase | None:
        for case in self.cases:
            if case.id == case_id:
                return case
        return None


@dataclass(frozen=True, slots=True)
class Sample:
    """One request of a run: a case (or a recorded request) in one repetition."""

    index: int
    case_id: str
    repetition: int
    features: dict[str, Any]


def routing_request(features: dict[str, Any], *, now: Any) -> RoutingRequest:
    return RoutingRequest(
        task_class=str(features["task_class"]),
        input_chars=int(features["input_chars"]),
        needs_streaming=bool(features["streaming"]),
        roles=frozenset(features["roles"]),
        max_tokens=features.get("max_tokens"),
        now=now,
    )


def expand(cases: list[dict[str, Any]], repetitions: int) -> list[Sample]:
    """Every sample of a run, in a fixed order: repetition, then case, then copy."""
    samples: list[Sample] = []
    for repetition in range(repetitions):
        for case in cases:
            for _ in range(int(case.get("count", 1))):
                features = {key: value for key, value in case.items() if key != "count"}
                samples.append(Sample(len(samples), str(case["case_id"]), repetition, features))
    return samples


def workload_cases(workload: Workload) -> list[dict[str, Any]]:
    return [{**case.features(), "count": case.count} for case in workload.cases]


@cache
def catalog() -> dict[tuple[str, int], Workload]:
    found: dict[tuple[str, int], Workload] = {}
    for path in sorted(WORKLOAD_DIR.glob("*.json")):
        workload = Workload.model_validate(json.loads(path.read_text(encoding="utf-8")))
        if path.name != f"{workload.name}.v{workload.version}.json":
            raise ValueError(f"workload file {path.name} does not match its name and version")
        found[(workload.name, workload.version)] = workload
    return found


def find(name: str, version: int) -> Workload | None:
    return catalog().get((name, version))
