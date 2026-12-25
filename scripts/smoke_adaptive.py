"""Phase 8 smoke checks: canaries, live shadow, paired comparisons and calibration.

The done-when of SPEC.md section 19, Phase 8, against real PostgreSQL and real calls
(every upstream is the synthetic mock):

- a canary serves its share of a policy's requests under another published version, its
  arms are the ledger's rows, and promoting it moves the policy; a candidate that loosens
  a hard constraint is refused, and one that fails is rolled back by the watcher, with
  nobody involved;
- live shadow calls nothing until an administrator approves it, then only a sample, within
  its daily limit, and ends with the shadow policy it was approved for; every call is in
  the ledger as ``origin = 'shadow'`` and no content is stored;
- a live benchmark on held-out cases shows an improvement with its uncertainty and its
  failures, recomputed here from the stored rows, and shows where a quality prior does not
  hold;
- the calibration view is what the ledger and the stored decisions say.

``smoke.py`` calls ``adaptive_checks`` after the Lab checks, whose evaluation run is the
evidence the quality gate reads. Standard library only.
"""

from __future__ import annotations

import math
import time
import urllib.parse
from collections.abc import Callable
from dataclasses import dataclass
from decimal import Decimal
from typing import Any

from smoke_connect import Person, _text_of
from smoke_connect import World as ConnectWorld

Expect = Callable[[object, object], None]
SqlCall = Callable[..., str]
HttpCall = Callable[..., tuple[int, dict[str, str], Any]]
Register = Callable[[str, Callable[[], None]], None]

# The Lab worker checks canaries every CANARY_CHECK_SECONDS (10 by default).
CHECK_TIMEOUT_SECONDS = 60
RUN_TIMEOUT_SECONDS = 240
MIN_SAMPLES = 10


@dataclass(frozen=True)
class Context:
    web: str
    control_api: str
    gateway: str
    dev_key: str
    expect: Expect
    http: HttpCall
    sql: SqlCall
    # Whether a text appears anywhere in the database's data (pg_dump --data-only).
    stored_anywhere: Callable[[str], bool]


def _policy(name: str, alias: str, *, max_cost: str = "0.10") -> dict[str, Any]:
    """A policy that always chooses one alias, and never retries or falls back."""
    return {
        "schema_version": 1,
        "name": name,
        "routing": {
            "strategy": "priority",
            "allowed_model_aliases": [alias],
            "priority_order": [alias],
            "output_token_estimate": {
                "source": "rolling_average",
                "min_samples": 5,
                "default_output_tokens": 100,
                "max_output_tokens_bound": 512,
            },
        },
        "constraints": {
            "max_estimated_request_cost_usd": max_cost,
            "deadline_ms": 25000,
            "provider_allowlist": ["mock"],
            "unknown_price_behavior": "reject",
            "quality_gates": [],
        },
        "reliability": {
            "max_total_attempts": 1,
            "retry_transient_statuses": [],
            "fallback_before_first_byte": False,
            "fallback_after_first_byte": False,
            "timeout_connect_ms": 3000,
            "timeout_first_byte_ms": 12000,
        },
    }


def _exact_p(only_first: int, only_second: int) -> float:
    """McNemar's exact test: the two-sided binomial p-value of the discordant pairs."""
    pairs = only_first + only_second
    if pairs == 0:
        return 1.0
    tail = sum(math.comb(pairs, k) for k in range(min(only_first, only_second) + 1))
    return min(1.0, 2 * tail / float(2**pairs))


