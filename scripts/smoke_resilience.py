"""Phase 4 smoke checks: resilience and governed spend, against the real stack.

The done-when of SPEC.md section 19, Phase 4, on the running services: a second
native provider (the mock upstream's Anthropic-style Messages endpoint, through
the gateway's Anthropic adapter); fallback across providers before the first
byte; a circuit breaker that takes a failing deployment out of routing; key rate
and concurrency limits; budgets whose reservations hold under concurrent
requests in real PostgreSQL; every request and attempt recorded with its cost;
and a gateway that refuses governed traffic while Redis is down instead of
serving it unlimited.

``smoke.py`` calls ``resilience_checks`` and supplies what it already has.
Standard library only.
"""

from __future__ import annotations

import json
import threading
import time
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from decimal import Decimal
from typing import Any

from smoke_connect import Person

Expect = Callable[[object, object], None]
HttpCall = Callable[..., tuple[int, dict[str, str], Any]]
StreamCall = Callable[..., tuple[int, dict[str, str], list[str], Any]]
SqlCall = Callable[..., str]
Register = Callable[[str, Callable[[], None]], None]

FIXED_CONTENT = "This is a deterministic response from mock-llm."
MESSAGES = [{"role": "user", "content": "Say hello."}]


@dataclass(frozen=True)
class Context:
    control_api: str
    gateway: str
    dev_key: str
    admin_email: str
    admin_password: str
    expect: Expect
    http: HttpCall
    post_stream: StreamCall
    sql: SqlCall
    # Stops or starts one Compose service; returns whether docker said it worked.
    service: Callable[[str, str], bool]


@dataclass
class World:
    admin: Person | None = None
    project_id: str = ""
    failover_request_id: str = ""
    seen: list[str] = field(default_factory=list)


def _plain(amount: Decimal) -> str:
    """A decimal as the API takes it: never `1E-7`."""
    return format(amount, "f")


def _content(events: list[str]) -> str:
    parts: list[str] = []
    for event in events:
        if event == "[DONE]":
            continue
        for choice in json.loads(event).get("choices", []):
            parts.append(choice.get("delta", {}).get("content") or "")
    return "".join(parts)


