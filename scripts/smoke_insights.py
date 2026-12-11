"""Phase 5 smoke checks: Insights, read back and compared with the database.

The done-when of SPEC.md section 19, Phase 5, on the running services: every
number Insights shows is traced back to the rows the gateway wrote. The checks
read the control API's Insights endpoints as the people the earlier phases set
up (the seeded owner, a second organization's owner and its viewer), and compare
each answer with the same question asked of PostgreSQL directly: request and
attempt counts, spend split into calculated and upper-bound (uncertain), exact
percentiles, the failover request's attempt waterfall and cost, the routing
decision, observe-mode agreement, what each role may see, and that neither
organization sees the other's numbers. Then the console's pages are read as each
person.

``smoke.py`` calls ``insights_checks`` after the Phase 3 and Phase 4 checks and
passes what they set up. Standard library only.
"""

from __future__ import annotations

import urllib.parse
from collections.abc import Callable
from dataclasses import dataclass
from decimal import Decimal
from typing import Any

from smoke_connect import Person, _text_of
from smoke_connect import World as ConnectWorld
from smoke_resilience import World as ResilienceWorld

Expect = Callable[[object, object], None]
SqlCall = Callable[..., str]
Register = Callable[[str, Callable[[], None]], None]

# Every query below that counts requests restricts them the way every Insights view
# does: one organization's, started inside [since, until). Values are psql variables.


@dataclass(frozen=True)
class Context:
    web: str
    control_api: str
    expect: Expect
    sql: SqlCall


