"""Tenax Insights: the read side of what the gateway records (SPEC.md sections 10.3, 10.6, 14.3).

Nothing here writes. Every number is computed, when it is asked for, from rows the
gateway persisted: requests, attempts, usage and cost on the request path (never
dropped), and routing and shadow decisions off it (best effort, so a request can
exist without its decision, and that is reported, not hidden). There are no
rollups, no samples and no defaults standing in for data: an empty window is empty.

Each figure says where it comes from (``provenance``): ``measured`` by the gateway's
clock, ``reported`` by the provider, ``calculated`` from reported usage and the rate
card version in force, ``upper_bound`` when usage was not reported and the attempt
was charged its reservation, or ``estimated`` at decision time and never executed
(observe mode).

Scope is an organization, optionally narrowed to one of its projects, and a time
window of requests by when they started. Everything a request did (its attempts,
tokens and cost) is counted with it, so the parts always add up to the totals.
"""