def resilience_checks(ctx: Context, register: Register) -> World:
    """Run the Phase 4 checks; return what they recorded (the failover request), for later."""
    world = World()
    expect = ctx.expect
    chat = f"{ctx.gateway}/v1/chat/completions"
    dev_auth = {"Authorization": f"Bearer {ctx.dev_key}"}

    def body(model: str, **extra: Any) -> dict[str, Any]:
        return {"model": model, "messages": MESSAGES, **extra}

    def admin() -> Person:
        expect(world.admin is not None, "the sign-in step did not run")
        if world.admin is None:  # expect() has already raised; this narrows the type
            raise RuntimeError("unreachable")
        return world.admin

    def api(method: str, path: str, payload: object | None = None) -> tuple[int, Any]:
        return admin().api(method, f"{ctx.control_api}{path}", payload)

    def eventually(query: str, until: Callable[[str], bool], **variables: str) -> str:
        deadline = time.monotonic() + 15
        last = ""
        while time.monotonic() < deadline:
            last = ctx.sql(query, **variables)
            if until(last):
                return last
            time.sleep(0.25)
        expect(False, f"no result in 15s; last answer: {last!r}")
        return last

    def reasons_for(request_id: str, alias: str) -> list[str]:
        raw = eventually(
            "SELECT candidate_snapshot::text FROM routing_decisions WHERE request_id = :'rid'",
            bool,
            rid=request_id,
        )
        for candidate in json.loads(raw)["candidates"]:
            if candidate["deployment"] == alias:
                return list(candidate.get("reasons", []))
        return []

    # --- setup --------------------------------------------------------------------------

    def the_owner_signs_in() -> None:
        person = Person(ctx.admin_email, ctx.admin_password)
        status, signed_in = person.api(
            "POST",
            f"{ctx.control_api}/api/v1/auth/login",
            {"email": ctx.admin_email, "password": ctx.admin_password},
        )
        expect(status == 200, (status, signed_in))
        person.csrf = signed_in["csrf_token"]
        world.admin = person
        world.project_id = ctx.sql(
            "SELECT project_id FROM virtual_api_keys WHERE key_prefix = :'prefix'",
            prefix=ctx.dev_key[:12],
        )
        expect(len(world.project_id) == 36, world.project_id)

    # --- a second native provider -------------------------------------------------------

    def a_native_anthropic_deployment_serves_requests() -> None:
        status, headers, payload = ctx.http("POST", chat, body("mock-claude"), dev_auth)
        expect(status == 200, (status, payload))
        expect(headers["x-tenax-model"] == "mock-claude", headers)
        expect(payload["object"] == "chat.completion", payload)
        expect(payload["choices"][0]["message"]["content"] == FIXED_CONTENT, payload)
        expect(payload["usage"]["total_tokens"] > 0, payload)
        status, _, events, _ = ctx.post_stream(
            chat,
            body("mock-claude", stream=True, stream_options={"include_usage": True}),
            dev_auth,
        )
        expect(status == 200, status)
        expect(events[-1] == "[DONE]", events[-3:])
        expect(_content(events) == FIXED_CONTENT, _content(events))
        expect("usage" in json.loads(events[-2]), events[-2])

    # --- fallback, and what is recorded ----------------------------------------------------

    def failures_before_the_first_byte_fall_back_across_providers() -> None:
        policy = {**dev_auth, "x-tenax-policy": "failover"}
        status, headers, payload = ctx.http("POST", chat, body("tenax/auto"), policy)
        expect(status == 200, (status, payload))
        expect(headers["x-tenax-model"] == "mock-claude", headers)
        world.failover_request_id = headers["x-tenax-request-id"]
        # streamed: the failures happen before the first chunk, so the stream is whole
        status, headers, events, _ = ctx.post_stream(chat, body("tenax/auto", stream=True), policy)
        expect(status == 200, status)
        expect(headers["x-tenax-model"] == "mock-claude", headers)
        expect(events[-1] == "[DONE]" and _content(events) == FIXED_CONTENT, events[-3:])

    def every_attempt_is_recorded_with_its_cost() -> None:
        rid = world.failover_request_id
        expect(rid.startswith("req_"), rid)
        attempts = ctx.sql(
            "SELECT a.ordinal || ' ' || a.kind || ' ' || a.outcome || ' ' || a.alias "
            "|| ' ' || a.usage_status "
            "FROM upstream_attempts a JOIN inference_requests r ON r.id = a.request_id "
            "WHERE r.request_id = :'rid' ORDER BY a.ordinal",
            rid=rid,
        ).splitlines()
        expect(
            attempts
            == [
                "1 initial failed mock-503 none",
                "2 fallback failed mock-claude-overloaded none",
                "3 fallback succeeded mock-claude reported",
            ],
            attempts,
        )
        row = ctx.sql(
            "SELECT status, attempt_count, served_alias, cost_uncertain, cost_usd > 0 "
            "FROM inference_requests WHERE request_id = :'rid'",
            rid=rid,
        )
        expect(row == "succeeded|3|mock-claude|f|t", row)
        cost = ctx.sql(
            "SELECT c.source || ' ' || c.uncertain FROM cost_observations c "
            "JOIN upstream_attempts a ON a.id = c.attempt_id "
            "JOIN inference_requests r ON r.id = a.request_id WHERE r.request_id = :'rid'",
            rid=rid,
        )
        expect(cost == "calculated_from_reported_usage false", cost)

    def an_open_circuit_takes_a_failing_deployment_out_of_routing() -> None:
        # mock-503 fails every call; enough failures in the window open its circuit,
        # after which the router leaves it out instead of calling it.
        for _ in range(8):
            status, headers, payload = ctx.http("POST", chat, body("mock-503"), dev_auth)
            expect(status == 503, (status, payload))
            expect(payload["error"]["retryable"] is True, payload)
            if "CIRCUIT_OPEN" in reasons_for(headers["x-tenax-request-id"], "mock-503"):
                expect(0 < int(headers["retry-after"]) <= 30, headers)
                attempts = ctx.sql(
                    "SELECT count(*) FROM upstream_attempts a JOIN inference_requests r "
                    "ON r.id = a.request_id WHERE r.request_id = :'rid'",
                    rid=headers["x-tenax-request-id"],
                )
                expect(attempts == "0", attempts)  # refused without calling it
                return
        expect(False, "the circuit never opened")

    # --- key limits -----------------------------------------------------------------------

    def key_limits_are_enforced_across_the_gateway() -> None:
        keys = f"/api/v1/projects/{world.project_id}/keys"
        status, created = api("POST", keys, {"name": "smoke-limits"})
        expect(status == 201, (status, created))
        auth = {"Authorization": f"Bearer {created['secret']}"}
        try:
            status, limited = api(
                "PUT",
                f"{keys}/{created['id']}/limits",
                {"rate_limit_rpm": 2, "rate_limit_tpm": None, "max_concurrent_requests": 1},
            )
            expect(status == 200 and limited["limits"]["rate_limit_rpm"] == 2, limited)

            # one request at a time: a second while a stream is open is refused
            held: list[str] = []

            def hold_a_stream() -> None:
                _, headers, _, _ = ctx.post_stream(
                    chat, body("mock-stream-slow", stream=True), auth, stop_after=8
                )
                held.append(headers.get("x-tenax-request-id", ""))

            holder = threading.Thread(target=hold_a_stream)
            holder.start()
            time.sleep(0.8)
            status, headers, payload = ctx.http("POST", chat, body("mock-fast"), auth)
            holder.join()
            expect(status == 429 and payload["error"]["code"] == "RATE_LIMITED", payload)
            expect("in progress" in payload["error"]["message"], payload)
            # the stream's slot is given back once the gateway sees the client leave
            expect(held and held[0].startswith("req_"), held)
            eventually(
                "SELECT status FROM inference_requests WHERE request_id = :'rid'",
                lambda answer: answer not in ("", "in_progress"),
                rid=held[0],
            )
            time.sleep(0.5)

            # two requests a minute: the stream was one, this is two, the next is over
            status, _, payload = ctx.http("POST", chat, body("mock-fast"), auth)
            expect(status == 200, (status, payload))
            status, headers, payload = ctx.http("POST", chat, body("mock-fast"), auth)
            expect(status == 429 and payload["error"]["code"] == "RATE_LIMITED", payload)
            expect(payload["error"]["retryable"] is True, payload)
            expect(0 < int(headers["retry-after"]) <= 60, headers)
            # the development key has no limits and is not affected
            status, _, _ = ctx.http("POST", chat, body("mock-fast"), dev_auth)
            expect(status == 200, status)
        finally:
            api("DELETE", f"{keys}/{created['id']}")

    # --- budgets --------------------------------------------------------------------------

    def budgets(path: str = "") -> str:
        return f"/api/v1/projects/{world.project_id}/budgets{path}"

    def spend_is_settled_into_the_budget() -> None:
        status, budget = api("POST", budgets(), {"period": "daily", "limit_usd": "5"})
        expect(status == 201, (status, budget))
        try:
            before = Decimal(budget["current"]["spent_usd"])
            status, _, _ = ctx.http("POST", chat, body("mock-fast"), dev_auth)
            expect(status == 200, status)
            _, listed = api("GET", budgets())
            current = listed["data"][0]["current"]
            expect(Decimal(current["spent_usd"]) > before, (before, current))
            expect(current["reserved_usd"] == "0", current)  # settled, nothing left held
            # an exhausted hard budget refuses before any provider is called
            spent = Decimal(current["spent_usd"])
            status, _ = api("PATCH", budgets(f"/{budget['id']}"), {"limit_usd": _plain(spent)})
            expect(status == 200, status)
            status, headers, payload = ctx.http("POST", chat, body("mock-fast"), dev_auth)
            expect(status == 429 and payload["error"]["code"] == "BUDGET_EXCEEDED", payload)
            expect(payload["error"]["retryable"] is False, payload)
            calls = ctx.sql(
                "SELECT count(*) FROM upstream_attempts a JOIN inference_requests r "
                "ON r.id = a.request_id WHERE r.request_id = :'rid' AND a.outcome <> 'skipped'",
                rid=headers["x-tenax-request-id"],
            )
            expect(calls == "0", calls)
        finally:
            api("DELETE", budgets(f"/{budget['id']}"))
        status, _, _ = ctx.http("POST", chat, body("mock-fast"), dev_auth)
        expect(status == 200, status)  # deleted: spend is not limited any more

    def concurrent_requests_cannot_overspend_a_budget() -> None:
        status, budget = api("POST", budgets(), {"period": "daily", "limit_usd": "5"})
        expect(status == 201, (status, budget))
        try:
            # Room for two reservations: each of these streams may cost up to about
            # $0.0004 (1000 output tokens at $0.40 a million), and reports no usage, so
            # each is charged that upper bound.
            limit = Decimal(budget["current"]["spent_usd"]) + Decimal("0.001")
            status, _ = api("PATCH", budgets(f"/{budget['id']}"), {"limit_usd": _plain(limit)})
            expect(status == 200, status)
            request = body("mock-stream-slow", stream=True, max_tokens=1000)

            def one(_index: int) -> tuple[int, Any]:
                answer = ctx.post_stream(chat, request, dev_auth, stop_after=3)
                return answer[0], answer[3]

            with ThreadPoolExecutor(max_workers=8) as pool:
                outcomes = list(pool.map(one, range(8)))
            served = [s for s, _ in outcomes if s == 200]
            refused = [p for s, p in outcomes if s == 429]
            expect(len(served) + len(refused) == 8, outcomes)
            expect(1 <= len(served) <= 2, outcomes)
            expect(all(p["error"]["code"] == "BUDGET_EXCEEDED" for p in refused), refused)
            # once the streams are settled, nothing is held and the limit was never passed
            row = eventually(
                "SELECT p.spent_usd || ' ' || p.reserved_usd FROM budget_periods p "
                "WHERE p.budget_id = :'bid'",
                lambda answer: answer != "" and Decimal(answer.split()[1]) == 0,
                bid=budget["id"],
            )
            spent = Decimal(row.split()[0])
            expect(spent <= limit, (spent, limit))
            held = ctx.sql(
                "SELECT count(*) FROM budget_reservations r JOIN inference_requests q "
                "ON q.id = r.request_id WHERE q.project_id = :'pid' AND r.state = 'reserved'",
                pid=world.project_id,
            )
            expect(held == "0", held)
        finally:
            api("DELETE", budgets(f"/{budget['id']}"))

    def every_budget_of_a_project_is_charged_or_none() -> None:
        # The soft one is always over its limit, which is reported and never refuses.
        made = {}
        for period, limit, mode in (("daily", "5", "hard"), ("monthly", "0.000001", "soft")):
            status, budget = api(
                "POST", budgets(), {"period": period, "limit_usd": limit, "limit_mode": mode}
            )
            expect(status == 201, (status, budget))
            made[period] = budget

        def counters() -> dict[str, tuple[Decimal, Decimal]]:
            _, listed = api("GET", budgets())
            return {
                each["period"]: (
                    Decimal(each["current"]["spent_usd"]),
                    Decimal(each["current"]["reserved_usd"]),
                )
                for each in listed["data"]
            }

        def ask(_index: int) -> int:
            return ctx.http("POST", chat, body("mock-fast"), dev_auth)[0]

        try:
            ask(0)  # a period's first reservation opens its counter
            before = counters()
            with ThreadPoolExecutor(max_workers=8) as pool:
                expect(set(pool.map(ask, range(24))) == {200}, "a request was refused")
            after = counters()
            gained = {period: after[period][0] - before[period][0] for period in made}
            expect(gained["daily"] == gained["monthly"] > 0, (before, after))
            expect(all(held == 0 for _, held in after.values()), after)
            # no room in one of them: nothing is held on the other either
            monthly = budgets(f"/{made['monthly']['id']}")
            status, _ = api("PATCH", monthly, {"limit_mode": "hard"})
            expect(status == 200, status)
            expect(ask(0) == 429, "an exhausted monthly budget did not refuse")
            expect(counters() == after, (after, counters()))
        finally:
            for budget in made.values():
                api("DELETE", budgets(f"/{budget['id']}"))

    # --- coordination outage ---------------------------------------------------------------

    def without_redis_governed_requests_are_refused_not_unlimited() -> None:
        expect(ctx.service("stop", "redis"), "could not stop redis")
        try:
            status, _, payload = ctx.http("POST", chat, body("mock-fast"), dev_auth)
            expect(status == 503, (status, payload))
            expect(payload["error"]["retryable"] is True, payload)
            status, _, ready = ctx.http("GET", f"{ctx.gateway}/health/ready")
            expect(status == 503 and ready["checks"]["coordination"] == "failed", ready)
        finally:
            expect(ctx.service("start", "redis"), "could not start redis")
        deadline = time.monotonic() + 60
        while time.monotonic() < deadline:
            status, _, _ = ctx.http("GET", f"{ctx.gateway}/health/ready")
            if status == 200:
                break
            time.sleep(0.5)
        status, _, payload = ctx.http("POST", chat, body("mock-fast"), dev_auth)
        expect(status == 200, (status, payload))

    register("the console's owner signs in to the control API", the_owner_signs_in)
    register(
        "an Anthropic-style deployment serves through the native adapter, streamed and not",
        a_native_anthropic_deployment_serves_requests,
    )
    register(
        "failures before the first byte fall back across providers, streamed and not",
        failures_before_the_first_byte_fall_back_across_providers,
    )
    register(
        "every request and attempt is recorded, with the cost of the one that served",
        every_attempt_is_recorded_with_its_cost,
    )
    register(
        "an open circuit takes a failing deployment out of routing",
        an_open_circuit_takes_a_failing_deployment_out_of_routing,
    )
    register(
        "a key's rate and concurrency limits are enforced",
        key_limits_are_enforced_across_the_gateway,
    )
    register(
        "spend is settled into the budget; an exhausted hard budget refuses with no call",
        spend_is_settled_into_the_budget,
    )
    register(
        "concurrent requests cannot overspend a budget (PostgreSQL reservations)",
        concurrent_requests_cannot_overspend_a_budget,
    )
    register(
        "a request is held against and charged to every budget of its project, or none",
        every_budget_of_a_project_is_charged_or_none,
    )
    register(
        "without Redis, governed requests are refused, not served unlimited",
        without_redis_governed_requests_are_refused_not_unlimited,
    )
    return world