def insights_checks(
    ctx: Context, people: ConnectWorld, traffic: ResilienceWorld, register: Register
) -> None:
    expect = ctx.expect
    window: dict[str, str] = {}

    def need(person: Person | None) -> Person:
        expect(person is not None, "an earlier setup step did not run")
        if person is None:  # expect() has already raised; this narrows the type
            raise RuntimeError("unreachable")
        return person

    def get(person: Person | None, path: str, **query: object) -> tuple[int, Any]:
        params = {name: str(value) for name, value in query.items() if value is not None}
        suffix = f"?{urllib.parse.urlencode(params)}" if params else ""
        return need(person).api("GET", f"{ctx.control_api}{path}{suffix}")

    def ok(person: Person | None, path: str, **query: object) -> Any:
        status, body = get(person, path, **query)
        expect(status == 200, (path, status, body))
        return body

    def org_path(org: str, view: str) -> str:
        return f"/api/v1/organizations/{org}/insights/{view}"

    def scoped(org: str) -> dict[str, str]:
        return {"org": org, "since": window["since"], "until": window["until"]}

    def page_text(person: Person | None, path: str) -> str:
        status, _, html = need(person).call("GET", f"{ctx.web}{path}")
        expect(status == 200, (path, status))
        return _text_of(html)

    # --- setup --------------------------------------------------------------------------

    def the_window_is_fixed_by_the_database_clock() -> None:
        # One [since, until) for the API and for SQL, from the database's own clock, so
        # both count exactly the same rows.
        row = ctx.sql(
            "SELECT to_char(n - interval '24 hours', 'YYYY-MM-DD\"T\"HH24:MI:SS.US\"Z\"') || '|' "
            '|| to_char(n, \'YYYY-MM-DD"T"HH24:MI:SS.US"Z"\') '
            "FROM (SELECT (now() + interval '1 second') AT TIME ZONE 'UTC' AS n) AS clock"
        )
        since, until = row.split("|")
        window.update(since=since, until=until)
        for name in ("alice_org", "bob_org", "bob_project", "alice_project"):
            expect(name in people.ids, (name, sorted(people.ids)))
        expect(traffic.failover_request_id.startswith("req_"), traffic.failover_request_id)

    # --- the owner's numbers are the database's -----------------------------------------------

    def overview_counts_match_the_rows() -> None:
        org = people.ids["alice_org"]
        o = ok(people.alice, org_path(org, "overview"), **window)
        rows = ctx.sql(
            "SELECT r.status || ' ' || count(*) FROM inference_requests r "
            "WHERE r.org_id = :'org' AND r.started_at >= :'since' "
            "AND r.started_at < :'until' "
            "GROUP BY r.status ORDER BY r.status",
            **scoped(org),
        ).splitlines()
        by_status = {line.split()[0]: int(line.split()[1]) for line in rows}
        expect(o["requests"]["total"] == sum(by_status.values()), (o["requests"], by_status))
        for status, count in by_status.items():
            expect(o["requests"]["by_status"][status] == count, (status, o["requests"]))
        expect(o["requests"]["total"] > 0, "the earlier checks sent requests")

        attempts = ctx.sql(
            "SELECT count(*) FILTER (WHERE a.outcome <> 'skipped') || ' ' "
            "|| count(*) FILTER (WHERE a.outcome = 'skipped') || ' ' "
            "|| count(*) FILTER (WHERE a.kind = 'fallback' AND a.outcome <> 'skipped') || ' ' "
            "|| count(DISTINCT a.request_id) "
            "FILTER (WHERE a.kind = 'fallback' AND a.outcome <> 'skipped') "
            "FROM upstream_attempts a JOIN inference_requests r ON r.id = a.request_id "
            "WHERE r.org_id = :'org' AND r.started_at >= :'since' "
            "AND r.started_at < :'until'",
            **scoped(org),
        ).split()
        sent, skipped, fallbacks, with_fallback = (int(value) for value in attempts)
        a = o["attempts"]
        expect(
            (a["sent"], a["skipped"], a["fallbacks"], a["requests_with_fallback"])
            == (sent, skipped, fallbacks, with_fallback),
            (a, attempts),
        )
        expect(with_fallback >= 1, "the failover request fell back")
        expect(a["skipped_by_reason"], "the open circuit's skips are counted by reason")

    def spend_is_the_sum_of_cost_records_with_uncertainty_kept_apart() -> None:
        org = people.ids["alice_org"]
        o = ok(people.alice, org_path(org, "overview"), **window)
        row = ctx.sql(
            "SELECT coalesce(sum(c.amount_usd) FILTER (WHERE NOT c.uncertain), 0) || ' ' "
            "|| coalesce(sum(c.amount_usd) FILTER (WHERE c.uncertain), 0) || ' ' "
            "|| count(c.id) || ' ' || count(c.id) FILTER (WHERE c.uncertain) "
            "FROM upstream_attempts a JOIN inference_requests r ON r.id = a.request_id "
            "JOIN cost_observations c ON c.attempt_id = a.id "
            "WHERE r.org_id = :'org' AND r.started_at >= :'since' "
            "AND r.started_at < :'until' AND a.outcome <> 'skipped'",
            **scoped(org),
        ).split()
        calculated, upper, costed, uncertain = row
        spend = o["spend"]
        expect(Decimal(spend["calculated_usd"]) == Decimal(calculated), (spend, row))
        expect(Decimal(spend["upper_bound_usd"]) == Decimal(upper), (spend, row))
        expect(Decimal(spend["total_usd"]) == Decimal(calculated) + Decimal(upper), (spend, row))
        expect(spend["attempts_costed"] == int(costed), (spend, row))
        expect(spend["attempts_uncertain"] == int(uncertain), (spend, row))
        # the budget check's streams reported no usage: their upper bound is uncertain
        expect(int(uncertain) >= 1, "expected upper-bound (uncertain) spend in the window")
        codes = {alert["code"] for alert in o["alerts"]}
        expect("UNCERTAIN_SPEND" in codes, o["alerts"])

    def percentiles_are_exact_nearest_rank() -> None:
        org = people.ids["alice_org"]
        o = ok(people.alice, org_path(org, "overview"), **window)
        row = ctx.sql(
            "SELECT count(*) || ' ' "
            "|| percentile_disc(0.5) WITHIN GROUP (ORDER BY r.duration_ms) || ' ' "
            "|| percentile_disc(0.95) WITHIN GROUP (ORDER BY r.duration_ms) "
            "FROM inference_requests r WHERE r.org_id = :'org' AND r.started_at >= :'since' "
            "AND r.started_at < :'until' "
            "AND r.status = 'succeeded' AND r.duration_ms IS NOT NULL",
            **scoped(org),
        ).split()
        stat = o["latency"]["request_duration"]
        expect([str(stat["samples"]), str(stat["p50_ms"]), str(stat["p95_ms"])] == row, (stat, row))
        expect(stat["provenance"] == "measured", stat)

    def usage_and_latency_add_up_to_the_overview() -> None:
        org = people.ids["alice_org"]
        o = ok(people.alice, org_path(org, "overview"), **window)
        by_model = ok(people.alice, org_path(org, "usage"), group_by="model", limit=100, **window)
        expect(by_model["total"] == len(by_model["data"]), by_model["total"])
        expect(
            sum(Decimal(g["spend"]["total_usd"]) for g in by_model["data"])
            == Decimal(o["spend"]["total_usd"]),
            "usage by deployment does not add up to the overview's spend",
        )
        expect(
            sum(g["attempts"] for g in by_model["data"]) == o["attempts"]["sent"],
            "usage by deployment does not count every call",
        )
        expect(
            Decimal(by_model["totals"]["spend"]["total_usd"]) == Decimal(o["spend"]["total_usd"]),
            by_model["totals"],
        )
        deployments = ctx.sql(
            "SELECT count(DISTINCT coalesce(a.deployment_id::text, 'none')) "
            "FROM upstream_attempts a JOIN inference_requests r ON r.id = a.request_id "
            "WHERE r.org_id = :'org' AND r.started_at >= :'since' "
            "AND r.started_at < :'until' AND a.outcome <> 'skipped'",
            **scoped(org),
        )
        expect(len(by_model["data"]) == int(deployments), (len(by_model["data"]), deployments))
        by_project = ok(people.alice, org_path(org, "usage"), group_by="project", **window)
        expect(sum(g["requests"] for g in by_project["data"]) == o["requests"]["total"], by_project)

        latency = ok(people.alice, org_path(org, "latency"), **window)
        expect(latency["bucket"] == "hour", latency["bucket"])
        expect(len(latency["series"]) in (24, 25), len(latency["series"]))  # every hour, empty too
        expect(sum(p["requests"] for p in latency["series"]) == o["requests"]["total"], "series")
        expect(
            sum(p["with_fallback"] for p in latency["series"])
            == o["attempts"]["requests_with_fallback"],
            "fallbacks per bucket",
        )
        expect(
            sum(d["sent"] for d in latency["deployments"]) == o["attempts"]["sent"],
            "calls per deployment",
        )
        expect(
            sum(d["skipped"] for d in latency["deployments"]) == o["attempts"]["skipped"],
            "skips per deployment",
        )

    # --- one request, end to end -----------------------------------------------------------

    def the_failover_trace_is_the_recorded_waterfall() -> None:
        rid = traffic.failover_request_id
        trace = ok(people.alice, f"/api/v1/requests/{rid}")
        waterfall = [
            f"{a['ordinal']} {a['kind']} {a['outcome']} {a['alias']} {a['usage_status']}"
            for a in trace["attempts"]
        ]
        expect(
            waterfall
            == [
                "1 initial failed mock-503 none",
                "2 fallback failed mock-claude-overloaded none",
                "3 fallback succeeded mock-claude reported",
            ],
            waterfall,
        )
        rows = ctx.sql(
            "SELECT a.ordinal || ' ' || a.kind || ' ' || a.outcome || ' ' || a.alias || ' ' "
            "|| a.usage_status || ' ' || coalesce(a.error_type, '-') || ' ' "
            "|| coalesce(a.first_byte_ms::text, '-') || ' ' || coalesce(a.duration_ms::text, '-') "
            "|| ' ' || coalesce(c.amount_usd::text, '-') || ' ' || coalesce(c.source, '-') "
            "FROM upstream_attempts a JOIN inference_requests r ON r.id = a.request_id "
            "LEFT JOIN cost_observations c ON c.attempt_id = a.id "
            "WHERE r.request_id = :'rid' ORDER BY a.ordinal",
            rid=rid,
        ).splitlines()
        for attempt, row in zip(trace["attempts"], rows, strict=True):
            # ordinal, kind, outcome, alias and usage status were compared above
            error, first_byte, duration, amount, source = row.split()[5:]
            expect(
                (attempt["error_type"] or "-", attempt["first_byte_ms"], attempt["duration_ms"])
                == (
                    error,
                    None if first_byte == "-" else int(first_byte),
                    None if duration == "-" else int(duration),
                ),
                (attempt, row),
            )
            cost = attempt["cost"]
            if amount == "-":
                expect(cost is None, (attempt, row))
            else:
                expect(Decimal(cost["amount_usd"]) == Decimal(amount), (cost, row))
                expect(cost["source"] == source and cost["uncertain"] is False, (cost, row))
                expect(cost["rate_card"] is not None, cost)
        request = trace["request"]
        summary = ctx.sql(
            "SELECT id || ' ' || status || ' ' || served_alias || ' ' || cost_usd || ' ' "
            "|| cost_uncertain FROM inference_requests WHERE request_id = :'rid'",
            rid=rid,
        ).split()
        # the row's id is the routing decision's id; the API shows it as the gateway does
        route_uuid = summary[0]
        expect(request["route_id"] == "rt_" + route_uuid.replace("-", ""), (request, summary))
        expect([request["status"], request["served_alias"]] == summary[1:3], (request, summary))
        expect(Decimal(request["cost_usd"]) == Decimal(summary[3]), (request, summary))
        expect(request["cost_uncertain"] is (summary[4] == "true"), (request, summary))
        expect((request["attempts_sent"], request["fallbacks"]) == (3, 2), request)
        expect(trace["spend_visible"] and trace["keys_visible"], trace)

        decision = trace["decision"]
        expect(decision is not None, "the failover request's decision was not recorded")
        stored = ctx.sql(
            "SELECT strategy || ' ' || coalesce(selected_alias, '-') || ' ' || reason "
            "FROM routing_decisions WHERE id = :'id'",
            id=route_uuid,
        ).split()
        expect(
            [decision["strategy"], decision["selected_alias"] or "-", decision["selection_reason"]]
            == stored,
            (decision, stored),
        )
        expect(decision["ranking"][:1] == ["mock-503"], decision["ranking"])
        # the sub-resources answer the same
        attempts = ok(people.alice, f"/api/v1/requests/{rid}/attempts")
        expect(attempts["data"] == trace["attempts"], "the attempts endpoint disagrees")
        view = ok(people.alice, f"/api/v1/requests/{rid}/decision")
        expect(view["recorded"] is True and view["decision"] == decision, view)

    def the_request_list_finds_the_failover_request() -> None:
        org = people.ids["alice_org"]
        rid = traffic.failover_request_id
        listing = ok(
            people.alice,
            f"/api/v1/organizations/{org}/requests",
            request_id=rid,
            **window,
        )
        expect(listing["total"] == 1 and listing["data"][0]["request_id"] == rid, listing)
        fell_back = ok(
            people.alice,
            f"/api/v1/organizations/{org}/requests",
            has_fallback="true",
            limit=100,
            **window,
        )
        expect(
            rid in {item["request_id"] for item in fell_back["data"]}, "not in the fallback list"
        )
        expect(all(item["fallbacks"] > 0 for item in fell_back["data"]), fell_back)
        count = ctx.sql(
            "SELECT count(DISTINCT a.request_id) FROM upstream_attempts a "
            "JOIN inference_requests r ON r.id = a.request_id "
            "WHERE r.org_id = :'org' AND r.started_at >= :'since' "
            "AND r.started_at < :'until' AND a.kind = 'fallback' AND a.outcome <> 'skipped'",
            **scoped(org),
        )
        expect(fell_back["total"] == int(count), (fell_back["total"], count))

    def observe_mode_counts_the_shadow_decisions() -> None:
        project = people.ids["alice_project"]
        report = ok(people.alice, f"/api/v1/projects/{project}/insights/observe-mode", **window)
        row = ctx.sql(
            "SELECT count(*) || ' ' || count(*) FILTER (WHERE served_alias = would_select_alias) "
            "FROM shadow_decisions WHERE project_id = CAST(:'project' AS uuid) "
            "AND created_at >= CAST(:'since' AS timestamptz) "
            "AND created_at < CAST(:'until' AS timestamptz)",
            project=project,
            **window,
        ).split()
        expect(
            [report["shadow_decisions"], report["agreed"]] == [int(v) for v in row], (report, row)
        )
        expect(report["shadow_decisions"] >= 1, "the Phase 2 check recorded a shadow decision")
        estimates = report["estimates"]
        expect(estimates is not None and estimates["provenance"] == "estimated", estimates)
        expect("not measured savings" in estimates["methodology"], estimates["methodology"])

    # --- tenancy and roles -----------------------------------------------------------------

    def neither_organization_sees_the_others_numbers() -> None:
        alice_org, bob_org = people.ids["alice_org"], people.ids["bob_org"]
        rid = traffic.failover_request_id
        for path in (
            org_path(alice_org, "overview"),
            org_path(alice_org, "usage"),
            org_path(alice_org, "latency"),
            f"/api/v1/organizations/{alice_org}/requests",
            f"/api/v1/requests/{rid}",
            f"/api/v1/requests/{rid}/attempts",
            f"/api/v1/requests/{rid}/decision",
            f"/api/v1/projects/{people.ids['alice_project']}/insights/observe-mode",
        ):
            status, body = get(people.bob, path)
            expect(status == 404 and body["error"]["code"] == "NOT_FOUND", (path, status, body))
        # Bob's own overview counts his organization's requests and nothing else
        o = ok(people.bob, org_path(bob_org, "overview"), **window)
        own = ctx.sql(
            "SELECT count(*) FROM inference_requests r WHERE r.org_id = :'org' "
            "AND r.started_at >= :'since' AND r.started_at < :'until'",
            **scoped(bob_org),
        )
        expect(o["requests"]["total"] == int(own) and int(own) >= 1, (o["requests"], own))
        aliases = {served["alias"] for served in o["served_by"]}
        expect("bob-model" in aliases, aliases)
        expect(aliases.isdisjoint({"mock-fast", "mock-503", "mock-claude", "local"}), aliases)
        # a project filter naming another organization's project is a 404, not an empty answer
        status, body = get(
            people.bob, org_path(bob_org, "overview"), project_id=people.ids["alice_project"]
        )
        expect(status == 404, (status, body))
        # and Alice cannot read one of Bob's requests
        bob_request = ctx.sql(
            "SELECT request_id FROM inference_requests WHERE org_id = CAST(:'org' AS uuid) "
            "ORDER BY started_at DESC LIMIT 1",
            org=bob_org,
        )
        status, body = get(people.alice, f"/api/v1/requests/{bob_request}")
        expect(status == 404, (status, body))

    def a_viewer_sees_traffic_but_not_spend_or_traces() -> None:
        bob_org, project = people.ids["bob_org"], people.ids["bob_project"]
        o = ok(people.carol, org_path(bob_org, "overview"), **window)
        expect(o["spend"] is None and o["tokens"] is None, o)
        expect(o["requests"]["total"] >= 1, o["requests"])
        report = ok(people.carol, f"/api/v1/projects/{project}/insights/observe-mode")
        expect(report["estimates"] is None, report)
        bob_request = ctx.sql(
            "SELECT request_id FROM inference_requests WHERE org_id = CAST(:'org' AS uuid) "
            "ORDER BY started_at DESC LIMIT 1",
            org=bob_org,
        )
        for path in (
            org_path(bob_org, "usage"),
            f"/api/v1/organizations/{bob_org}/requests",
            f"/api/v1/requests/{bob_request}",
        ):
            status, body = get(people.carol, path)
            expect(status == 403 and body["error"]["code"] == "FORBIDDEN", (path, status, body))

    # --- the console -------------------------------------------------------------------------

    def the_console_shows_insights_from_the_records() -> None:
        rid = traffic.failover_request_id
        text = page_text(people.alice_web, "/console/insights")
        for expected in (
            "Traffic and latency",
            "Requests over time",
            "mock-claude",
            "Show as a table",
        ):
            expect(expected in text, ("traffic page", expected))
        text = page_text(people.alice_web, "/console/insights/usage?group_by=model")
        expect("Usage and cost" in text and "uncertain" in text, "upper-bound spend unlabelled")
        text = page_text(people.alice_web, f"/console/insights/requests?request_id={rid}")
        expect(rid[:16] in text, "the request list does not show the failover request")
        text = page_text(people.alice_web, f"/console/insights/requests/{rid}")
        for expected in (
            "mock-503",
            "mock-claude-overloaded",
            "Fallback",
            "Calculated from reported usage",
            "Decision margin",
            "no prompt or response content is stored",
        ):
            expect(expected in text, ("trace page", expected))
        text = page_text(people.alice_web, "/console/insights/observe")
        expect("not measured savings" in text.lower(), "observe mode does not label estimates")
        text = page_text(people.alice_web, "/console")
        expect("Last 24 hours" in text, "the overview does not lead with traffic")

    def each_console_shows_only_its_own_traffic() -> None:
        rid = traffic.failover_request_id
        for path in ("/console/insights", "/console/insights/requests", "/console/insights/usage"):
            text = page_text(people.bob_web, path)
            for foreign in ("mock-503", "mock-claude", "mock-fast", rid[:16]):
                expect(foreign not in text, (path, foreign))
        _, _, html = need(people.bob_web).call("GET", f"{ctx.web}/console/insights/requests/{rid}")
        expect("mock-claude-overloaded" not in _text_of(html), "Bob saw Alice's trace")
        # a viewer is offered traffic, not spend or traces, and is told so if they go there
        status, _, html = need(people.carol_web).call("GET", f"{ctx.web}/console")
        expect(status == 200, status)
        expect('href="/console/insights"' in html, "a viewer should see Traffic and latency")
        for refused in ("/console/insights/requests", "/console/insights/usage"):
            expect(f'href="{refused}"' not in html, f"the nav offers {refused}")
        text = page_text(people.carol_web, "/console/insights/usage")
        expect("Your role does not include this" in text, "no permission notice on spend")

    register(
        "Insights and SQL read the same window, from the database clock",
        the_window_is_fixed_by_the_database_clock,
    )
    register(
        "the overview's request and attempt counts are the rows the gateway wrote",
        overview_counts_match_the_rows,
    )
    register(
        "spend is the sum of cost records, with upper-bound spend kept apart as uncertain",
        spend_is_the_sum_of_cost_records_with_uncertainty_kept_apart,
    )
    register(
        "latency percentiles are exact nearest-rank, as PostgreSQL computes them",
        percentiles_are_exact_nearest_rank,
    )
    register(
        "usage by deployment and latency per hour add up to the overview",
        usage_and_latency_add_up_to_the_overview,
    )
    register(
        "the failover request's trace is its recorded attempt waterfall, cost and decision",
        the_failover_trace_is_the_recorded_waterfall,
    )
    register(
        "the request list finds a request by id and filters those that fell back",
        the_request_list_finds_the_failover_request,
    )
    register(
        "observe mode counts the recorded shadow decisions and labels estimates as estimates",
        observe_mode_counts_the_shadow_decisions,
    )
    register(
        "neither organization can read the other's Insights, requests or traces",
        neither_organization_sees_the_others_numbers,
    )
    register(
        "a viewer sees traffic but not spend or traces",
        a_viewer_sees_traffic_but_not_spend_or_traces,
    )
    register(
        "the console's Insights pages show the recorded traffic, uncertain spend labelled",
        the_console_shows_insights_from_the_records,
    )
    register(
        "each console shows only its own organization's traffic; a viewer is not offered spend",
        each_console_shows_only_its_own_traffic,
    )
