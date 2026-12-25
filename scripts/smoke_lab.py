"""Phase 6 smoke checks: Tenax Lab on the running services.

The done-when of SPEC.md section 19, Phase 6, against real PostgreSQL:

- a fixture benchmark runs on the Lab worker, and its report is the stored rows (counts,
  success rate, nearest-rank latency, cost split into calculated and upper bound);
- it is reproducible: a rerun on the same snapshot and seed gives the same results
  digest, and every run says how its numbers were obtained (``simulated``, ``replayed``,
  ``live measured``), in the API, the stored rows, the exports and the console;
- an evaluation run records a quality result that changes which deployments a
  quality-gated policy admits, seen through a routed request and its stored decision;
- live runs, evaluation runs and the playground go through the gateway, are metered
  and marked as Lab's in the ledger, and nothing keeps an evaluation input or a prompt;
- roles and tenants are refused (403 for a member without the permission, 404 for
  anyone outside the organization), and the console's Lab pages show the same runs.

``smoke.py`` calls ``lab_checks`` after the Insights checks and passes what Phase 3 set
up. Standard library only.
"""

from __future__ import annotations

import json
import time
import urllib.parse
from collections.abc import Callable
from dataclasses import dataclass
from decimal import Decimal
from pathlib import Path
from typing import Any

from smoke_connect import PASSWORD, Person, _text_of
from smoke_connect import World as ConnectWorld

Expect = Callable[[object, object], None]
SqlCall = Callable[..., str]
HttpCall = Callable[..., tuple[int, dict[str, str], Any]]
Register = Callable[[str, Callable[[], None]], None]

ROOT = Path(__file__).resolve().parent.parent
EVALUATION_SET = ROOT / "services" / "control_api" / "seed_data" / "evaluations"
SUPPORT_INTENTS = EVALUATION_SET / "support-intents.json"
RUN_TIMEOUT_SECONDS = 240
DONE = ("succeeded", "failed")
SEED = 20261212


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