def adaptive_checks(
    ctx: Context, people: ConnectWorld, engineer: Person | None, register: Register
) -> None:
    expect = ctx.expect
    project = people.ids.get("alice_project", "")
    canary_policy = f"canary-{people.suffix}"
    shadow_policy = f"shadow-{people.suffix}"
    marker = f"smoke-shadow-{people.suffix}"
    found: dict[str, Any] = {}

    def need(person: Person | None) -> Person:
        expect(person is not None, "an earlier setup step did not run")
        if person is None:  # expect() has already raised; this narrows the type
            raise RuntimeError("unreachable")
        return person

    def ok(
        method: str,
        path: str,
        body: object = None,
        *,
        status: int = 200,
        person: Person | None = people.alice,
    ) -> Any:
        got, answer = need(person).api(method, f"{ctx.control_api}/api/v1{path}", body)
        expect(got == status, (method, path, got, answer))
        return answer

    def refused(
        person: Person | None, method: str, path: str, status: int, code: str, body: object = None
    ) -> str:
        got, answer = need(person).api(method, f"{ctx.control_api}/api/v1{path}", body)
        expect(got == status, (method, path, got, answer))
        expect(answer["error"]["code"] == code, (method, path, answer))
        return str(answer["error"]["message"])

    def page_text(path: str) -> str:
        status, _, html = need(people.alice_web).call("GET", f"{ctx.web}{path}")
        expect(status == 200, (path, status))
        return _text_of(html)

    def publish(document: dict[str, Any]) -> int:
        published = ok("POST", f"/projects/{project}/policies", {"document": document}, status=201)
        return int(published["version"])

    def ask(
        *, policy: str | None = None, model: str = "tenax/auto", content: str = "Say hello."
    ) -> tuple[int, dict[str, str]]:
        headers = {"Authorization": f"Bearer {ctx.dev_key}"}
        if policy is not None:
            headers["x-tenax-policy"] = policy
        status, answered, _ = ctx.http(
            "POST",
            f"{ctx.gateway}/v1/chat/completions",
            {"model": model, "messages": [{"role": "user", "content": content}]},
            headers,
        )
        return status, answered

    def until(what: str, probe: Callable[[], Any], timeout: float = CHECK_TIMEOUT_SECONDS) -> Any:
        deadline = time.monotonic() + timeout
        while True:
            value = probe()
            if value:
                return value
            expect(time.monotonic() < deadline, f"timed out waiting until {what}")
            time.sleep(0.5)

    def database_now() -> str:
        return ctx.sql(
            "SELECT to_char(clock_timestamp() AT TIME ZONE 'UTC', "
            '\'YYYY-MM-DD"T"HH24:MI:SS.US"Z"\')'
        )

    def canary(canary_id: str) -> dict[str, Any]:
        answer: dict[str, Any] = ok("GET", f"/projects/{project}/canaries/{canary_id}")
        return answer

    def start(version: int, **guardrails: object) -> dict[str, Any]:
        started: dict[str, Any] = ok(
            "POST",
            f"/projects/{project}/policies/{canary_policy}/canaries",
            {
                "candidate_version": version,
                "percent": 50,
                # The mock answers in a few milliseconds, where a ratio measures noise.
                "guardrails": {
                    "min_samples": MIN_SAMPLES,
                    "max_latency_p95_ratio": None,
                    **guardrails,
                },
            },
            status=201,
        )
        return started

    # --- canaries -----------------------------------------------------------------------

    def a_canary_serves_its_share_from_the_first_check() -> None:
        expect(publish(_policy(canary_policy, "mock-fast")) == 1, "a new policy starts at v1")
        ok("POST", f"/projects/{project}/policies/{canary_policy}/versions/1/activate")
        expect(publish(_policy(canary_policy, "mock-ok")) == 2, "v2")
        loose = publish(_policy(canary_policy, "mock-ok", max_cost="0.50"))
        message = refused(
            people.alice,
            "POST",
            f"/projects/{project}/policies/{canary_policy}/canaries",
            400,
            "INVALID_REQUEST",
            {"candidate_version": loose, "percent": 5},
        )
        expect("max_estimated_request_cost_usd" in message, message)

        started = start(2)
        found["canary"] = started["id"]
        until("the candidate is served", lambda: canary(started["id"])["candidate_served"])
        served = {"mock-fast": 0, "mock-ok": 0}
        for _ in range(60):
            status, headers = ask(policy=canary_policy)
            expect(status == 200, status)
            version = headers["x-tenax-policy-version"]
            alias = headers["x-tenax-model"]
            expect(
                version == f"{canary_policy}@{1 if alias == 'mock-fast' else 2}", (version, alias)
            )
            served[alias] += 1
        # 60 requests at 50%: fewer than ten in an arm happens once in fifty million runs
        expect(min(served.values()) >= MIN_SAMPLES, served)
        # a request that names its deployment is in neither arm
        status, headers = ask(policy=canary_policy, model="mock-fast")
        expect(status == 200, status)
        named = ctx.sql(
            "SELECT canary_id IS NULL AND canary_arm IS NULL FROM inference_requests "
            "WHERE request_id = :'rid'",
            rid=headers["x-tenax-request-id"],
        )
        expect(named == "t", "a named deployment was counted in the canary")

        comparison = canary(started["id"])["comparison"]
        for arm, alias in (("baseline", "mock-fast"), ("candidate", "mock-ok")):
            row = ctx.sql(
                "SELECT count(*) || ' ' || count(*) FILTER (WHERE status = 'succeeded') || ' ' "
                "|| count(*) FILTER (WHERE served_alias = :'alias') || ' ' "
                "|| percentile_disc(0.95) WITHIN GROUP (ORDER BY duration_ms) || ' ' "
                "|| avg(cost_usd) FROM inference_requests "
                "WHERE canary_id = CAST(:'cid' AS uuid) AND canary_arm = :'arm'",
                cid=started["id"],
                arm=arm,
                alias=alias,
            ).split()
            report = comparison[arm]
            expect([report["finished"], report["succeeded"]] == [int(row[0]), int(row[1])], row)
            expect(int(row[0]) == int(row[2]) == served[alias], (row, served))
            expect(report["latency_p95_ms"] == int(row[3]), (report["latency_p95_ms"], row))
            expect(
                abs(Decimal(report["mean_cost_usd"]) - Decimal(row[4])) < Decimal("0.00000001"),
                (report["mean_cost_usd"], row),
            )
        expect(comparison["state"] == "within_guardrails", comparison)

    def promoting_the_candidate_makes_it_active() -> None:
        done = ok(
            "POST",
            f"/projects/{project}/canaries/{found['canary']}/promote",
            {"accept_insufficient_evidence": False},
        )
        expect(done["status"] == "promoted" and done["candidate_served"] is False, done)
        detail = ok("GET", f"/projects/{project}/policies/{canary_policy}")
        expect(detail["active_version"] == 2, detail["active_version"])
        for _ in range(5):
            status, headers = ask(policy=canary_policy)
            expect(
                (status, headers["x-tenax-policy-version"]) == (200, f"{canary_policy}@2"), headers
            )

    def a_failing_candidate_is_rolled_back_by_itself() -> None:
        failing = publish(_policy(canary_policy, "mock-400"))
        started = start(failing)
        found["rolled_back"] = started["id"]
        until("the candidate is served", lambda: canary(started["id"])["candidate_served"])

        def ended() -> bool:
            for _ in range(10):
                ask(policy=canary_policy)
            return bool(canary(started["id"])["status"] != "running")

        until("the guardrail ends the canary", ended)
        done = canary(started["id"])
        expect(
            (done["status"], done["end_reason"]) == ("rolled_back", "GUARDRAIL_FAILURE_RATE"), done
        )
        # what was known when it ended is kept with it
        candidate = done["comparison"]["candidate"]
        expect(candidate["failed"] == candidate["finished"] >= MIN_SAMPLES, candidate)
        expect(done["comparison"]["baseline"]["failed"] == 0, done["comparison"]["baseline"])
        expect(done["comparison"]["failure_rate_difference_interval"]["lower"] > 0, done)
        for _ in range(10):
            status, headers = ask(policy=canary_policy)
            expect(
                (status, headers["x-tenax-policy-version"]) == (200, f"{canary_policy}@2"), headers
            )
        audited = ctx.sql(
            "SELECT actor || ' ' || count(*) FROM audit_events WHERE event = 'canary.rolled_back' "
            "AND metadata->>'canary_id' = :'cid' GROUP BY actor",
            cid=started["id"],
        )
        expect(audited == "system:canary-watch 1", audited)

    # --- live shadow ----------------------------------------------------------------------

    def shadow_rows(since: str) -> tuple[int, int]:
        """(results recorded, shadow requests in the ledger) for the project since then."""
        row = ctx.sql(
            "SELECT (SELECT count(*) FROM live_shadow_results WHERE project_id = "
            "CAST(:'project' AS uuid) AND created_at >= CAST(:'since' AS timestamptz)) || ' ' || "
            "(SELECT count(*) FROM inference_requests WHERE project_id = "
            "CAST(:'project' AS uuid) AND origin = 'shadow' "
            "AND started_at >= CAST(:'since' AS timestamptz))",
            project=project,
            since=since,
        ).split()
        return int(row[0]), int(row[1])

    def settled(since: str, *, at_least: int) -> tuple[int, int]:
        """The counts once the off-path calls have stopped adding to them."""
        last = until(
            f"{at_least} shadow results are recorded",
            lambda: rows if (rows := shadow_rows(since))[0] >= at_least else None,
        )
        while True:
            time.sleep(1.5)
            now = shadow_rows(since)
            if now == last:
                return now
            last = now

    def approval(limit: str) -> dict[str, Any]:
        return {
            "sample_percent": 50,
            "daily_limit_usd": limit,
            "expires_in_days": 1,
            "confirm_billable": True,
            "confirm_content_sharing": True,
        }

    def nothing_is_called_without_an_approval() -> None:
        found["shadow_before"] = ok("GET", f"/projects/{project}/policies")["shadow"]
        version = publish(_policy(shadow_policy, "mock-economy"))
        ok(
            "PUT",
            f"/projects/{project}/shadow-policy",
            {"policy": shadow_policy, "version": version},
        )
        path = f"/projects/{project}/live-shadow"
        state = ok("GET", path)
        expect(state["approval"] is None, state)
        since = database_now()
        for _ in range(10):
            expect(ask()[0] == 200, "a routed request")
        time.sleep(2)
        expect(shadow_rows(since) == (0, 0), "a shadow call without an approval")
        # the approval itself: both confirmations, the right role, the right organization
        for missing in ("confirm_billable", "confirm_content_sharing"):
            refused(
                people.alice, "PUT", path, 400, "INVALID_REQUEST",
                {**approval("0.50"), missing: False},
            )  # fmt: skip
        refused(engineer, "PUT", path, 403, "FORBIDDEN", approval("0.50"))
        refused(people.bob, "PUT", path, 404, "NOT_FOUND", approval("0.50"))
        refused(people.bob, "GET", path, 404, "NOT_FOUND")
        refused(
            engineer,
            "POST",
            f"/projects/{project}/policies/{canary_policy}/canaries",
            403,
            "FORBIDDEN",
            {"candidate_version": 1, "percent": 5},
        )
        refused(
            people.bob, "GET", f"/projects/{project}/canaries/{found['canary']}", 404, "NOT_FOUND"
        )

    def an_approved_sample_is_called_and_compared() -> None:
        state = ok("PUT", f"/projects/{project}/live-shadow", approval("0.50"))
        expect(state["approval"]["policy"]["name"] == shadow_policy, state)
        since = found["since"] = database_now()
        for number in range(40):
            status, headers = ask(content=f"Say hello to {marker} {number}.")
            # what the caller gets is the served policy's answer, as ever
            expect((status, headers["x-tenax-model"]) == (200, "mock-fast"), headers)
        recorded, in_ledger = settled(since, at_least=5)
        expect(recorded < 40, "every request was sampled at 50%")
        query = urllib.parse.urlencode({"since": since})
        report = ok("GET", f"/projects/{project}/insights/live-shadow?{query}")
        expect([report["sampled"], report["called"]] == [recorded, in_ledger], (report, recorded))
        expect(report["called"] >= 5, report)
        expect(
            [(r["served_alias"], r["shadow_alias"]) for r in report["routes"]]
            == [("mock-fast", "mock-economy")],
            report["routes"],
        )
        row = ctx.sql(
            "SELECT count(*) FILTER (WHERE s.outcome = 'succeeded') || ' ' "
            "|| count(*) FILTER (WHERE s.answers_match) || ' ' || sum(l.cost_usd) || ' ' "
            "|| percentile_cont(0.5) WITHIN GROUP "
            "   (ORDER BY s.shadow_latency_ms - s.served_latency_ms) "
            "FROM live_shadow_results s "
            "JOIN inference_requests l ON l.request_id = s.shadow_request_id "
            "JOIN inference_requests r ON r.request_id = s.request_id AND r.origin = 'api' "
            "WHERE s.project_id = CAST(:'project' AS uuid) "
            "AND s.created_at >= CAST(:'since' AS timestamptz) AND s.outcome <> 'skipped'",
            project=project,
            since=since,
        ).split()
        expect(int(row[0]) == report["called"] - report["failures"]["shadow_failed"], (row, report))
        # The mock gives every plain chat request the same answer, so the two always agree.
        expect(int(row[1]) == report["answers"]["matched"] == report["called"], (row, report))
        expect(Decimal(report["cost"]["spent_usd"]) == Decimal(row[2]), (row, report["cost"]))
        expect(abs(report["latency"]["median_difference_ms"] - float(row[3])) < 1, (row, report))
        # Each call's attempt is in the ledger with the cost its request row has.
        calls = ctx.sql(
            "SELECT count(*) || ' ' || count(a.id) || ' ' "
            "|| count(*) FILTER (WHERE c.amount_usd = l.cost_usd) "
            "FROM live_shadow_results s "
            "JOIN inference_requests l ON l.request_id = s.shadow_request_id "
            "LEFT JOIN upstream_attempts a ON a.request_id = l.id AND a.outcome = 'succeeded' "
            "LEFT JOIN cost_observations c ON c.attempt_id = a.id "
            "WHERE s.project_id = CAST(:'project' AS uuid) "
            "AND s.created_at >= CAST(:'since' AS timestamptz) AND s.outcome = 'succeeded'",
            project=project,
            since=since,
        ).split()
        expect(calls == [row[0]] * 3, f"calls, attempts, matching costs: {calls}")
        today = ok("GET", f"/projects/{project}/live-shadow")
        expect(today["calls_today"] >= in_ledger, today)
        expect(Decimal(today["spent_today_usd"]) >= Decimal(row[2]), today)
        expect(not ctx.stored_anywhere(marker), "a shadowed prompt is in the database")

    def the_daily_limit_and_the_end_of_the_approval_stop_the_calls() -> None:
        # Today's spend carries over to a new approval, so a limit below it allows nothing.
        ok("PUT", f"/projects/{project}/live-shadow", approval("0.000001"))
        since = database_now()
        for _ in range(20):
            expect(ask()[0] == 200, "a routed request")
        recorded, in_ledger = settled(since, at_least=1)
        expect(in_ledger == 0, f"{in_ledger} calls over the daily limit")
        reasons = ctx.sql(
            "SELECT DISTINCT outcome || ' ' || reason FROM live_shadow_results "
            "WHERE project_id = CAST(:'project' AS uuid) "
            "AND created_at >= CAST(:'since' AS timestamptz)",
            project=project,
            since=since,
        )
        expect(reasons == "skipped DAILY_LIMIT", (recorded, reasons))

        # Back to the shadow policy that was there: the approval was not for that one.
        before = found["shadow_before"]
        if before is None:
            ok("DELETE", f"/projects/{project}/shadow-policy")
        else:
            ok(
                "PUT",
                f"/projects/{project}/shadow-policy",
                {"policy": before["policy"], "version": before["version"]},
            )
        expect(ok("GET", f"/projects/{project}/live-shadow")["approval"] is None, "still approved")
        ended = ctx.sql(
            "SELECT metadata->>'reason' FROM audit_events WHERE event = 'live_shadow.ended' "
            "AND project_id = CAST(:'project' AS uuid) ORDER BY occurred_at DESC LIMIT 1",
            project=project,
        )
        expect(ended == "SHADOW_POLICY_MOVED", ended)
        since = database_now()
        for _ in range(10):
            expect(ask()[0] == 200, "a routed request")
        time.sleep(2)
        expect(shadow_rows(since) == (0, 0), "calls went on after the approval ended")

    # --- is it better? ----------------------------------------------------------------------

    def held_out_cases_show_the_improvement_and_its_failures() -> None:
        queued = ok(
            "POST",
            f"/projects/{project}/lab/benchmarks",
            {
                "kind": "live",
                "name": f"smoke-adaptive-{people.suffix}",
                "workload": {"name": "intent-held-out", "version": 1},
                "policies": [{"name": "labels-cheapest"}, {"name": "quality-gated"}],
                "confirm_billable": True,
                "max_spend_usd": "0.20",
            },
            status=202,
        )
        path = f"/lab/benchmarks/{queued['id']}"
        until(
            "the live benchmark finishes",
            lambda: ok("GET", path)["status"] in ("succeeded", "failed"),
            RUN_TIMEOUT_SECONDS,
        )
        run = ok("GET", path)
        expect(run["status"] == "succeeded", (run["status"], run["error_code"]))
        found["run"] = run["id"]
        comparison = run["report"]["comparison"]
        expect(comparison["held_out"]["status"] == "held_out", comparison["held_out"])
        expect(comparison["held_out"]["overlapping_cases_left_out"] == 0, comparison["held_out"])
        expect(len(comparison["policies"]) == 1, comparison["policies"])
        policy = comparison["policies"][0]
        both, only_reference, only_policy, neither = (
            int(value)
            for value in ctx.sql(
                "SELECT count(*) FILTER (WHERE r.quality_pass AND p.quality_pass) || ' ' "
                "|| count(*) FILTER (WHERE r.quality_pass AND NOT p.quality_pass) || ' ' "
                "|| count(*) FILTER (WHERE NOT r.quality_pass AND p.quality_pass) || ' ' "
                "|| count(*) FILTER (WHERE NOT r.quality_pass AND NOT p.quality_pass) "
                "FROM benchmark_results r JOIN benchmark_results p "
                "ON p.run_id = r.run_id AND p.case_id = r.case_id AND p.policy_key = :'policy' "
                "WHERE r.run_id = :'rid' AND r.policy_key = :'reference'",
                rid=run["id"],
                reference=comparison["reference"],
                policy=policy["key"],
            ).split()
        )
        quality = policy["quality"]
        cases = both + only_reference + only_policy + neither
        expect(cases == quality["cases"] == 80, (cases, quality))
        expect(
            [quality[k] for k in ("both", "only_reference", "only_policy", "neither")]
            == [both, only_reference, only_policy, neither],
            quality,
        )
        difference = (only_policy - only_reference) / cases
        expect(abs(quality["difference"] - difference) < 1e-6, (quality, difference))
        p_value = _exact_p(only_reference, only_policy)
        expect(abs(quality["p_value"] - p_value) < 1e-4, (quality["p_value"], p_value))
        expect(quality["interval"]["lower"] > 0 and p_value < 0.05, quality)
        expect(quality["finding"] == "higher" and policy["improvement_shown"] is True, policy)
        expect(policy["constraints"] == {"kept": True, "loosened": []}, policy["constraints"])
        # the failure analysis is the same rows
        failures = policy["failures"]
        expect(failures["regression_count"] == only_reference, failures)
        expect(failures["improvement_count"] == only_policy, failures)
        expect(failures["policy_wrong"] == only_reference + neither, failures)
        print(
            f"        correct on {both + only_reference} -> {both + only_policy} of {cases}: "
            f"{difference * 100:+.1f} points, 95% interval "
            f"[{quality['interval']['lower'] * 100:.1f}, "
            f"{quality['interval']['upper'] * 100:.1f}], p = {p_value:.4f}"
        )
        # The gate admitted mock-labeler for a perfect score on its evaluation set. That
        # score does not hold on cases it was not measured on, and the report says so.
        priors = {entry["alias"]: entry for entry in comparison["calibration"]}
        labeler = priors["mock-labeler"]
        expect(labeler["prior"]["rate"] == 1.0, labeler)
        expect(labeler["measured"]["samples"] == cases, labeler)
        expect(
            abs(labeler["measured"]["rate"] - (both + only_policy) / cases) < 1e-6,
            (labeler, both, only_policy),
        )
        expect(labeler["consistent"] is False, labeler)

    def calibration_is_what_the_ledger_says() -> None:
        since = found["since"]
        query = urllib.parse.urlencode({"since": since, "until": database_now()})
        report = ok("GET", f"/projects/{project}/insights/calibration?{query}")
        expected = ctx.sql(
            "SELECT d.selected_alias || ' ' || count(*) || ' ' "
            "|| count(*) FILTER (WHERE a.outcome = 'succeeded') FROM inference_requests r "
            "JOIN routing_decisions d ON d.request_id = r.request_id "
            "JOIN upstream_attempts a ON a.request_id = r.id AND a.ordinal = 1 "
            "AND a.alias = d.selected_alias "
            "AND a.outcome IN ('succeeded', 'failed', 'interrupted') "
            "WHERE r.project_id = CAST(:'project' AS uuid) AND r.origin = 'api' "
            "AND d.reason <> 'EXPLICIT_ALIAS' AND r.started_at >= CAST(:'since' AS timestamptz) "
            "GROUP BY d.selected_alias ORDER BY d.selected_alias",
            project=project,
            since=since,
        ).splitlines()
        got = sorted(
            f"{e['alias']} {e['requests']} {e['reliability']['succeeded']}"
            for e in report["deployments"]
        )
        expect(expected and got == expected, (got, expected))
        fast = next(e for e in report["deployments"] if e["alias"] == "mock-fast")
        # The catalog declares seconds; the mock answers in milliseconds.
        expect(fast["latency"]["consistent"] is False, fast["latency"])
        expect(fast["latency"]["median_difference_interval"]["upper"] < 0, fast["latency"])

    # --- the console --------------------------------------------------------------------------

    def the_console_shows_the_same() -> None:
        pages = {
            f"/console/policies/{canary_policy}": (
                "Canary",
                "Rolled back",
                "failed more often than allowed",
                "Earlier canaries",
                "nothing about answer quality",
            ),
            "/console/insights/observe": ("Live shadow", "No extra calls are made"),
            "/console/insights/calibration": ("mock-fast", "predicted", "interval"),
            f"/console/lab/runs/{found['run']}": (
                "Is it better?",
                "Improvement shown",
                "Cases it broke",
                "Quality priors against these cases",
            ),
            "/console/insights/requests?origin=shadow": ("live shadow call", "mock-economy"),
        }
        for path, texts in pages.items():
            text = page_text(path)
            for expected in texts:
                expect(expected in text, f"{path} lacks {expected!r}")

    for name, check in (
        ("a canary serves its share, and its arms are the ledger's rows",
         a_canary_serves_its_share_from_the_first_check),
        ("promoting a canary makes the candidate active", promoting_the_candidate_makes_it_active),
        ("a failing canary is rolled back without anybody acting",
         a_failing_candidate_is_rolled_back_by_itself),
        ("no live shadow call without an administrator's approval",
         nothing_is_called_without_an_approval),
        ("an approved sample is called, metered and compared; its content is not stored",
         an_approved_sample_is_called_and_compared),
        ("the daily limit, and a new shadow policy, stop live shadow",
         the_daily_limit_and_the_end_of_the_approval_stop_the_calls),
        ("held-out cases show the improvement with its interval and failures",
         held_out_cases_show_the_improvement_and_its_failures),
        ("calibration is what the ledger and the decisions say",
         calibration_is_what_the_ledger_says),
        ("the console shows canaries, live shadow, calibration and the comparison",
         the_console_shows_the_same),
    ):  # fmt: skip
        register(name, check)
