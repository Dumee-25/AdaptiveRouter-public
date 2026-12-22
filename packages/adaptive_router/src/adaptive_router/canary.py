"""Canary assignment and the rule for what may be a canary (SPEC.md section 7.9, step 6).

Both are pure, so the gateway that assigns, the control API that admits a canary
and a test that recomputes an assignment later all agree.
"""

import hashlib
from typing import Literal

from adaptive_router.policies import Constraints, PolicyDocument, QualityGate
from adaptive_router.validation import Issue

Arm = Literal["baseline", "candidate"]

# Above half, the baseline would be the experiment: promote the candidate instead.
MAX_PERCENT = 50
# The candidate is served only while the guardrails were checked this recently. The
# gateway enforces it and the control plane shows it, so the two share one number.
GUARDRAIL_MAX_AGE_SECONDS = 120
_BUCKETS = 10_000


def sample_bucket(scope: str, request_id: str) -> int:
    """A request's bucket, 0 to 9999, for one scope (a canary's or a shadow's id).

    A hash of recorded values, not a random draw: anyone holding the two ids can
    recompute it, and two scopes sample independently of each other.
    """
    digest = hashlib.sha256(f"{scope}:{request_id}".encode()).digest()
    return int.from_bytes(digest[:8], "big") % _BUCKETS


def in_sample(scope: str, request_id: str, *, percent: int) -> bool:
    """Whether a request is in the ``percent`` of traffic sampled for ``scope``.

    Raising the percentage only adds requests: one that was in stays in.
    """
    return sample_bucket(scope, request_id) < percent * (_BUCKETS // 100)


def assign_arm(canary_id: str, request_id: str, *, percent: int) -> Arm:
    return "candidate" if in_sample(canary_id, request_id, percent=percent) else "baseline"


def loosened_constraints(baseline: PolicyDocument, candidate: PolicyDocument) -> tuple[Issue, ...]:
    """Every hard constraint the candidate relaxes. Empty means it may be a canary.

    A canary tries another way of *choosing* on real traffic. It is not a way to
    send real traffic somewhere the policy in force forbids, even for one percent
    of requests, so each hard constraint must be at least as strict as the
    baseline's. (Publishing and activating a looser version stays possible: that is
    a decision about the constraint, made for all traffic and audited as such.)
    """
    issues: list[Issue] = []
    was, now = baseline.constraints, candidate.constraints

    def loosened(field: str, message: str) -> None:
        issues.append(Issue(f"constraints.{field}", "CONSTRAINT_LOOSENED", message))

    if _widened(was.provider_allowlist, now.provider_allowlist):
        loosened("provider_allowlist", "allows a provider the baseline does not")
    if _widened(was.allowed_regions, now.allowed_regions):
        loosened("allowed_regions", "allows a region the baseline does not")
    if was.require_streaming_compatibility and not now.require_streaming_compatibility:
        loosened("require_streaming_compatibility", "no longer required")
    if now.deadline_ms > was.deadline_ms:
        loosened("deadline_ms", "longer than the baseline's")
    cap = was.max_estimated_request_cost_usd
    new_cap = now.max_estimated_request_cost_usd
    if cap is not None and (new_cap is None or new_cap > cap):
        loosened("max_estimated_request_cost_usd", "higher than the baseline's, or removed")
    for gate in was.quality_gates:
        problem = _gate_loosened(gate, now)
        if problem is not None:
            loosened("quality_gates", f"the gate for {gate.task_class!r} {problem}")
    return tuple(issues)


def _widened(was: list[str], now: list[str]) -> bool:
    """An allowlist: empty means anything goes, so emptying one widens it."""
    return bool(was) and (not now or not set(now) <= set(was))


def _gate_loosened(gate: QualityGate, constraints: Constraints) -> str | None:
    match = next((g for g in constraints.quality_gates if g.task_class == gate.task_class), None)
    if match is None:
        return "was removed"
    if match.evaluation_set != gate.evaluation_set:
        return "uses another evaluation set"
    if match.min_pass_rate < gate.min_pass_rate:
        return "has a lower min_pass_rate"
    if match.min_samples < gate.min_samples:
        return "has a lower min_samples"
    if gate.missing_evaluation == "reject" and match.missing_evaluation != "reject":
        return "no longer rejects missing evidence"
    if gate.quality_basis == "lower_bound" and match.quality_basis != "lower_bound":
        return "no longer tests the lower bound"
    return None