def lab_checks(ctx: Context, people: ConnectWorld, register: Register) -> dict[str, Person]:
    """Run the Phase 6 checks; return who joined for them (``dana``, an engineer)."""
    expect = ctx.expect
    ids: dict[str, str] = {}
    runs: dict[str, dict[str, Any]] = {}
    staff: dict[str, Person] = {}
    marker = f"smoke-lab-{people.suffix}"

    def need(person: Person | None) -> Person:
        expect(person is not None, "an earlier setup step did not run")
        if person is None:  # expect() has already raised; this narrows the type
            raise RuntimeError("unreachable")
        return person

    def api(person: Person | None, method: str, path: str, body: object = None) -> Any:
        return need(person).api(method, f"{ctx.control_api}{path}", body)

    def ok(
        person: Person | None, method: str, path: str, body: object = None, *, status: int = 200
    ) -> Any:
        got, answer = api(person, method, path, body)
        expect(got == status, (method, path, got, answer))
        return answer

    def refused(
        person: Person | None, method: str, path: str, status: int, code: str, body: object = None
    ) -> None:
        got, answer = api(person, method, path, body)
        expect(got == status, (method, path, got, answer))
        expect(isinstance(answer, dict) and answer["error"]["code"] == code, (path, answer))

    def page(person: Person | None, path: str) -> tuple[int, str]:
        status, _, html = need(person).call("GET", f"{ctx.web}{path}")
        return status, _text_of(html)

    def page_text(person: Person | None, path: str) -> str:
        status, text = page(person, path)
        expect(status == 200, (path, status))
        return text

    def wait(person: Person | None, path: str) -> dict[str, Any]:
        """Poll a run until the Lab worker has finished it."""
        deadline = time.monotonic() + RUN_TIMEOUT_SECONDS
        while True:
            run: dict[str, Any] = ok(person, "GET", path)
            if run["status"] in DONE:
                return run
            expect(time.monotonic() < deadline, f"{path} still {run['status']} after the timeout")
            time.sleep(0.5)

    def benchmark(person: Person | None, body: dict[str, Any]) -> dict[str, Any]:
        queued = ok(
            person, "POST", f"/api/v1/projects/{ids['project']}/lab/benchmarks", body, status=202
        )
        expect(queued["status"] in ("queued", "running", "succeeded"), queued)
        done = wait(person, f"/api/v1/lab/benchmarks/{queued['id']}")
        expect(done["status"] == "succeeded", (done["status"], done["error_code"]))
        return done

    def measurements(run_id: str) -> set[str]:
        rows = ctx.sql(
            "SELECT DISTINCT measurement FROM benchmark_results WHERE run_id = :'rid'", rid=run_id
        )
        return set(rows.splitlines())

    def route_classify() -> tuple[int, dict[str, str], Any]:
        body = {
            "model": "tenax/classify",
            "messages": [{"role": "user", "content": "I was charged twice for one invoice."}],
            "max_tokens": 8,
        }
        return ctx.http(
            "POST",
            f"{ctx.gateway}/v1/chat/completions",
            body,
            {"Authorization": f"Bearer {ctx.dev_key}", "x-tenax-policy": "quality-gated"},
        )

    def decision_of(request_id: str) -> dict[str, Any]:
        deadline = time.monotonic() + 15
        while True:
            raw = ctx.sql(
                "SELECT candidate_snapshot::text FROM routing_decisions WHERE request_id = :'rid'",
                rid=request_id,
            )
            if raw:
                decision: dict[str, Any] = json.loads(raw)
                return decision
            expect(time.monotonic() < deadline, f"no stored decision for {request_id}")
            time.sleep(0.25)

    def reasons(decision: dict[str, Any]) -> dict[str, list[str]]:
        return {c["deployment"]: list(c.get("reasons", [])) for c in decision["candidates"]}

    # --- setup --------------------------------------------------------------------------

    def an_engineer_joins_the_seeded_organization() -> None:
        alice = need(people.alice)
        ids.update(org=people.ids["alice_org"], project=people.ids["alice_project"])
        deployments = ok(
            alice, "GET", f"/api/v1/deployments?organization_id={ids['org']}&limit=100"
        )
        by_name = {d["name"]: d["id"] for d in deployments["data"]}
        for name in ("mock-labeler", "mock-labeler-noisy"):
            expect(name in by_name, (name, sorted(by_name)))
        ids.update(labeler=by_name["mock-labeler"], noisy=by_name["mock-labeler-noisy"])
        sets = ok(alice, "GET", f"/api/v1/projects/{ids['project']}/evaluation-sets?limit=100")
        seeded = [s for s in sets["data"] if s["name"] == "support-intents"]
        expect(len(seeded) == 1 and seeded[0]["synthetic"] is True, sets["data"])
        expect(seeded[0]["items_available"] is True, seeded[0])
        ids["set"] = seeded[0]["id"]

        email = f"dana-{people.suffix}@smoke.test"
        dana_web = Person(email, PASSWORD)
        status, headers, _ = dana_web.call(
            "POST",
            f"{ctx.web}/auth/signup",
            form={"email": email, "password": PASSWORD},
            headers={"Origin": ctx.web},
        )
        expect(status == 303, (status, headers))
        dana = Person(email, PASSWORD)
        status, body = dana.api(
            "POST", f"{ctx.control_api}/api/v1/auth/login", {"email": email, "password": PASSWORD}
        )
        expect(status == 200, (status, body))
        dana.csrf = body["csrf_token"]
        member = ok(
            alice,
            "POST",
            f"/api/v1/organizations/{ids['org']}/members",
            {"email": email, "role": "engineer"},
            status=201,
        )
        expect(member["role"] == "engineer", member)
        me = ok(dana, "GET", "/api/v1/me")
        permissions = me["memberships"][0]["permissions"]
        expect("lab.run" in permissions and "lab.read" in permissions, permissions)
        expect(
            "lab.run_live" not in permissions and "evaluations.manage" not in permissions,
            permissions,
        )
        staff.update(dana=dana, dana_web=dana_web)

    # --- benchmarks ---------------------------------------------------------------------

    def a_simulated_benchmark_reports_exactly_its_rows() -> None:
        run = benchmark(
            staff["dana"],
            {
                "kind": "simulated",
                "name": f"{marker} simulated",
                "workload": {"name": "support-mix", "version": 1},
                "policies": [{"name": "balanced-support"}, {"name": "cheapest"}],
                "baselines": [{"strategy": "fastest"}, {"strategy": "fixed", "alias": "mock-fast"}],
                "seed": SEED,
                "repetitions": 2,
            },
        )
        runs["simulated"] = run
        expect(run["label"] == "simulated" and run["kind"] == "simulated", run)
        expect(run["seed"] == SEED and run["repetitions"] == 2, run)
        expect(run["results_digest"] and run["decisions_digest"], run)
        expect(run["spent_usd"] in ("0", "0.00000000") or Decimal(run["spent_usd"]) == 0, run)
        detail = ok(staff["dana"], "GET", f"/api/v1/lab/benchmarks/{run['id']}")
        report = detail["report"]
        expect(report["label"] == "simulated", report["label"])
        expect(report["workload"]["synthetic"] is True, report["workload"])
        expect(report["workload"]["name"] == "support-mix", report["workload"])
        expect(report["caveats"], "a simulated report must carry its caveats")
        expect(report["snapshot"]["digest"] == run["snapshot_digest"], report["snapshot"])
        expect(len(report["policies"]) == 4, [p["key"] for p in report["policies"]])
        for policy in report["policies"]:
            expect(policy["eligibility"] is not None, policy["key"])

        rows = ctx.sql(
            "SELECT policy_key || ' ' || count(*) || ' ' "
            "|| count(*) FILTER (WHERE outcome = 'succeeded') || ' ' "
            "|| count(*) FILTER (WHERE outcome = 'unknown') || ' ' "
            "|| coalesce((percentile_disc(0.5) WITHIN GROUP (ORDER BY latency_ms) "
            "   FILTER (WHERE outcome = 'succeeded' AND latency_ms IS NOT NULL))::text, '-') "
            "|| ' ' || coalesce((percentile_disc(0.95) WITHIN GROUP (ORDER BY latency_ms) "
            "   FILTER (WHERE outcome = 'succeeded' AND latency_ms IS NOT NULL))::text, '-') "
            "|| ' ' || coalesce(sum(cost_usd) "
            "   FILTER (WHERE outcome <> 'rejected' AND NOT cost_uncertain), 0) "
            "|| ' ' || coalesce(sum(cost_usd) "
            "   FILTER (WHERE outcome <> 'rejected' AND cost_uncertain), 0) "
            "FROM benchmark_results WHERE run_id = :'rid' GROUP BY policy_key ORDER BY policy_key",
            rid=run["id"],
        ).splitlines()
        by_key = {p["key"]: p["summary"] for p in report["policies"]}
        expect(len(rows) == len(by_key), (rows, sorted(by_key)))
        for row in rows:
            key, count, succeeded, unknown, p50, p95, calculated, upper = row.split()
            summary = by_key[key]
            expect(summary["samples"] == int(count), (key, summary["samples"], count))
            expect(summary["outcomes"]["succeeded"] == int(succeeded), (key, summary["outcomes"]))
            known = int(count) - int(unknown)
            rate = None if known == 0 else (Decimal(succeeded) / Decimal(known))
            expect(
                (summary["success_rate"] is None and rate is None)
                or abs(Decimal(summary["success_rate"]) - (rate or Decimal(0))) < Decimal("0.0001"),
                (key, summary["success_rate"], rate),
            )
            latency = summary["latency_ms"]
            expect(
                (str(latency["p50"] or "-"), str(latency["p95"] or "-")) == (p50, p95),
                (key, latency, p50, p95),
            )
            cost = summary["cost"]
            expect(Decimal(cost["calculated_usd"]) == Decimal(calculated), (key, cost, calculated))
            expect(Decimal(cost["upper_bound_usd"]) == Decimal(upper), (key, cost, upper))
        # each repetition on its own, as SPEC.md 15.2 asks (variability over repeated runs)
        per_repetition = ctx.sql(
            "SELECT policy_key || ' ' || repetition || ' ' "
            "|| coalesce((percentile_disc(0.5) WITHIN GROUP (ORDER BY latency_ms) "
            "   FILTER (WHERE outcome = 'succeeded' AND latency_ms IS NOT NULL))::text, '-') "
            "FROM benchmark_results WHERE run_id = :'rid' "
            "GROUP BY policy_key, repetition ORDER BY policy_key, repetition",
            rid=run["id"],
        ).splitlines()
        expect(len(per_repetition) == 2 * len(by_key), per_repetition)
        for line in per_repetition:
            key, repetition, p50 = line.split()
            spread = by_key[key]["repetitions"]
            expect(spread is not None and len(spread["runs"]) == 2, (key, spread))
            listed = {r["repetition"]: r for r in spread["runs"]}[int(repetition)]
            expect(str(listed["latency_ms"]["p50"] or "-") == p50, (key, repetition, listed, p50))
        expect(measurements(run["id"]) == {"simulated"}, measurements(run["id"]))
        linked = ctx.sql(
            "SELECT count(*) FROM benchmark_results "
            "WHERE run_id = :'rid' AND request_id IS NOT NULL",
            rid=run["id"],
        )
        expect(linked == "0", "a simulated row claims a request it never made")
        total = ok(staff["dana"], "GET", f"/api/v1/lab/benchmarks/{run['id']}/results?limit=1")[
            "total"
        ]
        count = ctx.sql(
            "SELECT count(*) FROM benchmark_results WHERE run_id = :'rid'", rid=run["id"]
        )
        expect(
            total == int(count) == report["sample_size"] * 4, (total, count, report["sample_size"])
        )
        audit = ctx.sql(
            "SELECT count(*) FROM audit_events WHERE event = 'lab.benchmark_requested' "
            "AND subject = :'subject'",
            subject=f"benchmark_run:{run['id']}",
        )
        expect(audit == "1", f"{audit} audit events for the run")

    def the_same_seed_gives_the_same_results() -> None:
        first = runs["simulated"]
        queued = ok(
            staff["dana"],
            "POST",
            f"/api/v1/lab/benchmarks/{first['id']}/rerun",
            {"confirm_billable": False},
            status=202,
        )
        again = wait(staff["dana"], f"/api/v1/lab/benchmarks/{queued['id']}")
        expect(again["status"] == "succeeded", again)
        expect(again["rerun_of"] == first["id"], again)
        for field in ("snapshot_digest", "results_digest", "decisions_digest", "seed"):
            expect(again[field] == first[field], (field, again[field], first[field]))
        other = benchmark(
            staff["dana"],
            {
                "kind": "simulated",
                "name": f"{marker} another seed",
                "workload": {"name": "support-mix", "version": 1},
                "policies": [{"name": "balanced-support"}, {"name": "cheapest"}],
                "baselines": [{"strategy": "fastest"}, {"strategy": "fixed", "alias": "mock-fast"}],
                "seed": SEED + 1,
                "repetitions": 2,
            },
        )
        expect(other["results_digest"] != first["results_digest"], "the seed changed nothing")

    def exports_repeat_the_label_on_every_row() -> None:
        run = runs["simulated"]
        count = int(
            ctx.sql("SELECT count(*) FROM benchmark_results WHERE run_id = :'rid'", rid=run["id"])
        )
        status, headers, text = need(staff["dana"]).call(
            "GET", f"{ctx.control_api}/api/v1/lab/benchmarks/{run['id']}/export?format=csv"
        )
        expect(status == 200 and headers["content-type"].startswith("text/csv"), (status, headers))
        lines = text.strip().splitlines()
        expect(lines[0].startswith("run_label,"), lines[0])
        expect(len(lines) == count + 1, (len(lines), count))
        expect(all(line.startswith("simulated,") for line in lines[1:]), "a row lost its label")
        status, _, raw = need(staff["dana"]).call(
            "GET", f"{ctx.control_api}/api/v1/lab/benchmarks/{run['id']}/export?format=json"
        )
        expect(status == 200, status)
        exported = json.loads(raw)
        expect(exported["run"]["kind"] == "simulated", exported["run"])
        expect(len(exported["results"]) == count, len(exported["results"]))

    def a_replay_reads_the_recorded_requests() -> None:
        window = ctx.sql(
            "SELECT to_char(n - interval '2 hours', 'YYYY-MM-DD\"T\"HH24:MI:SS\"Z\"') || '|' "
            '|| to_char(n, \'YYYY-MM-DD"T"HH24:MI:SS"Z"\') '
            # a second back, so the window cannot end in the control API's future
            "FROM (SELECT (now() - interval '1 second') AT TIME ZONE 'UTC' AS n) AS clock"
        )
        start, end = window.split("|")
        run = benchmark(
            staff["dana"],
            {
                "kind": "replayed",
                "name": f"{marker} replay",
                "window": {"start": start, "end": end},
                "policies": [{"name": "balanced-support"}, {"name": "cheapest"}],
                "seed": SEED,
            },
        )
        runs["replayed"] = run
        expect(run["label"] == "replayed" and run["sample_size"] > 0, run)
        expect(measurements(run["id"]) <= {"measured", "estimated"}, measurements(run["id"]))
        expect("measured" in measurements(run["id"]), "the recorded choice is measured")
        # every measured row is a request the gateway recorded for this project's apps
        stray = ctx.sql(
            "SELECT count(*) FROM benchmark_results b WHERE b.run_id = :'rid' "
            "AND b.measurement = 'measured' AND NOT EXISTS (SELECT 1 FROM inference_requests r "
            "WHERE r.request_id = b.request_id AND r.project_id = :'project' AND r.origin = 'api')",
            rid=run["id"],
            project=ids["project"],
        )
        expect(stray == "0", f"{stray} measured replay rows without their recorded request")
        samples = ctx.sql(
            "SELECT count(DISTINCT sample) FROM benchmark_results WHERE run_id = :'rid'",
            rid=run["id"],
        )
        expect(int(samples) == run["sample_size"], (samples, run["sample_size"]))

    # --- roles and tenants --------------------------------------------------------------

    def roles_and_tenants_are_refused() -> None:
        run = runs["simulated"]
        bob, carol, dana = people.bob, people.carol, staff["dana"]
        # a viewer may not read Lab at all
        refused(
            carol,
            "GET",
            f"/api/v1/projects/{people.ids['bob_project']}/lab/benchmarks",
            403,
            "FORBIDDEN",
        )
        # an engineer may simulate but not spend, nor change the evidence gates read
        live = {
            "kind": "live",
            "name": "not allowed",
            "workload": {"name": "intent-classification", "version": 1},
            "policies": [{"name": "quality-gated"}],
            "confirm_billable": True,
            "max_spend_usd": "0.10",
        }
        refused(
            dana,
            "POST",
            f"/api/v1/projects/{ids['project']}/lab/benchmarks",
            403,
            "FORBIDDEN",
            live,
        )
        run_body = {
            "deployment_ids": [ids["labeler"]],
            "confirm_billable": True,
            "max_spend_usd": "0.05",
        }
        refused(
            dana, "POST", f"/api/v1/evaluation-sets/{ids['set']}/runs", 403, "FORBIDDEN", run_body
        )
        refused(dana, "DELETE", f"/api/v1/evaluation-sets/{ids['set']}/items", 403, "FORBIDDEN")
        # another organization's owner is told none of it exists
        for method, path, body in (
            ("GET", f"/api/v1/lab/benchmarks/{run['id']}", None),
            ("GET", f"/api/v1/lab/benchmarks/{run['id']}/results", None),
            ("GET", f"/api/v1/lab/benchmarks/{run['id']}/export?format=csv", None),
            ("POST", f"/api/v1/lab/benchmarks/{run['id']}/rerun", {"confirm_billable": False}),
            ("GET", f"/api/v1/projects/{ids['project']}/lab/benchmarks", None),
            ("POST", f"/api/v1/projects/{ids['project']}/lab/playground",
             {"task_class": "general", "messages": [{"role": "user", "content": "Hi"}]}),
            ("GET", f"/api/v1/evaluation-sets/{ids['set']}", None),
            ("POST", f"/api/v1/evaluation-sets/{ids['set']}/runs", run_body),
            ("DELETE", f"/api/v1/evaluation-sets/{ids['set']}/items", None),
        ):  # fmt: skip
            refused(bob, method, path, 404, "NOT_FOUND", body)
        # and a live run is refused without the spending confirmation, even for the owner
        refused(
            people.alice,
            "POST",
            f"/api/v1/projects/{ids['project']}/lab/benchmarks",
            400,
            "INVALID_REQUEST",
            {**live, "confirm_billable": False},
        )

    # --- evaluation and the quality gate ------------------------------------------------

    def an_evaluation_run_changes_what_the_gate_admits() -> None:
        alice = need(people.alice)
        seed = json.loads(SUPPORT_INTENTS.read_text(encoding="utf-8"))
        before = ok(alice, "GET", f"/api/v1/evaluation-sets/{ids['set']}")
        # a new version: whatever earlier runs measured no longer counts
        current = ok(
            alice,
            "PUT",
            f"/api/v1/evaluation-sets/{ids['set']}/items",
            {"instructions": seed["instructions"], "items": seed["items"]},
        )
        expect(current["version"] == before["version"] + 1, (current["version"], before["version"]))
        expect(current["item_count"] == len(seed["items"]) and current["items_available"], current)
        ids["set_version"] = str(current["version"])

        status, _, payload = route_classify()
        expect(
            status == 422 and payload["error"]["code"] == "NO_ELIGIBLE_DEPLOYMENT",
            (status, payload),
        )
        refusal = reasons(decision_of(payload["error"]["request_id"]))
        for alias in ("mock-labeler", "mock-labeler-noisy"):
            expect(
                set(refusal[alias]) & {"QUALITY_EVALUATION_MISSING", "QUALITY_EVALUATION_STALE"},
                (alias, refusal),
            )

        queued = ok(
            alice,
            "POST",
            f"/api/v1/evaluation-sets/{ids['set']}/runs",
            {
                "deployment_ids": [ids["labeler"], ids["noisy"]],
                "confirm_billable": True,
                "max_spend_usd": "0.05",
            },
            status=202,
        )
        expect(queued["label"] == "live measured", queued)
        run = wait(alice, f"/api/v1/evaluation-runs/{queued['id']}")
        expect(run["status"] == "succeeded", (run["status"], run["error_code"]))
        runs["evaluation"] = run
        summary = {entry["alias"]: entry for entry in run["summary"]}
        items = len(seed["items"])
        labeler, noisy = summary["mock-labeler"], summary["mock-labeler-noisy"]
        expect((labeler["sample_count"], labeler["passed_count"]) == (items, items), labeler)
        expect(labeler["passed"] is True and labeler["recorded"] is True, labeler)
        expect(noisy["sample_count"] == items and noisy["passed_count"] < items, noisy)
        expect(noisy["passed"] is False and noisy["recorded"] is True, noisy)

        # the stored items, the recorded results and the ledger agree
        scored = ctx.sql(
            "SELECT i.deployment_id || ' ' || count(*) || ' ' "
            "|| count(*) FILTER (WHERE i.outcome = 'pass') || ' ' "
            "|| count(r.id) FILTER (WHERE r.origin = 'lab' AND r.project_id = i.project_id) "
            "FROM evaluation_run_items i "
            "LEFT JOIN inference_requests r ON r.request_id = i.request_id "
            "WHERE i.run_id = :'rid' GROUP BY i.deployment_id",
            rid=run["id"],
        ).splitlines()
        expected = {
            ids["labeler"]: (items, labeler["passed_count"]),
            ids["noisy"]: (items, noisy["passed_count"]),
        }
        expect(len(scored) == 2, scored)
        for line in scored:
            deployment, count, passed, in_ledger = line.split()
            expect((int(count), int(passed)) == expected[deployment], (line, expected))
            expect(int(in_ledger) == items, f"{line}: every call is a Lab request in the ledger")
        results = ctx.sql(
            "SELECT deployment_id || ' ' || sample_count || ' ' || pass_rate || ' ' "
            "|| passed || ' ' || source FROM quality_gate_results WHERE evaluation_set_id = :'sid' "
            "AND evaluation_set_version = :'version' AND run_id = :'rid' ORDER BY deployment_id",
            sid=ids["set"],
            version=ids["set_version"],
            rid=run["id"],
        ).splitlines()
        stored = {line.split()[0]: line.split()[1:] for line in results}
        expect(set(stored) == {ids["labeler"], ids["noisy"]}, results)
        expect(stored[ids["labeler"]][2:] == ["true", "lab"], stored)
        expect(stored[ids["noisy"]][2:] == ["false", "lab"], stored)
        expect(Decimal(stored[ids["labeler"]][1]) == 1, stored)
        difference = Decimal(stored[ids["noisy"]][1]) - Decimal(noisy["pass_rate"])
        expect(abs(difference) < Decimal("0.0001"), (stored, noisy))
        recorded = ctx.sql(
            "SELECT count(*) FROM audit_events WHERE event = 'lab.quality_result_recorded' "
            "AND subject = :'subject' AND metadata->>'evaluation_run_id' = :'rid'",
            subject=f"evaluation_set:{ids['set']}",
            rid=run["id"],
        )
        expect(int(recorded) >= 1, "recording a quality result writes an audit event")

        # the same request is now served, by the deployment whose result meets the bar
        status, headers, _ = route_classify()
        expect(status == 200, status)
        decision = decision_of(headers["x-tenax-request-id"])
        expect(decision["selected_deployment"] == "mock-labeler", decision["selected_deployment"])
        after = reasons(decision)
        expect(after["mock-labeler"] == [], after)
        # the noisy labeler is cheaper; only its measured quality keeps it out
        expect(after["mock-labeler-noisy"] == ["QUALITY_GATE_FAILED"], after)

    def a_live_benchmark_is_measured_through_the_gateway() -> None:
        alice = need(people.alice)
        run = benchmark(
            alice,
            {
                "kind": "live",
                "name": f"{marker} live",
                "workload": {"name": "intent-classification", "version": 1},
                "policies": [{"name": "quality-gated"}],
                "confirm_billable": True,
                "max_spend_usd": "0.10",
            },
        )
        runs["live"] = run
        expect(run["label"] == "live measured", run)
        expect(measurements(run["id"]) == {"measured"}, measurements(run["id"]))
        rows = ctx.sql(
            "SELECT count(*) || ' ' || count(r.id) || ' ' "
            "|| count(*) FILTER (WHERE b.cost_usd IS DISTINCT FROM r.cost_usd) || ' ' "
            "|| count(*) FILTER (WHERE b.served_alias = 'mock-labeler') || ' ' "
            "|| coalesce(sum(b.cost_usd), 0) "
            "FROM benchmark_results b LEFT JOIN inference_requests r "
            "ON r.request_id = b.request_id AND r.origin = 'lab' AND r.project_id = b.project_id "
            "WHERE b.run_id = :'rid'",
            rid=run["id"],
        ).split()
        count, in_ledger, cost_differs, by_labeler, spent = rows
        expect(int(count) > 0 and in_ledger == count, f"{in_ledger} of {count} rows in the ledger")
        expect(cost_differs == "0", "a live row's cost is not the ledger's")
        expect(by_labeler == count, "the quality-gated policy served every case from mock-labeler")
        expect(Decimal(run["spent_usd"]) == Decimal(spent), (run["spent_usd"], spent))
        report = ok(alice, "GET", f"/api/v1/lab/benchmarks/{run['id']}")["report"]
        # one policy, so nothing to compare it with, but its prior was checked
        comparison = report["comparison"]
        expect(comparison["policies"] == [] and comparison["calibration"], comparison)
        simulated = ok(alice, "GET", f"/api/v1/lab/benchmarks/{runs['simulated']['id']}")
        expect(simulated["report"]["comparison"] is None, "simulated answers were compared")
        quality = report["policies"][0]["summary"]["quality"]
        expect(quality is not None and quality["samples"] == int(count), quality)

    def the_playground_answers_once_and_keeps_nothing() -> None:
        answer = ok(
            staff["dana"],
            "POST",
            f"/api/v1/projects/{ids['project']}/lab/playground",
            {
                "task_class": "general",
                "alias": "mock-fast",
                "messages": [{"role": "user", "content": f"Say hello to {marker}-playground."}],
                "max_tokens": 16,
            },
        )
        expect(answer["label"] == "live measured", answer["label"])
        outcome = answer["outcome"]
        expect(outcome["status"] == "succeeded" and outcome["served_alias"] == "mock-fast", outcome)
        expect(isinstance(answer["content"], str) and answer["content"], "no answer")
        origin = ctx.sql(
            "SELECT origin FROM inference_requests WHERE request_id = :'rid'",
            rid=outcome["request_id"],
        )
        expect(origin == "lab", (outcome["request_id"], origin))

    def lab_keeps_no_inputs_or_prompts() -> None:
        seed = json.loads(SUPPORT_INTENTS.read_text(encoding="utf-8"))
        for text in (seed["items"][0]["input"], seed["instructions"], f"{marker}-playground"):
            expect(not ctx.stored_anywhere(text), f"found Lab content in the database: {text[:24]}")

    def insights_tells_lab_traffic_apart() -> None:
        alice = need(people.alice)
        since = ctx.sql(
            "SELECT to_char(min(created_at) AT TIME ZONE 'UTC', 'YYYY-MM-DD\"T\"HH24:MI:SS\"Z\"') "
            "FROM evaluation_runs WHERE id = :'rid'",
            rid=runs["evaluation"]["id"],
        )
        query = urllib.parse.urlencode({"since": since, "origin": "lab", "limit": 1})
        listed = ok(alice, "GET", f"/api/v1/organizations/{ids['org']}/requests?{query}")
        counted = ctx.sql(
            "SELECT count(*) FROM inference_requests WHERE org_id = :'org' AND origin = 'lab' "
            "AND started_at >= :'since'",
            org=ids["org"],
            since=since,
        )
        expect(listed["total"] == int(counted) and listed["total"] > 0, (listed["total"], counted))
        expect(listed["data"][0]["origin"] == "lab", listed["data"][0])

    # --- the console --------------------------------------------------------------------

    def the_console_shows_the_same_runs() -> None:
        sim, live, replay = runs["simulated"], runs["live"], runs["replayed"]
        text = page_text(people.alice_web, "/console/lab")
        for expected in (
            "Lab: benchmarks",
            sim["name"],
            live["name"],
            replay["name"],
            "Simulated",
            "Replayed",
            "Live measured",
            "support-mix",
            "synthetic",
        ):
            expect(expected in text, f"/console/lab lacks {expected!r}")  # fmt: skip
        text = page_text(people.alice_web, f"/console/lab/runs/{sim['id']}")
        for expected in (
            "Caveats",
            "Simulated",
            str(SEED),
            sim["snapshot_digest"][:12],
            "baseline: fixed mock-fast",
        ):
            expect(expected in text, f"the simulated run's page lacks {expected!r}")
        text = page_text(people.alice_web, f"/console/lab/runs/{live['id']}")
        expect("Live measured" in text and "quality-gated" in text, "the live run's page")
        status, headers, csv_text = need(people.alice_web).call(
            "GET", f"{ctx.web}/console/lab/runs/{sim['id']}/export?format=csv"
        )
        expect(status == 200 and headers["content-type"].startswith("text/csv"), (status, headers))
        expect(headers.get("content-disposition", "").startswith("attachment;"), headers)
        expect(headers.get("cache-control") == "no-store", headers)
        rows = int(
            ctx.sql("SELECT count(*) FROM benchmark_results WHERE run_id = :'rid'", rid=sim["id"])
        )
        expect(len(csv_text.strip().splitlines()) == rows + 1, "the console export is not the rows")
        text = page_text(people.alice_web, f"/console/lab/evaluations/{ids['set']}")
        for expected in ("support-intents", "meets the bar", "below the bar", "mock-labeler-noisy"):
            expect(expected in text, f"the evaluation set's page lacks {expected!r}")
        expect("charged for a plan" not in text, "an evaluation input was shown")
        text = page_text(people.alice_web, "/console/lab/playground")
        expect("Lab: playground" in text, "no playground")
        text = page_text(people.alice_web, "/console/insights/requests?origin=lab")
        expect("made by Tenax Lab" in text, "Lab's requests are not marked in the request list")

    def the_console_refuses_what_the_api_refuses() -> None:
        sim = runs["simulated"]
        text = page_text(people.carol_web, "/console/lab")
        expect("Your role does not include this" in text, "a viewer was not told")
        _, _, html = need(people.carol_web).call("GET", f"{ctx.web}/console")
        expect('href="/console/lab"' not in html, "the nav offers Lab to a viewer")
        status, text = page(people.bob_web, f"/console/lab/runs/{sim['id']}")
        expect(sim["name"] not in text and "Caveats" not in text, "Bob saw Alice's run")
        status, _, _ = need(people.bob_web).call(
            "GET", f"{ctx.web}/console/lab/runs/{sim['id']}/export?format=csv"
        )
        expect(status == 404, f"Bob's export of Alice's run answered {status}")
        # an engineer is offered simulations, not spending or the evidence gates read
        text = page_text(staff["dana_web"], "/console/lab")
        expect("Start a benchmark" in text, "an engineer is not offered a benchmark")
        expect("calls models, may be billed" not in text, "an engineer is offered a live run")
        text = page_text(staff["dana_web"], f"/console/lab/evaluations/{ids['set']}")
        for refused_text in ("Start run", "Upload version", "Delete the items"):
            expect(refused_text not in text, f"an engineer is offered {refused_text!r}")

    for name, check in (
        ("an engineer joins the seeded organization", an_engineer_joins_the_seeded_organization),
        ("a simulated benchmark's report is exactly its stored rows",
         a_simulated_benchmark_reports_exactly_its_rows),
        ("the same snapshot and seed give the same results digest; another seed does not",
         the_same_seed_gives_the_same_results),
        ("exports repeat the run's label on every row", exports_repeat_the_label_on_every_row),
        ("a replay reads the project's recorded requests, measured where they match",
         a_replay_reads_the_recorded_requests),
        ("Lab refuses roles without the permission (403) and other tenants (404)",
         roles_and_tenants_are_refused),
        ("an evaluation run's stored result changes which deployment the gate admits",
         an_evaluation_run_changes_what_the_gate_admits),
        ("a live benchmark is measured through the gateway and metered as Lab's",
         a_live_benchmark_is_measured_through_the_gateway),
        ("the playground answers once, through the gateway",
         the_playground_answers_once_and_keeps_nothing),
        ("no evaluation input, instruction or prompt is stored anywhere",
         lab_keeps_no_inputs_or_prompts),
        ("Insights tells Lab's requests apart", insights_tells_lab_traffic_apart),
        ("the console's Lab pages show the same runs, labelled", the_console_shows_the_same_runs),
        ("the console refuses what the API refuses", the_console_refuses_what_the_api_refuses),
    ):  # fmt: skip
        register(name, check)
    return staff
